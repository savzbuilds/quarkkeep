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
 *
 * <p>Since Milestone 3c the listing is the full routing table: the configured default model plus
 * every {@code quarkkeep.model.aliases} key, so a client can discover the aliases it may request
 * without out-of-band configuration. With no aliases configured the response is byte-identical to
 * the single-entry listing it was before.
 */
@Path("/v1/models")
@Produces(MediaType.APPLICATION_JSON)
public class ModelsResource {

    @Inject
    OpenAiModelClient modelClient;

    @GET
    @RunOnVirtualThread
    public ModelListResponse listModels() {
        List<ModelEntry> data = modelClient.listAdvertisedModels().stream()
                .map(modelId -> new ModelEntry(modelId, "model"))
                .toList();
        return new ModelListResponse("list", data);
    }

    public record ModelListResponse(String object, List<ModelEntry> data) {
    }

    public record ModelEntry(String id, String object) {
    }
}
