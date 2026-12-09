package dev.quarkkeep.api;

import dev.quarkkeep.api.ApprovalModels.ApprovalDecisionRequest;
import dev.quarkkeep.api.ApprovalModels.ApprovalDto;
import dev.quarkkeep.api.ApprovalModels.ApprovalListResponse;
import dev.quarkkeep.api.ChatCompletionModels.ChatCompletionChoice;
import dev.quarkkeep.api.ChatCompletionModels.ChatCompletionRequest;
import dev.quarkkeep.api.ChatCompletionModels.ChatCompletionResponse;
import dev.quarkkeep.api.ChatCompletionModels.ChatMessage;
import dev.quarkkeep.api.ChatCompletionModels.QuarkKeepAuditSummary;
import dev.quarkkeep.api.ToolCallModels.ContentBlock;
import dev.quarkkeep.api.ToolCallModels.PolicyDecisionDto;
import dev.quarkkeep.api.ToolCallModels.ToolCallRequest;
import dev.quarkkeep.api.ToolCallModels.ToolCallResponse;
import dev.quarkkeep.api.ToolCallModels.ToolCallResultDto;
import dev.quarkkeep.policy.PolicyAction;
import io.quarkus.runtime.annotations.RegisterForReflection;

/**
 * Registers the OpenAI-compatible wire DTOs for reflection in the GraalVM / Mandrel native image.
 *
 * <p>{@code GET /health} and {@code GET /v1/models} return their record directly, so Quarkus's
 * REST analysis registers them automatically. The tool-call and chat-completion resources instead
 * wrap their payload in a JAX-RS {@link jakarta.ws.rs.core.Response} (to carry the 403 / 422 / 502
 * error envelopes), which hides the entity type from that analysis. In the JVM that is invisible;
 * in the native image Jackson 3 otherwise fails at runtime with
 * {@code UnsupportedFeatureError: Record components not available} the first time it serializes
 * one of these records.
 *
 * <p>Registering the records (and the {@link PolicyAction} enum they carry) up front keeps the
 * closed-world native image able to resolve their record-component accessors and Jackson
 * serializers, so every endpoint behaves identically to the fast-jar build.
 */
@RegisterForReflection(targets = {
        ToolCallRequest.class,
        PolicyDecisionDto.class,
        ContentBlock.class,
        ToolCallResultDto.class,
        ToolCallResponse.class,
        ChatCompletionRequest.class,
        ChatMessage.class,
        ChatCompletionChoice.class,
        QuarkKeepAuditSummary.class,
        ChatCompletionResponse.class,
        ApprovalDecisionRequest.class,
        ApprovalListResponse.class,
        ApprovalDto.class,
        PolicyAction.class,
})
public final class NativeReflectionConfig {

    private NativeReflectionConfig() {
    }
}
