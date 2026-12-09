package dev.quarkkeep.guardrails;

import dev.quarkkeep.guardrails.GuardrailModels.GuardrailDecision;
import jakarta.annotation.PostConstruct;
import jakarta.enterprise.context.ApplicationScoped;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import org.eclipse.microprofile.config.inject.ConfigProperty;

/**
 * CDI-managed guardrail engine loaded from the configured guardrails YAML file.
 *
 * <p>Mirrors {@code dev.quarkkeep.policy.PolicyService}: the ruleset is read once at startup,
 * and a missing or malformed ruleset leaves the engine unloaded so every evaluation fails
 * closed instead of allowing traffic through.
 */
@ApplicationScoped
public class GuardrailService {

    @ConfigProperty(name = "quarkkeep.guardrails.path", defaultValue = "../contracts/guardrails.yaml")
    String guardrailsPath;

    private volatile GuardrailEngine engine;

    @PostConstruct
    void init() {
        reloadFromFile(Path.of(guardrailsPath));
    }

    public void reloadFromFile(Path path) {
        this.engine = GuardrailEngine.fromFile(path);
    }

    public boolean isLoaded() {
        return engine.isLoaded();
    }

    public String getGuardrailsSha256() {
        return engine.getGuardrailsSha256();
    }

    public GuardrailDecision evaluateInput(List<Map<String, String>> messages) {
        return engine.evaluateInput(messages);
    }

    public GuardrailDecision evaluateInputContents(List<String> messageContents) {
        return engine.evaluateInputContents(messageContents);
    }

    public GuardrailDecision evaluateOutput(String content) {
        return engine.evaluateOutput(content);
    }
}
