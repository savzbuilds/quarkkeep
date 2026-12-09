package dev.quarkkeep.api;

import com.fasterxml.jackson.annotation.JsonProperty;
import java.util.List;
import java.util.Map;

/**
 * Request and response DTOs for {@code POST /v1/chat/completions}.
 *
 * <p>Mirrors {@code contracts/openai-endpoint.openapi.yaml} and
 * {@code quarkkeep_py.api.models} field for field, so both stacks put the same keys on the
 * wire: every OpenAI field keeps its snake_case name through {@link JsonProperty}, and the
 * QuarkKeep-only {@code quarkkeep_audit} block carries the interception counters.
 *
 * <p>{@link ChatMessage} doubles as request and response turn. The optional passthrough fields
 * ({@code tool_call_id}, {@code tool_calls}) are always serialized, matching Pydantic's default
 * in the Python baseline, so a guarded response is byte-identical across both stacks.
 */
public final class ChatCompletionModels {

    private ChatCompletionModels() {
    }

    /**
     * One OpenAI-compatible conversation turn.
     *
     * <p>{@code toolCalls} stays an untyped list of maps because the upstream provider shape
     * ({@code id}, {@code type}, {@code function.name}, {@code function.arguments}) is passed
     * through to the policy engine verbatim rather than re-modelled here.
     */
    public record ChatMessage(
            @JsonProperty("role") String role,
            @JsonProperty("content") String content,
            @JsonProperty("tool_call_id") String toolCallId,
            @JsonProperty("tool_calls") List<Map<String, Object>> toolCalls) {
    }

    /**
     * {@code POST /v1/chat/completions} request body from the shared OpenAPI contract.
     *
     * <p>{@code stream} is accepted for contract parity but deliberately not honoured: a guarded
     * response cannot be flushed token by token without risking a partial leak of content the
     * output guardrail has not yet seen.
     */
    public record ChatCompletionRequest(
            @JsonProperty("model") String model,
            @JsonProperty("messages") List<ChatMessage> messages,
            @JsonProperty("temperature") Double temperature,
            @JsonProperty("seed") Integer seed,
            @JsonProperty("max_tokens") Integer maxTokens,
            @JsonProperty("stream") Boolean stream) {
    }

    /** One choice of a {@code chat.completion} response. */
    public record ChatCompletionChoice(
            @JsonProperty("index") int index,
            @JsonProperty("message") ChatMessage message,
            @JsonProperty("finish_reason") String finishReason) {
    }

    /**
     * QuarkKeep-only extension carrying the interception counters for one request.
     */
    public record QuarkKeepAuditSummary(
            @JsonProperty("trace_id") String traceId,
            @JsonProperty("tool_calls_evaluated") int toolCallsEvaluated,
            @JsonProperty("tool_calls_denied") int toolCallsDenied,
            @JsonProperty("retries") int retries) {
    }

    /**
     * {@code POST /v1/chat/completions} 200 body: OpenAI fields plus {@code quarkkeep_audit}.
     */
    public record ChatCompletionResponse(
            @JsonProperty("id") String id,
            @JsonProperty("object") String object,
            @JsonProperty("created") long created,
            @JsonProperty("model") String model,
            @JsonProperty("choices") List<ChatCompletionChoice> choices,
            @JsonProperty("quarkkeep_audit") QuarkKeepAuditSummary quarkKeepAudit) {
    }
}
