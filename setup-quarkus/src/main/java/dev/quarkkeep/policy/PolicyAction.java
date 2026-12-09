package dev.quarkkeep.policy;

import com.fasterxml.jackson.annotation.JsonCreator;
import com.fasterxml.jackson.annotation.JsonValue;

public enum PolicyAction {
    ALLOW("allow"),
    DENY("deny"),
    REQUIRE_APPROVAL("require_approval");

    private final String wireValue;

    PolicyAction(String wireValue) {
        this.wireValue = wireValue;
    }

    @JsonValue
    public String wireValue() {
        return wireValue;
    }

    @JsonCreator
    public static PolicyAction fromWireValue(String value) {
        if (value == null) {
            return null;
        }
        for (PolicyAction action : values()) {
            if (action.wireValue.equals(value)) {
                return action;
            }
        }
        throw new IllegalArgumentException("Unsupported policy action: " + value);
    }
}
