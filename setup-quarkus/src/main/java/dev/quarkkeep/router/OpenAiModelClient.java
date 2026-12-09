package dev.quarkkeep.router;

import dev.quarkkeep.api.ToolCallModels.ContentBlock;
import dev.quarkkeep.api.ToolCallModels.ToolCallRequest;
import dev.quarkkeep.api.ToolCallModels.ToolCallResultDto;
import jakarta.enterprise.context.ApplicationScoped;
import jakarta.inject.Inject;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.eclipse.microprofile.config.inject.ConfigProperty;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;

/**
 * OpenAI-compatible HTTP client forwarding allowed tool calls to the configured model base URL.
 */
@ApplicationScoped
public class OpenAiModelClient {

    @ConfigProperty(name = "quarkkeep.model.base-url", defaultValue = "http://localhost:8080/v1")
    String baseUrl;

    @ConfigProperty(name = "quarkkeep.model.api-key", defaultValue = "local-llama-cpp")
    String apiKey;

    @ConfigProperty(name = "quarkkeep.model.name", defaultValue = "local-default")
    String defaultModelName;

    @Inject
    ObjectMapper objectMapper;

    private final HttpClient httpClient = HttpClient.newBuilder()
            .connectTimeout(Duration.ofSeconds(2))
            .build();

    public String getBaseUrl() {
        return baseUrl;
    }

    /**
     * Model id advertised by {@code GET /v1/models} when no model is requested.
     */
    public String getDefaultModelName() {
        return defaultModelName;
    }

    public String resolveModelId(String requestedModelId) {
        if (requestedModelId == null || requestedModelId.isBlank()) {
            return defaultModelName;
        }
        return requestedModelId;
    }

    public ToolCallResultDto forwardAllowedToolCall(ToolCallRequest request, String modelId) {
        long startNanos = System.nanoTime();
        String normalizedBase = baseUrl.endsWith("/")
                ? baseUrl.substring(0, baseUrl.length() - 1)
                : baseUrl;
        URI targetUri = URI.create(normalizedBase + "/chat/completions");

        try {
            Map<String, Object> toolPayload = new LinkedHashMap<>();
            toolPayload.put("call_id", request.callId());
            toolPayload.put("tool_name", request.toolName());
            toolPayload.put("arguments", request.arguments() == null ? Map.of() : request.arguments());

            Map<String, Object> userMessage = new LinkedHashMap<>();
            userMessage.put("role", "user");
            userMessage.put("content", objectMapper.writeValueAsString(toolPayload));

            Map<String, Object> body = new LinkedHashMap<>();
            body.put("model", modelId);
            body.put("temperature", 0.0);
            body.put("messages", List.of(userMessage));

            String jsonBody = objectMapper.writeValueAsString(body);

            HttpRequest httpRequest = HttpRequest.newBuilder(targetUri)
                    .timeout(Duration.ofSeconds(5))
                    .header("Content-Type", "application/json")
                    .header("Authorization", "Bearer " + apiKey)
                    .POST(HttpRequest.BodyPublishers.ofString(jsonBody))
                    .build();

            HttpResponse<String> response = httpClient.send(httpRequest, HttpResponse.BodyHandlers.ofString());
            double durationMs = elapsedMs(startNanos);

            if (response.statusCode() >= 200) {
                if (response.statusCode() < 300) {
                    String text = extractAssistantContent(response.body());
                    return new ToolCallResultDto(
                            request.callId(),
                            "ok",
                            List.of(new ContentBlock("text", text)),
                            null,
                            durationMs);
                }
            }

            return new ToolCallResultDto(
                    request.callId(),
                    "error",
                    List.of(new ContentBlock("text", "Upstream returned HTTP " + response.statusCode())),
                    "upstream_http_" + response.statusCode(),
                    durationMs);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return new ToolCallResultDto(
                    request.callId(),
                    "error",
                    List.of(new ContentBlock("text", "Upstream request interrupted.")),
                    "upstream_interrupted",
                    elapsedMs(startNanos));
        } catch (IOException | RuntimeException e) {
            return new ToolCallResultDto(
                    request.callId(),
                    "error",
                    List.of(new ContentBlock("text", "Upstream unreachable: " + e.getMessage())),
                    "upstream_unreachable",
                    elapsedMs(startNanos));
        }
    }

    private String extractAssistantContent(String rawBody) {
        if (rawBody == null || rawBody.isBlank()) {
            return "";
        }
        try {
            JsonNode root = objectMapper.readTree(rawBody);
            JsonNode choices = root.path("choices");
            if (choices.isArray()) {
                if (!choices.isEmpty()) {
                    JsonNode content = choices.get(0).path("message").path("content");
                    if (content.isString()) {
                        return content.asString();
                    }
                }
            }
            return rawBody;
        } catch (RuntimeException e) {
            return rawBody;
        }
    }

    private static double elapsedMs(long startNanos) {
        return Math.round(((System.nanoTime() - startNanos) / 1_000_000.0) * 1000.0) / 1000.0;
    }
}
