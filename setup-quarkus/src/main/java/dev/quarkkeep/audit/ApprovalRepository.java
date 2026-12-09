package dev.quarkkeep.audit;

import jakarta.annotation.PostConstruct;
import jakarta.annotation.PreDestroy;
import jakarta.enterprise.context.ApplicationScoped;
import jakarta.inject.Inject;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.time.Instant;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Properties;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.locks.ReentrantLock;
import org.eclipse.microprofile.config.inject.ConfigProperty;
import org.sqlite.JDBC;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.SerializationFeature;

/**
 * SQLite WAL approval-ticket repository for the {@code tool_approvals} half of
 * contracts/approvals.schema.yaml.
 *
 * <p>Milestone 3 turns the policy engine's {@code require_approval} outcome from a dead-end
 * denial into a durable ticket an operator can decide later. This repository owns the ticket
 * side of that hand-off, and it lives in the <em>same</em> WAL-mode database file as
 * {@link AuditRepository} (same {@code quarkkeep.audit.jdbc-url}) so a review performed here is
 * visible to the Python stack without any extra wiring.
 *
 * <p>Design notes, mirroring {@code quarkkeep_py.audit.approvals.ApprovalRepository}:
 *
 * <ul>
 *   <li><b>Same file, own connection.</b> {@code tool_audit_log} and {@code tool_approvals} are
 *       written through two independent connections to one database. SQLite WAL allows one
 *       writer at a time and both repositories serialise their own writes behind a lock, so the
 *       two writers simply take turns.</li>
 *   <li><b>Blocking calls.</b> Every method is plain JDBC and therefore blocking; the REST layer
 *       keeps it off the event loop with {@code @RunOnVirtualThread}, exactly as it does for
 *       {@link AuditRepository}.</li>
 *   <li><b>Compare-and-swap decisions.</b> {@link #decide} performs its transition as a single
 *       {@code UPDATE ... WHERE status = 'pending'} and inspects the row count, so two
 *       concurrent reviewers can never both win the ticket.</li>
 *   <li><b>Reads report absence, mutations raise.</b> Lookups are total functions that report a
 *       missing ticket with {@link Optional#empty()}; {@link #decide} raises
 *       {@link ApprovalNotFoundException} / {@link ApprovalConflictException} because a missing
 *       or already-decided ticket is an exceptional operator action, not a value to inspect.</li>
 * </ul>
 */
@ApplicationScoped
public class ApprovalRepository {

    public static final String STATUS_PENDING = "pending";
    public static final String STATUS_APPROVED = "approved";
    public static final String STATUS_REJECTED = "rejected";

    /** Statuses a ticket can never leave. Used to reject a second decision with a 409. */
    public static final Set<String> TERMINAL_STATUSES = Set.of(STATUS_APPROVED, STATUS_REJECTED);

    private static final String CREATE_TABLE_SQL = """
            CREATE TABLE IF NOT EXISTS tool_approvals (
                approval_id      TEXT PRIMARY KEY,
                call_id          TEXT NOT NULL,
                trace_id         TEXT NOT NULL,
                session_id       TEXT NOT NULL,
                tool_name        TEXT NOT NULL,
                arguments_json   TEXT NOT NULL,
                matched_rule_id  TEXT NOT NULL,
                reason           TEXT,
                status           TEXT NOT NULL, -- pending | approved | rejected
                reviewer         TEXT,
                review_reason    TEXT,
                created_at_utc   TEXT NOT NULL,
                reviewed_at_utc  TEXT
            )
            """;

    private static final String CREATE_INDEX_STATUS_SQL =
            "CREATE INDEX IF NOT EXISTS idx_approvals_status ON tool_approvals (status, created_at_utc)";

    private static final String INSERT_SQL = """
            INSERT INTO tool_approvals (
                approval_id, call_id, trace_id, session_id, tool_name, arguments_json,
                matched_rule_id, reason, status, reviewer, review_reason,
                created_at_utc, reviewed_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL)
            """;

    private static final String SELECT_COLUMNS = """
            SELECT approval_id, call_id, trace_id, session_id, tool_name, arguments_json,
                   matched_rule_id, reason, status, reviewer, review_reason,
                   created_at_utc, reviewed_at_utc
            FROM tool_approvals
            """;

    /** Newest first, so an operator console pages through the freshest holds first. */
    private static final String SELECT_LIST_SQL = SELECT_COLUMNS
            + "ORDER BY created_at_utc DESC, rowid DESC";

    private static final String SELECT_LIST_BY_STATUS_SQL = SELECT_COLUMNS
            + "WHERE status = ? ORDER BY created_at_utc DESC, rowid DESC";

    private static final String SELECT_BY_ID_SQL = SELECT_COLUMNS
            + "WHERE approval_id = ?";

    /**
     * Compare-and-swap: the {@code status = 'pending'} guard is what makes a double decision
     * impossible instead of merely unlikely.
     */
    private static final String DECIDE_SQL = """
            UPDATE tool_approvals
            SET status = ?, reviewer = ?, review_reason = ?, reviewed_at_utc = ?
            WHERE approval_id = ? AND status = 'pending'
            """;

    /** Microsecond-precision RFC 3339 UTC, byte-compatible with Python's {@code utc_now_rfc3339()}. */
    private static final DateTimeFormatter RFC_3339_UTC =
            DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSSSSS'Z'").withZone(ZoneOffset.UTC);

    @ConfigProperty(name = "quarkkeep.audit.jdbc-url", defaultValue = "jdbc:sqlite:./quarkkeep-quarkus-audit.db")
    String jdbcUrl;

    @Inject
    ObjectMapper objectMapper;

    private final ReentrantLock dbLock = new ReentrantLock();
    private Connection connection;
    private volatile String journalMode = "unknown";

    @PostConstruct
    void initSchema() {
        dbLock.lock();
        try {
            AuditRepository.ensureParentDirectory(jdbcUrl);
            connection = new JDBC().connect(jdbcUrl, new Properties());
            try (Statement stmt = connection.createStatement()) {
                try (ResultSet rs = stmt.executeQuery("PRAGMA journal_mode=WAL")) {
                    if (rs.next()) {
                        journalMode = rs.getString(1);
                    }
                }
                stmt.execute("PRAGMA synchronous=NORMAL");
                stmt.execute(CREATE_TABLE_SQL);
                stmt.execute(CREATE_INDEX_STATUS_SQL);
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to initialize SQLite WAL approval schema.", e);
        } finally {
            dbLock.unlock();
        }
    }

    @PreDestroy
    void close() {
        dbLock.lock();
        try {
            if (connection != null) {
                connection.close();
            }
        } catch (SQLException ignored) {
            // Best-effort close on shutdown
        } finally {
            dbLock.unlock();
        }
    }

    public String getJournalMode() {
        return journalMode;
    }

    /**
     * Insert a fresh {@code pending} ticket and return it with its new {@code approval_id}.
     *
     * <p>The identifier is generated here rather than by callers so that every stack mints UUID4
     * tickets the same way and no caller can collide with an existing primary key.
     */
    public ApprovalRecord createPending(
            String callId,
            String traceId,
            String sessionId,
            String toolName,
            Map<String, Object> arguments,
            String matchedRuleId,
            String reason) {
        ApprovalRecord record = new ApprovalRecord(
                UUID.randomUUID().toString(),
                callId,
                traceId,
                sessionId,
                toolName,
                canonicalArgumentsJson(arguments),
                matchedRuleId,
                reason,
                STATUS_PENDING,
                null,
                null,
                utcNowRfc3339(),
                null);

        dbLock.lock();
        try (PreparedStatement ps = connection.prepareStatement(INSERT_SQL)) {
            ps.setString(1, record.approvalId());
            ps.setString(2, record.callId());
            ps.setString(3, record.traceId());
            ps.setString(4, record.sessionId());
            ps.setString(5, record.toolName());
            ps.setString(6, record.argumentsJson());
            ps.setString(7, record.matchedRuleId());
            ps.setString(8, record.reason());
            ps.setString(9, record.status());
            ps.setString(10, record.createdAtUtc());
            ps.executeUpdate();
        } catch (SQLException e) {
            throw new IllegalStateException(
                    "Failed to create SQLite approval ticket for call " + callId, e);
        } finally {
            dbLock.unlock();
        }
        return record;
    }

    /** Return tickets newest-first, optionally filtered by {@code status}. */
    public List<ApprovalRecord> list(String status) {
        String sql = status == null ? SELECT_LIST_SQL : SELECT_LIST_BY_STATUS_SQL;
        dbLock.lock();
        try (PreparedStatement ps = connection.prepareStatement(sql)) {
            if (status != null) {
                ps.setString(1, status);
            }
            try (ResultSet rs = ps.executeQuery()) {
                List<ApprovalRecord> records = new ArrayList<>();
                while (rs.next()) {
                    records.add(mapRow(rs));
                }
                return records;
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to list SQLite approval tickets.", e);
        } finally {
            dbLock.unlock();
        }
    }

    /** Return one ticket, or empty when no such {@code approval_id} exists. */
    public Optional<ApprovalRecord> find(String approvalId) {
        return Optional.ofNullable(selectById(approvalId));
    }

    /**
     * Move a {@code pending} ticket to {@code status} and return the updated record.
     *
     * <p>Raises {@link ApprovalNotFoundException} when the ticket does not exist and
     * {@link ApprovalConflictException} when it has already been decided; the existing decision
     * is never overwritten in that second case.
     */
    public ApprovalRecord decide(String approvalId, String status, String reviewer, String reviewReason) {
        if (!TERMINAL_STATUSES.contains(status)) {
            throw new IllegalArgumentException(
                    "An approval ticket can only be decided as approved or rejected, got " + status + ".");
        }

        String reviewedAtUtc = utcNowRfc3339();
        dbLock.lock();
        try (PreparedStatement ps = connection.prepareStatement(DECIDE_SQL)) {
            ps.setString(1, status);
            ps.setString(2, reviewer);
            ps.setString(3, reviewReason);
            ps.setString(4, reviewedAtUtc);
            ps.setString(5, approvalId);
            if (ps.executeUpdate() == 1) {
                ApprovalRecord updated = selectById(approvalId);
                if (updated != null) {
                    return updated;
                }
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to decide SQLite approval ticket " + approvalId, e);
        } finally {
            dbLock.unlock();
        }

        // The swap lost: distinguish "gone" from "already decided" by re-reading.
        ApprovalRecord current = selectById(approvalId);
        if (current == null) {
            throw new ApprovalNotFoundException(approvalId);
        }
        throw new ApprovalConflictException(approvalId, current.status());
    }

    private ApprovalRecord selectById(String approvalId) {
        dbLock.lock();
        try (PreparedStatement ps = connection.prepareStatement(SELECT_BY_ID_SQL)) {
            ps.setString(1, approvalId);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? mapRow(rs) : null;
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to query SQLite approval ticket " + approvalId, e);
        } finally {
            dbLock.unlock();
        }
    }

    private static ApprovalRecord mapRow(ResultSet rs) throws SQLException {
        return new ApprovalRecord(
                rs.getString(1),
                rs.getString(2),
                rs.getString(3),
                rs.getString(4),
                rs.getString(5),
                rs.getString(6),
                rs.getString(7),
                rs.getString(8),
                rs.getString(9),
                rs.getString(10),
                rs.getString(11),
                rs.getString(12),
                rs.getString(13));
    }

    /**
     * Serialize tool arguments deterministically, as stored in {@code arguments_json}.
     *
     * <p>Sorted keys plus compact separators make the column byte-identical to the Python
     * stack's {@code json.dumps(..., sort_keys=True, separators=(",", ":"))}, so both stacks can
     * compare tickets written into the same file.
     */
    private String canonicalArgumentsJson(Map<String, Object> arguments) {
        try {
            return objectMapper
                    .writer(SerializationFeature.ORDER_MAP_ENTRIES_BY_KEYS)
                    .writeValueAsString(arguments == null ? Map.of() : arguments);
        } catch (RuntimeException e) {
            return "{}";
        }
    }

    /** Current UTC time as an RFC 3339 timestamp with a trailing {@code Z}. */
    public static String utcNowRfc3339() {
        return RFC_3339_UTC.format(Instant.now());
    }

    /** Raised when a decision targets an {@code approval_id} that does not exist. */
    public static final class ApprovalNotFoundException extends RuntimeException {

        private final String approvalId;

        public ApprovalNotFoundException(String approvalId) {
            super("Unknown approval_id: " + approvalId);
            this.approvalId = approvalId;
        }

        public String getApprovalId() {
            return approvalId;
        }
    }

    /** Raised when a decision targets a ticket that is already decided. */
    public static final class ApprovalConflictException extends RuntimeException {

        private final String approvalId;
        private final String currentStatus;

        public ApprovalConflictException(String approvalId, String currentStatus) {
            super("Approval " + approvalId + " is already " + currentStatus + ".");
            this.approvalId = approvalId;
            this.currentStatus = currentStatus;
        }

        public String getApprovalId() {
            return approvalId;
        }

        public String getCurrentStatus() {
            return currentStatus;
        }
    }
}
