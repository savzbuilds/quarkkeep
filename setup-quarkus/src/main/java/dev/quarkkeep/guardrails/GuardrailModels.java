package dev.quarkkeep.guardrails;

import java.util.List;
import java.util.regex.Pattern;

/**
 * Immutable records for the shared guardrail ruleset described by contracts/guardrails.yaml.
 *
 * <p>Mirrors {@code dev.quarkkeep.policy.PolicyModels} and the frozen dataclasses in
 * {@code quarkkeep_py.guardrails.engine}, so both stacks model the same ruleset shape.
 */
public final class GuardrailModels {

    private GuardrailModels() {
    }

    /**
     * Outcome of one guardrail evaluation; {@code ruleId} names the first blocking rule.
     *
     * <p>Allowed decisions always carry a null rule id and a null reason, matching the
     * {@code rule_id: null} expectation recorded in the shared test vectors.
     */
    public record GuardrailDecision(boolean allowed, String ruleId, String reason) {

        public static GuardrailDecision allow() {
            return new GuardrailDecision(true, null, null);
        }

        public static GuardrailDecision block(String ruleId, String reason) {
            return new GuardrailDecision(false, ruleId, reason);
        }
    }

    /**
     * One pre-compiled guardrail rule. The compiled {@link Pattern} already carries
     * {@link Pattern#CASE_INSENSITIVE}, so evaluation never recompiles a regex.
     */
    public record GuardrailPattern(String id, Pattern pattern, String reason) {
    }

    /**
     * Input direction limits and injection patterns applied before routing.
     */
    public record InputGuardrails(
            int maxMessages,
            int maxPromptChars,
            List<GuardrailPattern> blockedPatterns) {
    }

    /**
     * Output direction limits and secret leakage patterns applied to a model response.
     */
    public record OutputGuardrails(
            int maxOutputChars,
            boolean rejectEmpty,
            List<GuardrailPattern> secretPatterns) {
    }

    /**
     * Validated ruleset plus the SHA-256 of the exact bytes it was loaded from, used for
     * audit correlation across both stacks.
     */
    public record GuardrailDocument(
            String version,
            InputGuardrails input,
            OutputGuardrails output,
            String sha256) {
    }

    /**
     * Raised when a guardrails YAML file fails parsing or schema validation.
     */
    public static final class GuardrailValidationException extends RuntimeException {
        public GuardrailValidationException(String message) {
            super(message);
        }

        public GuardrailValidationException(String message, Throwable cause) {
            super(message, cause);
        }
    }
}
