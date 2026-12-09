package dev.quarkkeep.api;

import com.fasterxml.jackson.annotation.JsonProperty;
import dev.quarkkeep.policy.PolicyAction;
import java.util.List;
import java.util.Map;

/**
 * Request and response DTOs mirroring contracts/mcp-tool-call.schema.yaml.
 */
public final class ToolCallModels {

    private ToolCallModels() {
    }

    public record ToolCallRequest(
            @JsonProperty("call_id") String callId,
            @JsonProperty("trace_id") String traceId,
            @JsonProperty("session_id") String sessionId,
            @JsonProperty("turn_index") Integer turnIndex,
            @JsonProperty("model_id") String modelId,
            @JsonProperty("tool_name") String toolName,
            @JsonProperty("arguments") Map<String, Object> arguments,
            @JsonProperty("requested_at_utc") String requestedAtUtc) {
    }

    public record PolicyDecisionDto(
            @JsonProperty("call_id") String callId,
            @JsonProperty("action") PolicyAction action,
            @JsonProperty("matched_rule_id") String matchedRuleId,
            @JsonProperty("reason") String reason,
            @JsonProperty("evaluated_at_utc") String evaluatedAtUtc,
            @JsonProperty("evaluation_ms") double evaluationMs) {
    }

    public record ContentBlock(
            @JsonProperty("type") String type,
            @JsonProperty("text") String text) {
    }

    /**
     * Outcome of one policy-gated tool call.
     *
     * <p>{@code approvalId} is optional on purpose: only {@code pending_approval} populates it,
     * with the id of the {@code tool_approvals} ticket an operator can decide through
     * {@code /v1/approvals}. Every other status leaves it null, so clients written against the
     * pre-approval contract keep decoding this model unchanged.
     */
    public record ToolCallResultDto(
            @JsonProperty("call_id") String callId,
            @JsonProperty("status") String status,
            @JsonProperty("content") List<ContentBlock> content,
            @JsonProperty("error_code") String errorCode,
            @JsonProperty("duration_ms") double durationMs,
            @JsonProperty("approval_id") String approvalId) {

        /** Backwards-compatible constructor for the outcomes that never carry a ticket. */
        public ToolCallResultDto(
                String callId,
                String status,
                List<ContentBlock> content,
                String errorCode,
                double durationMs) {
            this(callId, status, content, errorCode, durationMs, null);
        }
    }

    public record ToolCallResponse(
            @JsonProperty("call_id") String callId,
            @JsonProperty("policy_sha256") String policySha256,
            @JsonProperty("decision") PolicyDecisionDto decision,
            @JsonProperty("result") ToolCallResultDto result) {
    }
}
