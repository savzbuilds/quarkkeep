package dev.quarkkeep.router;

/**
 * Raised when the input guardrail rejects a request before the model is ever routed.
 *
 * <p>Mirrors {@code quarkkeep_py.agent.orchestrator.InputGuardrailBlockedError}: the exception
 * carries the blocking rule id and the human-readable reason so the REST layer can render the
 * shared {@code 403 {"error": {"code": "policy_denied", ...}}} envelope without re-evaluating
 * anything.
 */
public class InputGuardrailBlockedException extends RuntimeException {

    private final String ruleId;
    private final String reason;

    public InputGuardrailBlockedException(String ruleId, String reason) {
        super(reason);
        this.ruleId = ruleId;
        this.reason = reason;
    }

    public String getRuleId() {
        return ruleId;
    }

    public String getReason() {
        return reason;
    }
}
