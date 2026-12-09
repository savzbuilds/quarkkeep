package dev.quarkkeep.api;

import dev.quarkkeep.router.OpenAiModelClient;
import io.smallrye.common.annotation.RunOnVirtualThread;
import jakarta.inject.Inject;
import jakarta.ws.rs.GET;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.Produces;
import jakarta.ws.rs.core.MediaType;
import java.util.List;

/**
 * OpenAI-compatible model listing implementing GET /v1/models from
 * contracts/openai-endpoint.openapi.yaml.
 */
@Path("/v1/models")
@Produces(MediaType.APPLICATION_JSON)
public class ModelsResource {

    @Inject
    OpenAiModelClient modelClient;

    @GET
    @RunOnVirtualThread
    public ModelListResponse listModels() {
        return new ModelListResponse("list", List.of(new ModelEntry(modelClient.getDefaultModelName(), "model")));
    }

    public record ModelListResponse(String object, List<ModelEntry> data) {
    }

    public record ModelEntry(String id, String object) {
    }
}
