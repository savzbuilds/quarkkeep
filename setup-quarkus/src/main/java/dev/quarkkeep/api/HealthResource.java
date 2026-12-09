package dev.quarkkeep.api;

import dev.quarkkeep.policy.PolicyService;
import io.smallrye.common.annotation.RunOnVirtualThread;
import jakarta.inject.Inject;
import jakarta.ws.rs.GET;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.Produces;
import jakarta.ws.rs.core.MediaType;

/**
 * Readiness probe implementing GET /health from contracts/openai-endpoint.openapi.yaml.
 */
@Path("/health")
@Produces(MediaType.APPLICATION_JSON)
public class HealthResource {

    @Inject
    PolicyService policyService;

    @GET
    @RunOnVirtualThread
    public HealthResponse health() {
        String stack = System.getProperty("org.graalvm.nativeimage.imagecode") != null
                ? "quarkus-native"
                : "quarkus-jvm";
        return new HealthResponse("ok", stack, policyService.getPolicySha256());
    }

    public record HealthResponse(String status, String stack, String policy_sha256) {
    }
}
