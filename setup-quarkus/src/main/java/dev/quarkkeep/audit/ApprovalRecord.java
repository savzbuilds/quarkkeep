package dev.quarkkeep.audit;

/**
 * One row of {@code tool_approvals}, field-for-field as stored.
 *
 * <p>Mirrors {@code quarkkeep_py.audit.approvals.ApprovalRecord}: the record is the storage
 * shape, not the wire shape. {@code arguments} reaches REST clients as a decoded JSON object
 * ({@code dev.quarkkeep.api.ApprovalModels.ApprovalDto}), while this record keeps the raw
 * {@code arguments_json} text so the byte-identical canonical form the contract asks for
 * survives a round trip through SQLite.
 *
 * @param approvalId server-generated UUID4 primary key, handed to the model and the caller
 * @param callId {@code call_id} of the intercepted tool call; not unique, a retried call may
 *     raise a second ticket
 * @param traceId W3C-style trace identifier of the originating request
 * @param sessionId conversation session the intercepted call belongs to
 * @param toolName tool the model proposed
 * @param argumentsJson canonical JSON of the proposed arguments (sorted keys, compact separators)
 * @param matchedRuleId policy rule id that produced {@code require_approval}
 * @param reason policy rule reason handed to the model and shown to the operator, may be null
 * @param status one of {@code pending}, {@code approved}, {@code rejected}
 * @param reviewer operator identity, null while pending
 * @param reviewReason optional operator note, null while pending or when omitted
 * @param createdAtUtc RFC 3339 UTC timestamp, always suffixed with {@code Z}
 * @param reviewedAtUtc RFC 3339 UTC timestamp of the decision, null while pending
 */
public record ApprovalRecord(
        String approvalId,
        String callId,
        String traceId,
        String sessionId,
        String toolName,
        String argumentsJson,
        String matchedRuleId,
        String reason,
        String status,
        String reviewer,
        String reviewReason,
        String createdAtUtc,
        String reviewedAtUtc) {
}
