package dev.quarkkeep.api;

import io.smallrye.common.annotation.RunOnVirtualThread;
import jakarta.ws.rs.GET;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.Produces;
import jakarta.ws.rs.core.MediaType;
import java.io.IOException;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import org.eclipse.microprofile.config.inject.ConfigProperty;

/**
 * Readiness probe implementing GET /health from contracts/openai-endpoint.openapi.yaml.
 */
@Path("/health")
@Produces(MediaType.APPLICATION_JSON)
public class HealthResource {

    @ConfigProperty(name = "quarkkeep.policy.path", defaultValue = "../contracts/default-policy.yaml")
    String policyPath;

    @GET
    @RunOnVirtualThread
    public HealthResponse health() {
        String stack = System.getProperty("org.graalvm.nativeimage.imagecode") != null
                ? "quarkus-native"
                : "quarkus-jvm";
        return new HealthResponse("ok", stack, computePolicySha256(policyPath));
    }

    private static String computePolicySha256(String path) {
        try {
            byte[] bytes = Files.readAllBytes(java.nio.file.Path.of(path));
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(bytes);
            return HexFormat.of().formatHex(digest);
        } catch (IOException | NoSuchAlgorithmException e) {
            return "unloaded";
        }
    }

    public record HealthResponse(String status, String stack, String policy_sha256) {
    }
}
