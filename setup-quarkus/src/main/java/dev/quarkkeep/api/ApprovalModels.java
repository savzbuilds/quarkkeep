package dev.quarkkeep.api;

import com.fasterxml.jackson.annotation.JsonProperty;
import java.util.List;
import java.util.Map;

/**
 * Request and response DTOs mirroring contracts/approvals.schema.yaml.
 *
 * <p>Field names are the contract's snake_case wire names verbatim, so a client written against
 * either stack decodes both identically.
 */
public final class ApprovalModels {

    private ApprovalModels() {
    }

    /**
     * Body of {@code POST /v1/approvals/{approval_id}/approve} and {@code .../reject}.
     *
     * <p>{@code reviewer} is persisted verbatim once it passes validation, so it is never
     * trimmed here; only the missing or blank case is refused, keeping the audit log free of
     * unnamed reviewers.
     */
    public record ApprovalDecisionRequest(
            @JsonProperty("reviewer") String reviewer,
            @JsonProperty("reason") String reason) {
    }

    /** {@code GET /v1/approvals} envelope: {@code object} is always the constant {@code list}. */
    public record ApprovalListResponse(
            @JsonProperty("object") String object,
            @JsonProperty("data") List<ApprovalDto> data) {
    }

    /**
     * One {@code tool_approvals} row as served by the {@code /v1/approvals} surface.
     *
     * <p>{@code arguments} is the stored {@code arguments_json} decoded back into an object so
     * REST clients never have to re-parse a JSON string nested in JSON.
     */
    public record ApprovalDto(
            @JsonProperty("approval_id") String approvalId,
            @JsonProperty("call_id") String callId,
            @JsonProperty("trace_id") String traceId,
            @JsonProperty("session_id") String sessionId,
            @JsonProperty("tool_name") String toolName,
            @JsonProperty("arguments") Map<String, Object> arguments,
            @JsonProperty("matched_rule_id") String matchedRuleId,
            @JsonProperty("reason") String reason,
            @JsonProperty("status") String status,
            @JsonProperty("reviewer") String reviewer,
            @JsonProperty("review_reason") String reviewReason,
            @JsonProperty("created_at_utc") String createdAtUtc,
            @JsonProperty("reviewed_at_utc") String reviewedAtUtc) {
    }
}
