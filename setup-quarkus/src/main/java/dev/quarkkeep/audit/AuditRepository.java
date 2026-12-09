package dev.quarkkeep.audit;

import jakarta.annotation.PostConstruct;
import jakarta.annotation.PreDestroy;
import jakarta.enterprise.context.ApplicationScoped;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.Optional;
import java.util.Properties;
import java.util.concurrent.locks.ReentrantLock;
import org.eclipse.microprofile.config.inject.ConfigProperty;
import org.sqlite.JDBC;

/**
 * SQLite WAL audit log repository using the exact DDL from docs/ARCHITECTURE.md.
 */
@ApplicationScoped
public class AuditRepository {

    private static final String CREATE_TABLE_SQL = """
            CREATE TABLE IF NOT EXISTS tool_audit_log (
                call_id          TEXT PRIMARY KEY,
                trace_id         TEXT NOT NULL,
                session_id       TEXT NOT NULL,
                turn_index       INTEGER NOT NULL,
                model_id         TEXT NOT NULL,
                tool_name        TEXT NOT NULL,
                arguments_json   TEXT NOT NULL,
                decision_action  TEXT NOT NULL,
                matched_rule_id  TEXT NOT NULL,
                decision_reason  TEXT,
                execution_status TEXT NOT NULL,
                evaluation_ms    REAL NOT NULL,
                duration_ms      REAL NOT NULL,
                created_at_utc   TEXT NOT NULL
            )
            """;

    private static final String CREATE_INDEX_TRACE_SQL =
            "CREATE INDEX IF NOT EXISTS idx_audit_trace ON tool_audit_log (trace_id)";

    private static final String CREATE_INDEX_CREATED_SQL =
            "CREATE INDEX IF NOT EXISTS idx_audit_created ON tool_audit_log (created_at_utc)";

    private static final String INSERT_SQL = """
            INSERT OR REPLACE INTO tool_audit_log (
                call_id, trace_id, session_id, turn_index, model_id,
                tool_name, arguments_json, decision_action, matched_rule_id,
                decision_reason, execution_status, evaluation_ms, duration_ms,
                created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """;

    @ConfigProperty(name = "quarkkeep.audit.jdbc-url", defaultValue = "jdbc:sqlite:./quarkkeep-quarkus-audit.db")
    String jdbcUrl;

    private final ReentrantLock dbLock = new ReentrantLock();
    private Connection connection;
    private volatile String journalMode = "unknown";

    @PostConstruct
    void initSchema() {
        dbLock.lock();
        try {
            ensureParentDirectory(jdbcUrl);
            connection = new JDBC().connect(jdbcUrl, new Properties());
            try (Statement stmt = connection.createStatement()) {
                try (ResultSet rs = stmt.executeQuery("PRAGMA journal_mode=WAL")) {
                    if (rs.next()) {
                        journalMode = rs.getString(1);
                    }
                }
                stmt.execute("PRAGMA synchronous=NORMAL");
                stmt.execute(CREATE_TABLE_SQL);
                stmt.execute(CREATE_INDEX_TRACE_SQL);
                stmt.execute(CREATE_INDEX_CREATED_SQL);
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to initialize SQLite WAL audit schema.", e);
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

    /**
     * Create the parent directory of a file-backed SQLite URL.
     *
     * <p>Package-private because {@link ApprovalRepository} opens the very same database file
     * through its own connection and must not assume this bean was initialised first.
     */
    static void ensureParentDirectory(String url) {
        if (url == null) {
            return;
        }
        String prefix = "jdbc:sqlite:";
        if (!url.startsWith(prefix)) {
            return;
        }
        String rawPath = url.substring(prefix.length());
        if (rawPath.isEmpty() || ":memory:".equals(rawPath)) {
            return;
        }
        Path parent = Path.of(rawPath).toAbsolutePath().getParent();
        if (parent != null) {
            try {
                Files.createDirectories(parent);
            } catch (Exception ignored) {
                // Handled by JDBC open if directory is unwritable
            }
        }
    }

    public String getJournalMode() {
        return journalMode;
    }

    public void record(AuditRecord record) {
        dbLock.lock();
        try (PreparedStatement ps = connection.prepareStatement(INSERT_SQL)) {
            ps.setString(1, record.callId());
            ps.setString(2, record.traceId());
            ps.setString(3, record.sessionId());
            ps.setInt(4, record.turnIndex());
            ps.setString(5, record.modelId());
            ps.setString(6, record.toolName());
            ps.setString(7, record.argumentsJson());
            ps.setString(8, record.decisionAction());
            ps.setString(9, record.matchedRuleId());
            ps.setString(10, record.decisionReason());
            ps.setString(11, record.executionStatus());
            ps.setDouble(12, record.evaluationMs());
            ps.setDouble(13, record.durationMs());
            ps.setString(14, record.createdAtUtc());
            ps.executeUpdate();
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to write SQLite audit row for call " + record.callId(), e);
        } finally {
            dbLock.unlock();
        }
    }

    public Optional<AuditRecord> findByCallId(String callId) {
        String sql = """
                SELECT call_id, trace_id, session_id, turn_index, model_id,
                       tool_name, arguments_json, decision_action, matched_rule_id,
                       decision_reason, execution_status, evaluation_ms, duration_ms,
                       created_at_utc
                FROM tool_audit_log
                WHERE call_id = ?
                """;
        dbLock.lock();
        try (PreparedStatement ps = connection.prepareStatement(sql)) {
            ps.setString(1, callId);
            try (ResultSet rs = ps.executeQuery()) {
                if (!rs.next()) {
                    return Optional.empty();
                }
                return Optional.of(new AuditRecord(
                        rs.getString(1),
                        rs.getString(2),
                        rs.getString(3),
                        rs.getInt(4),
                        rs.getString(5),
                        rs.getString(6),
                        rs.getString(7),
                        rs.getString(8),
                        rs.getString(9),
                        rs.getString(10),
                        rs.getString(11),
                        rs.getDouble(12),
                        rs.getDouble(13),
                        rs.getString(14)));
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to query SQLite audit row for call " + callId, e);
        } finally {
            dbLock.unlock();
        }
    }

    public long countAll() {
        dbLock.lock();
        try (Statement stmt = connection.createStatement();
             ResultSet rs = stmt.executeQuery("SELECT COUNT(*) FROM tool_audit_log")) {
            if (rs.next()) {
                return rs.getLong(1);
            }
            return 0L;
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to count SQLite audit rows.", e);
        } finally {
            dbLock.unlock();
        }
    }
}
