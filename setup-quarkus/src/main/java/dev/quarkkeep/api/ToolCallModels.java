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

    public record ToolCallResultDto(
            @JsonProperty("call_id") String callId,
            @JsonProperty("status") String status,
            @JsonProperty("content") List<ContentBlock> content,
            @JsonProperty("error_code") String errorCode,
            @JsonProperty("duration_ms") double durationMs) {
    }

    public record ToolCallResponse(
            @JsonProperty("call_id") String callId,
            @JsonProperty("policy_sha256") String policySha256,
            @JsonProperty("decision") PolicyDecisionDto decision,
            @JsonProperty("result") ToolCallResultDto result) {
    }
}
