package dev.quarkkeep.api;

import dev.quarkkeep.api.ApprovalModels.ApprovalDecisionRequest;
import dev.quarkkeep.api.ApprovalModels.ApprovalDto;
import dev.quarkkeep.api.ApprovalModels.ApprovalListResponse;
import dev.quarkkeep.audit.ApprovalRecord;
import dev.quarkkeep.audit.ApprovalRepository;
import dev.quarkkeep.audit.ApprovalRepository.ApprovalConflictException;
import dev.quarkkeep.audit.ApprovalRepository.ApprovalNotFoundException;
import dev.quarkkeep.audit.AuditRecord;
import dev.quarkkeep.audit.AuditRepository;
import dev.quarkkeep.mcp.SandboxToolExecutor;
import io.smallrye.common.annotation.RunOnVirtualThread;
import jakarta.inject.Inject;
import jakarta.ws.rs.Consumes;
import jakarta.ws.rs.GET;
import jakarta.ws.rs.POST;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.PathParam;
import jakarta.ws.rs.Produces;
import jakarta.ws.rs.QueryParam;
import jakarta.ws.rs.core.MediaType;
import jakarta.ws.rs.core.Response;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.jboss.logging.Logger;
import tools.jackson.core.type.TypeReference;
import tools.jackson.databind.ObjectMapper;

/**
 * Operator review surface implementing the REST half of contracts/approvals.schema.yaml.
 *
 * <p>A {@code require_approval} policy outcome never executes the tool: it raises a durable
 * {@code tool_approvals} ticket (see {@link ApprovalRepository}) and this resource is where an
 * operator decides it. The endpoints are:
 *
 * <ul>
 *   <li>{@code GET /v1/approvals?status=...} — newest first, optional status filter,</li>
 *   <li>{@code GET /v1/approvals/{approval_id}} — one ticket,</li>
 *   <li>{@code POST /v1/approvals/{approval_id}/approve} and {@code .../reject} — the decision.</li>
 * </ul>
 *
 * <p>A decision commits the status transition first and writes its {@code tool_audit_log} row
 * second, so a crash in between can never leave an audit row claiming a decision that was not
 * taken. The decision row is keyed {@code approval-<approval_id>} to keep it distinct from the
 * original interception row for the same {@code call_id}: auditing a review must never overwrite
 * the decision that caused it.
 *
 * <p>Since Milestone 3c an <em>approved</em> {@code fs.*} ticket is also executed inside the
 * sandbox configured through {@code quarkkeep.workspace.dir}, right after the decision is durable,
 * so an approved {@code fs.write_file} genuinely lands on disk. That execution is best-effort and
 * invisible on the wire: the response stays the untouched {@code ApprovalDto} shape of
 * contracts/approvals.schema.yaml, and an executor failure can never turn a committed decision into
 * a 500.
 */
@Path("/v1/approvals")
@Consumes(MediaType.APPLICATION_JSON)
@Produces(MediaType.APPLICATION_JSON)
public class ApprovalResource {

    private static final Logger LOGGER = Logger.getLogger(ApprovalResource.class);

    static final String APPROVAL_NOT_FOUND_CODE = "approval_not_found";
    static final String APPROVAL_ALREADY_DECIDED_CODE = "approval_already_decided";

    /**
     * Sentinel columns for the operator-decision audit row. {@code tool_approvals} does not
     * persist a model id or a turn index, so the decision row records documented placeholders
     * rather than inventing values that would not survive a join.
     */
    static final String DECISION_AUDIT_CALL_ID_PREFIX = "approval-";
    static final String DECISION_AUDIT_MODEL_ID = "unknown";
    static final int DECISION_AUDIT_TURN_INDEX = 0;

    static final String DECISION_ACTION_APPROVED = "approved_by_operator";
    static final String DECISION_ACTION_REJECTED = "rejected_by_operator";

    /**
     * The only tools an approved ticket is executed for: the ones the sandbox executor implements.
     * Anything else stays a pure decision record.
     */
    private static final Set<String> SANDBOX_EXECUTABLE_TOOLS =
            Set.of("fs.write_file", "fs.read_file");

    private static final Set<String> VALID_STATUSES = Set.of(
            ApprovalRepository.STATUS_PENDING,
            ApprovalRepository.STATUS_APPROVED,
            ApprovalRepository.STATUS_REJECTED);

    private static final TypeReference<Map<String, Object>> ARGUMENTS_TYPE =
            new TypeReference<>() {
            };

    @Inject
    ApprovalRepository approvalRepository;

    @Inject
    AuditRepository auditRepository;

    @Inject
    SandboxToolExecutor sandboxToolExecutor;

    @Inject
    ObjectMapper objectMapper;

    @GET
    @RunOnVirtualThread
    public Response listApprovals(@QueryParam("status") String status) {
        if (status != null && !VALID_STATUSES.contains(status)) {
            return validationError("Field status must be one of: pending, approved, rejected.");
        }

        List<ApprovalDto> data = new ArrayList<>();
        for (ApprovalRecord record : approvalRepository.list(status)) {
            data.add(toDto(record));
        }
        return Response.ok(new ApprovalListResponse("list", data)).build();
    }

    @GET
    @Path("/{approval_id}")
    @RunOnVirtualThread
    public Response getApproval(@PathParam("approval_id") String approvalId) {
        return approvalRepository.find(approvalId)
                .map(record -> Response.ok(toDto(record)).build())
                .orElseGet(() -> notFound(approvalId));
    }

    @POST
    @Path("/{approval_id}/approve")
    @RunOnVirtualThread
    public Response approveApproval(
            @PathParam("approval_id") String approvalId, ApprovalDecisionRequest body) {
        return decide(approvalId, body, ApprovalRepository.STATUS_APPROVED, DECISION_ACTION_APPROVED);
    }

    @POST
    @Path("/{approval_id}/reject")
    @RunOnVirtualThread
    public Response rejectApproval(
            @PathParam("approval_id") String approvalId, ApprovalDecisionRequest body) {
        return decide(approvalId, body, ApprovalRepository.STATUS_REJECTED, DECISION_ACTION_REJECTED);
    }

    /**
     * Shared body of the approve and reject endpoints: validate the operator identity, commit
     * the transition, then audit it.
     */
    private Response decide(
            String approvalId,
            ApprovalDecisionRequest body,
            String status,
            String auditAction) {
        String validationError = validateDecision(body);
        if (validationError != null) {
            return validationError(validationError);
        }

        long startNanos = System.nanoTime();
        ApprovalRecord record;
        try {
            record = approvalRepository.decide(
                    approvalId, status, body.reviewer(), body.reason());
        } catch (ApprovalNotFoundException e) {
            return notFound(approvalId);
        } catch (ApprovalConflictException e) {
            return alreadyDecided(e);
        }
        double durationMs = elapsedMs(startNanos);

        auditRepository.record(decisionAuditRow(
                record, auditAction, body.reviewer(), body.reason(), durationMs));

        if (ApprovalRepository.STATUS_APPROVED.equals(status)) {
            // The approval is now durable, so the approved fs.* call is executed inside the
            // sandbox right after: with quarkkeep.workspace.dir set, an approved fs.write_file
            // genuinely lands on disk. The response stays the untouched ApprovalDto schema
            // (contracts/approvals.schema.yaml), and an executor failure can never turn a
            // committed decision into a 500.
            executeApprovedTool(record);
        }

        return Response.ok(toDto(record)).build();
    }

    /**
     * Best-effort sandbox execution of one approved {@code fs.*} ticket.
     *
     * <p>Runs only when a workspace is configured and the tool is on the sandbox allow-list, so
     * this is safe (and cheap) whether or not {@code QUARKKEEP_WORKSPACE_DIR} was set.
     */
    private void executeApprovedTool(ApprovalRecord record) {
        if (!SANDBOX_EXECUTABLE_TOOLS.contains(record.toolName()) || !sandboxToolExecutor.isConfigured()) {
            return;
        }
        try {
            sandboxToolExecutor.executeTool(record.toolName(), decodeArguments(record.argumentsJson()));
        } catch (RuntimeException e) {
            // A sandbox failure must never lose the decision the operator just committed.
            LOGGER.warnf(
                    "Sandbox execution failed for approved ticket %s (%s): %s",
                    record.approvalId(),
                    record.toolName(),
                    e.getMessage());
        }
    }

    /**
     * Build the {@code tool_audit_log} row that records one operator decision.
     */
    private AuditRecord decisionAuditRow(
            ApprovalRecord record,
            String auditAction,
            String reviewer,
            String reviewReason,
            double durationMs) {
        return new AuditRecord(
                DECISION_AUDIT_CALL_ID_PREFIX + record.approvalId(),
                record.traceId(),
                record.sessionId(),
                DECISION_AUDIT_TURN_INDEX,
                DECISION_AUDIT_MODEL_ID,
                record.toolName(),
                record.argumentsJson(),
                auditAction,
                record.matchedRuleId(),
                reviewReason != null ? reviewReason : auditAction + " by " + reviewer,
                record.status(),
                0.0,
                durationMs,
                ApprovalRepository.utcNowRfc3339());
    }

    /**
     * Project a stored ticket onto the REST shape, decoding {@code arguments_json}.
     */
    private ApprovalDto toDto(ApprovalRecord record) {
        return new ApprovalDto(
                record.approvalId(),
                record.callId(),
                record.traceId(),
                record.sessionId(),
                record.toolName(),
                decodeArguments(record.argumentsJson()),
                record.matchedRuleId(),
                record.reason(),
                record.status(),
                record.reviewer(),
                record.reviewReason(),
                record.createdAtUtc(),
                record.reviewedAtUtc());
    }

    /**
     * Decode a stored {@code arguments_json} value for the REST surface.
     *
     * <p>Every writer produces the value with sorted keys and compact separators, so the
     * fallback is unreachable in practice; it exists so a hand-edited database degrades to an
     * empty argument set instead of a 500 on the review endpoints.
     */
    private Map<String, Object> decodeArguments(String argumentsJson) {
        try {
            Map<String, Object> decoded = objectMapper.readValue(argumentsJson, ARGUMENTS_TYPE);
            return decoded == null ? Map.of() : decoded;
        } catch (RuntimeException e) {
            return Map.of();
        }
    }

    private static Response notFound(String approvalId) {
        Map<String, Object> error = new LinkedHashMap<>();
        error.put("code", APPROVAL_NOT_FOUND_CODE);
        error.put("message", "Unknown approval_id: " + approvalId);
        return Response.status(404).entity(Map.of("error", error)).build();
    }

    private static Response alreadyDecided(ApprovalConflictException e) {
        Map<String, Object> error = new LinkedHashMap<>();
        error.put("code", APPROVAL_ALREADY_DECIDED_CODE);
        error.put("current_status", e.getCurrentStatus());
        error.put("message", e.getMessage());
        return Response.status(409).entity(Map.of("error", error)).build();
    }

    private static Response validationError(String message) {
        return Response.status(422).entity(Map.of("error", message)).build();
    }

    private static String validateDecision(ApprovalDecisionRequest body) {
        if (body == null) {
            return "Request body is required.";
        }
        if (isBlank(body.reviewer())) {
            return "Field reviewer is required and must not be blank.";
        }
        return null;
    }

    private static boolean isBlank(String value) {
        return value == null || value.isBlank();
    }

    private static double elapsedMs(long startNanos) {
        return Math.round(((System.nanoTime() - startNanos) / 1_000_000.0) * 1000.0) / 1000.0;
    }
}
