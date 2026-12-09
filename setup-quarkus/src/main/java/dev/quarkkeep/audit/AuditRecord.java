package dev.quarkkeep.audit;

public record AuditRecord(
        String callId,
        String traceId,
        String sessionId,
        int turnIndex,
        String modelId,
        String toolName,
        String argumentsJson,
        String decisionAction,
        String matchedRuleId,
        String decisionReason,
        String executionStatus,
        double evaluationMs,
        double durationMs,
        String createdAtUtc) {
}
