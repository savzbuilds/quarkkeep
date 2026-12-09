package dev.quarkkeep.policy;

import dev.quarkkeep.policy.PolicyModels.PolicyDecision;
import jakarta.annotation.PostConstruct;
import jakarta.enterprise.context.ApplicationScoped;
import java.nio.file.Path;
import java.util.Map;
import org.eclipse.microprofile.config.inject.ConfigProperty;

/**
 * CDI-managed policy engine loaded from the configured policy YAML file.
 */
@ApplicationScoped
public class PolicyService {

    @ConfigProperty(name = "quarkkeep.policy.path", defaultValue = "../contracts/default-policy.yaml")
    String policyPath;

    private volatile PolicyEngine engine;

    @PostConstruct
    void init() {
        reloadFromFile(Path.of(policyPath));
    }

    public void reloadFromFile(Path path) {
        this.engine = PolicyEngine.fromFile(path);
    }

    public boolean isLoaded() {
        return engine.isLoaded();
    }

    public String getPolicySha256() {
        return engine.getPolicySha256();
    }

    public PolicyDecision evaluate(String callId, String toolName, Map<String, Object> arguments) {
        return engine.evaluate(callId, toolName, arguments);
    }
}
