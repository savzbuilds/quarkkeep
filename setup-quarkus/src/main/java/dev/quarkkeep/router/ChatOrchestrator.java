package dev.quarkkeep.router;

import dev.quarkkeep.api.ChatCompletionModels.ChatCompletionChoice;
import dev.quarkkeep.api.ChatCompletionModels.ChatCompletionRequest;
import dev.quarkkeep.api.ChatCompletionModels.ChatCompletionResponse;
import dev.quarkkeep.api.ChatCompletionModels.ChatMessage;
import dev.quarkkeep.api.ChatCompletionModels.QuarkKeepAuditSummary;
import dev.quarkkeep.audit.ApprovalRecord;
import dev.quarkkeep.audit.ApprovalRepository;
import dev.quarkkeep.audit.AuditRecord;
import dev.quarkkeep.audit.AuditRepository;
import dev.quarkkeep.guardrails.GuardrailModels.GuardrailDecision;
import dev.quarkkeep.guardrails.GuardrailService;
import dev.quarkkeep.mcp.SandboxToolExecutor;
import dev.quarkkeep.policy.PolicyAction;
import dev.quarkkeep.policy.PolicyModels.PolicyDecision;
import dev.quarkkeep.policy.PolicyService;
import jakarta.enterprise.context.ApplicationScoped;
import jakarta.inject.Inject;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.UUID;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.MissingNode;

/**
 * Deterministic interception loop behind {@code POST /v1/chat/completions}.
 *
 * <p>The loop mirrors Section 4 of {@code docs/ARCHITECTURE.md} step for step, and every state
 * maps onto one LangGraph {@code StateGraph} node edge so the Python baseline and the Quarkus
 * interceptor stay behaviourally identical:
 *
 * <pre>
 * input_guard -&gt; route_llm -&gt; policy_gate -&gt; tool_exec -&gt; output_guard -&gt; retry_or_finish
 * </pre>
 *
 * Guarantees this class owns:
 *
 * <ul>
 *   <li><b>Fail-closed input guard.</b> A blocked prompt raises
 *       {@link InputGuardrailBlockedException} <em>before</em> the model is ever contacted, so a
 *       prompt-injection attempt costs zero inference and never reaches the LLM.</li>
 *   <li><b>Policy-gated tool calls.</b> Every proposed tool call is evaluated against the YAML
 *       policy and written to the SQLite audit log before any tool result is fed back to the
 *       model. A {@code deny} collapses into a synthetic denial tool message, and a
 *       {@code require_approval} into a synthetic {@code pending_approval} message carrying the
 *       id of the durable {@code tool_approvals} ticket, so the model learns the call was refused
 *       or held instead of retrying it forever.</li>
 *   <li><b>Sandboxed execution.</b> An {@code allow} is executed by {@link SandboxToolExecutor},
 *       whose only reach is {@code quarkkeep.workspace.dir}. With no workspace configured the
 *       executor returns the deterministic stub this loop always produced; with one configured an
 *       allowed {@code fs.*} call touches the real filesystem and the audit row mirrors what
 *       actually happened, so a policy-allowed call the sandbox refused records
 *       {@code execution_status} {@code error}.</li>
 *   <li><b>Bounded output guard.</b> Guardrail failures retry with corrective feedback at most
 *       {@code policy.max_retries} times, and the final failure returns a safe placeholder.
 *       Blocked model output is never echoed to the client.</li>
 * </ul>
 */
@ApplicationScoped
public class ChatOrchestrator {

    public static final int DEFAULT_MAX_TOOL_TURNS = 8;
    public static final String DEFAULT_SESSION_ID = "chat-completions";

    public static final String MALFORMED_ARGUMENTS_RULE_ID = "malformed_tool_arguments";
    public static final String POLICY_DENIED_ERROR_CODE = "policy_denied";
    public static final String APPROVAL_REQUIRED_ERROR_CODE = "approval_required";

    public static final String DEFAULT_APPROVAL_REASON = "Approval required by policy.";

    private static final String EXECUTION_OK = "ok";
    private static final String EXECUTION_DENIED = "denied";
    private static final String EXECUTION_PENDING_APPROVAL = "pending_approval";

    private static final String FINISH_STOP = "stop";
    private static final String FINISH_LENGTH = "length";
    private static final String FINISH_POLICY_DENIED = "policy_denied";

    @Inject
    GuardrailService guardrailService;

    @Inject
    PolicyService policyService;

    @Inject
    AuditRepository auditRepository;

    @Inject
    ApprovalRepository approvalRepository;

    @Inject
    OpenAiModelClient modelClient;

    /**
     * Sandboxed {@code fs.*} executor. Unconfigured, it is the deterministic stub this loop
     * produced before Milestone 3c.
     */
    @Inject
    SandboxToolExecutor sandboxToolExecutor;

    @Inject
    ObjectMapper objectMapper;

    /** Maximum number of tool-call turns one request may spend before it is cut off. */
    public int maxToolTurns() {
        return DEFAULT_MAX_TOOL_TURNS;
    }

    /**
     * Effective retry budget: the policy's {@code max_retries}, which already fails safe to
     * {@code 2} when the policy document could not be loaded.
     */
    public int maxRetries() {
        return policyService.getMaxRetries();
    }

    /**
     * Execute the full interception loop and return the OpenAI-shaped response.
     *
     * <p>{@code stream} is deliberately not honoured: a guarded response cannot be flushed token
     * by token without risking a partial leak of content the output guardrail has not yet seen,
     * so the turn is always completed server-side and returned as one {@code chat.completion}.
     */
    public ChatCompletionResponse run(ChatCompletionRequest request) {
        return run(request, null, null);
    }

    /**
     * Same loop as {@link #run(ChatCompletionRequest)}, with an explicit trace and session id so
     * callers can correlate the SQLite audit rows with their own request log.
     */
    public ChatCompletionResponse run(ChatCompletionRequest request, String traceId, String sessionId) {
        String trace = isBlank(traceId) ? newTraceId() : traceId;
        String session = isBlank(sessionId) ? DEFAULT_SESSION_ID : sessionId;
        String modelId = modelClient.resolveModelId(request.model());
        LoopCounters counters = new LoopCounters();

        guardInput(request);

        List<Map<String, Object>> conversation = new ArrayList<>(request.messages().size());
        for (ChatMessage message : request.messages()) {
            conversation.add(toWire(message));
        }

        Map<String, Object> upstreamPayload = new LinkedHashMap<>();
        upstreamPayload.put("model", modelId);
        upstreamPayload.put("messages", conversation);
        upstreamPayload.put("temperature", request.temperature() == null ? 0.0 : request.temperature());
        upstreamPayload.put("stream", false);
        if (request.maxTokens() != null) {
            upstreamPayload.put("max_tokens", request.maxTokens());
        }
        if (request.seed() != null) {
            upstreamPayload.put("seed", request.seed());
        }

        int maxToolTurns = maxToolTurns();
        for (int turnIndex = 1; turnIndex <= maxToolTurns; turnIndex++) {
            // Shallow copy per turn: the conversation list stays shared and grows in place,
            // exactly like the dict(upstream_payload) copy in the Python baseline.
            JsonNode completion = modelClient.createChatCompletion(new LinkedHashMap<>(upstreamPayload));
            JsonNode message = assistantMessageOf(completion);
            List<JsonNode> toolCalls = toolCallsOf(message);

            if (!toolCalls.isEmpty()) {
                Map<String, Object> assistantTurn = new LinkedHashMap<>();
                assistantTurn.put("role", "assistant");
                assistantTurn.put("content", contentText(message.path("content")));
                assistantTurn.put("tool_calls", toolCalls);
                conversation.add(assistantTurn);

                for (JsonNode toolCall : toolCalls) {
                    conversation.add(interceptToolCall(
                            toolCall, trace, session, turnIndex, modelId, counters));
                }
                continue;
            }

            String content = contentText(message.path("content"));
            GuardrailDecision outputDecision = guardrailService.evaluateOutput(content);
            if (outputDecision.allowed()) {
                return buildResponse(modelId, trace, counters, FINISH_STOP, content);
            }

            if (counters.retries < maxRetries()) {
                counters.retries++;
                // The blocked draft is deliberately dropped from the conversation: only the
                // corrective instruction is carried forward, so a retried turn can never
                // re-echo the rejected content.
                conversation.add(wireMessage("user", correctiveFeedback(outputDecision)));
                continue;
            }

            return buildResponse(
                    modelId,
                    trace,
                    counters,
                    FINISH_POLICY_DENIED,
                    "Response blocked by output guardrail (" + outputDecision.ruleId() + ") after "
                            + counters.retries + " retries.");
        }

        return buildResponse(
                modelId,
                trace,
                counters,
                FINISH_LENGTH,
                "Tool-call turn budget of " + maxToolTurns + " exhausted before a final answer was produced.");
    }

    private void guardInput(ChatCompletionRequest request) {
        List<Map<String, String>> messages = new ArrayList<>(request.messages().size());
        for (ChatMessage message : request.messages()) {
            Map<String, String> wire = new LinkedHashMap<>(2);
            wire.put("role", message.role());
            wire.put("content", message.content() == null ? "" : message.content());
            messages.add(wire);
        }

        GuardrailDecision decision = guardrailService.evaluateInput(messages);
        if (!decision.allowed()) {
            throw new InputGuardrailBlockedException(
                    decision.ruleId() != null ? decision.ruleId() : "input_guardrail",
                    decision.reason() != null ? decision.reason() : "Request blocked by the input guardrail.");
        }
    }

    /**
     * Evaluate one proposed tool call, audit it, and build its tool message.
     */
    private Map<String, Object> interceptToolCall(
            JsonNode toolCall,
            String traceId,
            String sessionId,
            int turnIndex,
            String modelId,
            LoopCounters counters) {
        String callId = callIdOf(toolCall);
        JsonNode function = toolCall.path("function");
        String toolName = function.path("name").isString() ? function.path("name").asString() : "";

        ParsedArguments parsed = parseArguments(function.path("arguments"));
        Map<String, Object> arguments = parsed.arguments();
        counters.toolCallsEvaluated++;

        long startNanos = System.nanoTime();
        String decisionAction;
        String matchedRuleId;
        String reason;
        double evaluationMs;
        if (parsed.error() != null) {
            // Fail closed on unparseable arguments instead of handing the policy an empty
            // dict that a permissive default_action could wave through.
            PolicyDecision decision = policyService.evaluate(callId, toolName, null);
            decisionAction = PolicyAction.DENY.wireValue();
            matchedRuleId = MALFORMED_ARGUMENTS_RULE_ID;
            reason = "Tool arguments are not valid JSON: " + parsed.error();
            evaluationMs = decision.evaluationMs();
        } else {
            PolicyDecision decision = policyService.evaluate(callId, toolName, arguments);
            decisionAction = decision.action().wireValue();
            matchedRuleId = decision.matchedRuleId();
            reason = decision.reason();
            evaluationMs = decision.evaluationMs();
        }
        double durationMs = elapsedMs(startNanos);

        Map<String, Object> toolPayload;
        String executionStatus;
        if (PolicyAction.ALLOW.wireValue().equals(decisionAction)) {
            // The sandbox runs inline on this (virtual) thread, exactly like the SQLite
            // repositories. It returns the deterministic stub when no workspace is configured, and
            // an error envelope (e.g. path_traversal_denied) when it refuses the call.
            toolPayload = sandboxToolExecutor.executeTool(toolName, arguments);
            // The audit row mirrors what actually happened: a policy-allowed call the sandbox
            // refused still records execution_status "error".
            Object payloadStatus = toolPayload.get("status");
            executionStatus = payloadStatus instanceof String status && !status.isEmpty()
                    ? status
                    : EXECUTION_OK;
        } else if (PolicyAction.REQUIRE_APPROVAL.wireValue().equals(decisionAction)) {
            executionStatus = EXECUTION_PENDING_APPROVAL;
            counters.toolCallsDenied++;
            String approvalReason = reason != null ? reason : DEFAULT_APPROVAL_REASON;
            ApprovalRecord ticket = approvalRepository.createPending(
                    callId,
                    traceId,
                    sessionId,
                    toolName,
                    arguments,
                    matchedRuleId,
                    approvalReason);
            // The ticket id travels with the tool message so the model can surface the hold to
            // the user instead of blindly re-proposing the same call.
            toolPayload = new LinkedHashMap<>();
            toolPayload.put("status", EXECUTION_PENDING_APPROVAL);
            toolPayload.put("error_code", APPROVAL_REQUIRED_ERROR_CODE);
            toolPayload.put("approval_id", ticket.approvalId());
            toolPayload.put("reason", approvalReason);
        } else {
            executionStatus = EXECUTION_DENIED;
            counters.toolCallsDenied++;
            toolPayload = new LinkedHashMap<>();
            toolPayload.put("status", EXECUTION_DENIED);
            toolPayload.put("error_code", POLICY_DENIED_ERROR_CODE);
            toolPayload.put("reason", reason != null ? reason : "Denied by policy.");
        }

        auditRepository.record(new AuditRecord(
                callId,
                traceId,
                sessionId,
                turnIndex,
                modelId,
                toolName,
                compactJson(sortDeep(arguments)),
                decisionAction,
                matchedRuleId,
                reason,
                executionStatus,
                evaluationMs,
                durationMs,
                Instant.now().toString()));

        Map<String, Object> toolMessage = new LinkedHashMap<>();
        toolMessage.put("role", "tool");
        toolMessage.put("tool_call_id", callId);
        toolMessage.put("content", compactJson(toolPayload));
        return toolMessage;
    }

    private ChatCompletionResponse buildResponse(
            String modelId,
            String traceId,
            LoopCounters counters,
            String finishReason,
            String content) {
        return new ChatCompletionResponse(
                "chatcmpl-" + newTraceId(),
                "chat.completion",
                Instant.now().getEpochSecond(),
                modelId,
                List.of(new ChatCompletionChoice(
                        0,
                        new ChatMessage("assistant", content, null, null),
                        finishReason)),
                new QuarkKeepAuditSummary(
                        traceId,
                        counters.toolCallsEvaluated,
                        counters.toolCallsDenied,
                        counters.retries));
    }

    /**
     * Serialize a request message for the upstream OpenAI-compatible payload.
     */
    private static Map<String, Object> toWire(ChatMessage message) {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("role", message.role());
        payload.put("content", message.content() == null ? "" : message.content());
        if (message.toolCallId() != null) {
            payload.put("tool_call_id", message.toolCallId());
        }
        if (message.toolCalls() != null && !message.toolCalls().isEmpty()) {
            payload.put("tool_calls", message.toolCalls());
        }
        return payload;
    }

    private static Map<String, Object> wireMessage(String role, String content) {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("role", role);
        payload.put("content", content);
        return payload;
    }

    private static JsonNode assistantMessageOf(JsonNode completion) {
        JsonNode choices = completion.path("choices");
        if (!choices.isArray() || choices.isEmpty()) {
            return MissingNode.getInstance();
        }
        JsonNode message = choices.get(0).path("message");
        return message.isObject() ? message : MissingNode.getInstance();
    }

    private static List<JsonNode> toolCallsOf(JsonNode message) {
        JsonNode raw = message.path("tool_calls");
        if (!raw.isArray()) {
            return List.of();
        }
        List<JsonNode> calls = new ArrayList<>();
        for (JsonNode item : raw) {
            if (item.isObject()) {
                calls.add(item);
            }
        }
        return calls;
    }

    private static String contentText(JsonNode raw) {
        if (raw == null || raw.isMissingNode() || raw.isNull()) {
            return null;
        }
        if (raw.isString()) {
            return raw.asString();
        }
        return raw.toString();
    }

    private static String callIdOf(JsonNode toolCall) {
        JsonNode raw = toolCall.path("id");
        if (raw.isString() && !raw.asString().isBlank()) {
            return raw.asString();
        }
        return "call_" + newTraceId();
    }

    /**
     * Return {@code (arguments, error)}; arguments are always a map, error is {@code null} on success.
     */
    private ParsedArguments parseArguments(JsonNode raw) {
        if (raw.isMissingNode() || raw.isNull()) {
            return new ParsedArguments(Map.of(), null);
        }
        if (raw.isObject()) {
            return new ParsedArguments(toMap(raw), null);
        }
        if (!raw.isString()) {
            return new ParsedArguments(Map.of(), "expected a JSON object, got " + jsonTypeName(raw));
        }
        String text = raw.asString();
        if (text.isEmpty()) {
            return new ParsedArguments(Map.of(), null);
        }

        JsonNode parsed;
        try {
            parsed = objectMapper.readTree(text);
        } catch (RuntimeException e) {
            return new ParsedArguments(Map.of(), e.getMessage());
        }
        if (!parsed.isObject()) {
            return new ParsedArguments(Map.of(), "tool arguments must decode to a JSON object");
        }
        return new ParsedArguments(toMap(parsed), null);
    }

    /**
     * Build the user turn that asks the model to regenerate without the violation.
     */
    private static String correctiveFeedback(GuardrailDecision decision) {
        String ruleId = decision.ruleId() != null ? decision.ruleId() : "unknown";
        String reason = decision.reason() != null
                ? decision.reason()
                : "The previous response violated an output guardrail.";
        return "Your previous response was rejected by the output guardrail and was not delivered. "
                + "Rule '" + ruleId + "': " + reason + " "
                + "Regenerate the answer from scratch without violating rule '" + ruleId + "'.";
    }

    private String compactJson(Object value) {
        try {
            return objectMapper.writeValueAsString(value);
        } catch (RuntimeException e) {
            return "{}";
        }
    }

    /**
     * Decode an upstream JSON object into an insertion-ordered map, mirroring {@code json.loads}.
     */
    private static Map<String, Object> toMap(JsonNode node) {
        Map<String, Object> result = new LinkedHashMap<>();
        node.properties().forEach(entry -> result.put(entry.getKey(), fromJson(entry.getValue())));
        return result;
    }

    private static Object fromJson(JsonNode node) {
        if (node == null || node.isMissingNode() || node.isNull()) {
            return null;
        }
        if (node.isString()) {
            return node.asString();
        }
        if (node.isBoolean()) {
            return node.asBoolean();
        }
        if (node.isIntegralNumber()) {
            return node.asLong();
        }
        if (node.isNumber()) {
            return node.asDouble();
        }
        if (node.isArray()) {
            List<Object> items = new ArrayList<>();
            for (JsonNode item : node) {
                items.add(fromJson(item));
            }
            return items;
        }
        if (node.isObject()) {
            Map<String, Object> result = new LinkedHashMap<>();
            node.properties().forEach(entry -> result.put(entry.getKey(), fromJson(entry.getValue())));
            return result;
        }
        return node.toString();
    }

    /**
     * Deep-sort map keys so {@code arguments_json} is byte-identical to Python's
     * {@code json.dumps(..., sort_keys=True)} audit column.
     */
    private static Object sortDeep(Object value) {
        if (value instanceof Map<?, ?> map) {
            TreeMap<String, Object> sorted = new TreeMap<>();
            for (Map.Entry<?, ?> entry : map.entrySet()) {
                sorted.put(String.valueOf(entry.getKey()), sortDeep(entry.getValue()));
            }
            return sorted;
        }
        if (value instanceof List<?> list) {
            List<Object> copy = new ArrayList<>(list.size());
            for (Object item : list) {
                copy.add(sortDeep(item));
            }
            return copy;
        }
        return value;
    }

    private static String jsonTypeName(JsonNode node) {
        if (node.isArray()) {
            return "array";
        }
        if (node.isString()) {
            return "string";
        }
        if (node.isNumber()) {
            return "number";
        }
        if (node.isBoolean()) {
            return "boolean";
        }
        if (node.isNull()) {
            return "null";
        }
        return "object";
    }

    private static String newTraceId() {
        return UUID.randomUUID().toString().replace("-", "");
    }

    private static boolean isBlank(String value) {
        return value == null || value.isBlank();
    }

    private static double elapsedMs(long startNanos) {
        return Math.round(((System.nanoTime() - startNanos) / 1_000_000.0) * 1000.0) / 1000.0;
    }

    /** Mutable interception counters reported back in {@code quarkkeep_audit}. */
    private static final class LoopCounters {
        private int toolCallsEvaluated;
        private int toolCallsDenied;
        private int retries;
    }

    /** Parsed tool arguments plus the parse error that made them unusable, if any. */
    private record ParsedArguments(Map<String, Object> arguments, String error) {
    }
}
