package dev.quarkkeep.api;

import dev.quarkkeep.api.ToolCallModels.ContentBlock;
import dev.quarkkeep.api.ToolCallModels.PolicyDecisionDto;
import dev.quarkkeep.api.ToolCallModels.ToolCallRequest;
import dev.quarkkeep.api.ToolCallModels.ToolCallResponse;
import dev.quarkkeep.api.ToolCallModels.ToolCallResultDto;
import dev.quarkkeep.audit.ApprovalRecord;
import dev.quarkkeep.audit.ApprovalRepository;
import dev.quarkkeep.audit.AuditRecord;
import dev.quarkkeep.audit.AuditRepository;
import dev.quarkkeep.policy.PolicyAction;
import dev.quarkkeep.policy.PolicyModels.PolicyDecision;
import dev.quarkkeep.policy.PolicyService;
import dev.quarkkeep.router.ChatOrchestrator;
import dev.quarkkeep.router.OpenAiModelClient;
import io.smallrye.common.annotation.RunOnVirtualThread;
import jakarta.inject.Inject;
import jakarta.ws.rs.Consumes;
import jakarta.ws.rs.POST;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.Produces;
import jakarta.ws.rs.core.MediaType;
import jakarta.ws.rs.core.Response;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import tools.jackson.databind.ObjectMapper;

/**
 * Policy-gated tool call proxy endpoint implementing POST /v1/tool-calls.
 *
 * <p>{@code allow} forwards the call upstream, {@code deny} answers with a synthetic denial, and
 * {@code require_approval} neither executes nor denies: it raises a durable
 * {@code tool_approvals} ticket (contracts/approvals.schema.yaml) and returns its id as
 * {@code result.approval_id}, so the call can be decided later through {@code /v1/approvals}.
 * Every outcome is written to {@code tool_audit_log} unchanged by that hand-off.
 */
@Path("/v1/tool-calls")
@Consumes(MediaType.APPLICATION_JSON)
@Produces(MediaType.APPLICATION_JSON)
public class ToolCallResource {

    @Inject
    PolicyService policyService;

    @Inject
    OpenAiModelClient modelClient;

    @Inject
    AuditRepository auditRepository;

    @Inject
    ApprovalRepository approvalRepository;

    @Inject
    ObjectMapper objectMapper;

    @POST
    @RunOnVirtualThread
    public Response handleToolCall(ToolCallRequest request) {
        String validationError = validateRequest(request);
        if (validationError != null) {
            return Response.status(422)
                    .entity(Map.of("error", validationError))
                    .build();
        }

        String modelId = modelClient.resolveModelId(request.modelId());
        PolicyDecision decision = policyService.evaluate(
                request.callId(),
                request.toolName(),
                request.arguments());

        ToolCallResultDto result;
        if (decision.action() == PolicyAction.ALLOW) {
            result = modelClient.forwardAllowedToolCall(request, modelId);
        } else if (decision.action() == PolicyAction.REQUIRE_APPROVAL) {
            String msg = decision.reason() != null
                    ? decision.reason()
                    : ChatOrchestrator.DEFAULT_APPROVAL_REASON;
            // The call is never executed; it becomes a ticket an operator can decide later
            // through /v1/approvals, and the id is handed back to the caller.
            ApprovalRecord ticket = approvalRepository.createPending(
                    request.callId(),
                    request.traceId(),
                    request.sessionId(),
                    request.toolName(),
                    request.arguments(),
                    decision.matchedRuleId(),
                    msg);
            result = new ToolCallResultDto(
                    request.callId(),
                    "pending_approval",
                    List.of(new ContentBlock("text", msg)),
                    "approval_required",
                    0.0,
                    ticket.approvalId());
        } else {
            String msg = decision.reason() != null
                    ? decision.reason()
                    : "Denied by policy.";
            result = new ToolCallResultDto(
                    request.callId(),
                    "denied",
                    List.of(new ContentBlock("text", msg)),
                    "policy_denied",
                    0.0);
        }

        String argumentsJson = serializeArguments(request.arguments());
        auditRepository.record(new AuditRecord(
                request.callId(),
                request.traceId(),
                request.sessionId(),
                request.turnIndex(),
                modelId,
                request.toolName(),
                argumentsJson,
                decision.action().wireValue(),
                decision.matchedRuleId(),
                decision.reason(),
                result.status(),
                decision.evaluationMs(),
                result.durationMs(),
                Instant.now().toString()));

        PolicyDecisionDto decisionDto = new PolicyDecisionDto(
                decision.callId(),
                decision.action(),
                decision.matchedRuleId(),
                decision.reason(),
                decision.evaluatedAtUtc(),
                decision.evaluationMs());

        ToolCallResponse payload = new ToolCallResponse(
                request.callId(),
                policyService.getPolicySha256(),
                decisionDto,
                result);

        return Response.ok(payload).build();
    }

    private String serializeArguments(Map<String, Object> arguments) {
        try {
            return objectMapper.writeValueAsString(arguments == null ? Map.of() : arguments);
        } catch (RuntimeException e) {
            return "{}";
        }
    }

    private static String validateRequest(ToolCallRequest request) {
        if (request == null) {
            return "Request body is required.";
        }
        if (isBlank(request.callId())) {
            return "Field call_id is required.";
        }
        if (isBlank(request.traceId())) {
            return "Field trace_id is required.";
        }
        if (isBlank(request.sessionId())) {
            return "Field session_id is required.";
        }
        if (request.turnIndex() == null || request.turnIndex() < 0) {
            return "Field turn_index must be a non-negative integer.";
        }
        if (isBlank(request.toolName())) {
            return "Field tool_name is required.";
        }
        if (request.arguments() == null) {
            return "Field arguments must be an object.";
        }
        if (isBlank(request.requestedAtUtc())) {
            return "Field requested_at_utc is required.";
        }
        return null;
    }

    private static boolean isBlank(String value) {
        return value == null || value.isBlank();
    }
}
