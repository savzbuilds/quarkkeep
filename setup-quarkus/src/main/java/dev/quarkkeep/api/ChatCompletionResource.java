package dev.quarkkeep.api;

import dev.quarkkeep.api.ChatCompletionModels.ChatCompletionRequest;
import dev.quarkkeep.router.ChatOrchestrator;
import dev.quarkkeep.router.InputGuardrailBlockedException;
import dev.quarkkeep.router.UpstreamException;
import io.smallrye.common.annotation.RunOnVirtualThread;
import jakarta.inject.Inject;
import jakarta.ws.rs.Consumes;
import jakarta.ws.rs.POST;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.Produces;
import jakarta.ws.rs.core.MediaType;
import jakarta.ws.rs.core.Response;
import java.util.LinkedHashMap;
import java.util.Map;

/**
 * Policy-gated chat completion endpoint implementing POST /v1/chat/completions from
 * contracts/openai-endpoint.openapi.yaml.
 *
 * <p>The endpoint itself stays thin: validation, then the guarded loop in
 * {@link ChatOrchestrator}, then the shared error envelopes. An input-guardrail rejection is a
 * 403 {@code policy_denied} (never a 500), and an unreachable or failing model backend is a 502
 * (never a policy denial).
 */
@Path("/v1/chat/completions")
@Consumes(MediaType.APPLICATION_JSON)
@Produces(MediaType.APPLICATION_JSON)
public class ChatCompletionResource {

    @Inject
    ChatOrchestrator chatOrchestrator;

    @POST
    @RunOnVirtualThread
    public Response createChatCompletion(ChatCompletionRequest request) {
        String validationError = validateRequest(request);
        if (validationError != null) {
            return Response.status(422)
                    .entity(Map.of("error", validationError))
                    .build();
        }

        try {
            return Response.ok(chatOrchestrator.run(request)).build();
        } catch (InputGuardrailBlockedException e) {
            Map<String, Object> error = new LinkedHashMap<>();
            error.put("code", "policy_denied");
            error.put("rule_id", e.getRuleId());
            error.put("message", e.getReason());
            return Response.status(403)
                    .entity(Map.of("error", error))
                    .build();
        } catch (UpstreamException e) {
            Map<String, Object> error = new LinkedHashMap<>();
            error.put("code", e.getErrorCode());
            error.put("message", e.getMessage());
            return Response.status(502)
                    .entity(Map.of("error", error))
                    .build();
        }
    }

    private static String validateRequest(ChatCompletionRequest request) {
        if (request == null) {
            return "Request body is required.";
        }
        if (isBlank(request.model())) {
            return "Field model is required.";
        }
        if (request.messages() == null || request.messages().isEmpty()) {
            return "Field messages must contain at least one message.";
        }
        return null;
    }

    private static boolean isBlank(String value) {
        return value == null || value.isBlank();
    }
}
