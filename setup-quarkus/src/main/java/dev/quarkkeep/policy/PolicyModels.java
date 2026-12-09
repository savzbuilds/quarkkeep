package dev.quarkkeep.policy;

import java.util.List;
import java.util.regex.Pattern;

public final class PolicyModels {

    private PolicyModels() {
    }

    public record PolicyDocument(
            String version,
            PolicyAction defaultAction,
            int maxRetries,
            List<PolicyRule> rules,
            String sha256) {
    }

    public record PolicyRule(
            String id,
            String description,
            String toolGlob,
            Pattern compiledToolPattern,
            PolicyAction action,
            List<ArgConstraint> argConstraints,
            RateLimit rateLimit,
            String reason) {
    }

    public record ArgConstraint(
            String path,
            List<String> pathSegments,
            String operator,
            Object value,
            Pattern compiledRegex) {
    }

    public record RateLimit(int maxCalls, int windowSeconds) {
    }

    public record PolicyDecision(
            String callId,
            PolicyAction action,
            String matchedRuleId,
            String reason,
            String evaluatedAtUtc,
            double evaluationMs) {
    }

    public static final class PolicyValidationException extends RuntimeException {
        public PolicyValidationException(String message) {
            super(message);
        }

        public PolicyValidationException(String message, Throwable cause) {
            super(message, cause);
        }
    }
}
