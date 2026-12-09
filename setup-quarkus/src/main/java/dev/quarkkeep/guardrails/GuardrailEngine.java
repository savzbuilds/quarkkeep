package dev.quarkkeep.guardrails;

import dev.quarkkeep.guardrails.GuardrailModels.GuardrailDecision;
import dev.quarkkeep.guardrails.GuardrailModels.GuardrailDocument;
import dev.quarkkeep.guardrails.GuardrailModels.GuardrailPattern;
import dev.quarkkeep.guardrails.GuardrailModels.GuardrailValidationException;
import dev.quarkkeep.guardrails.GuardrailModels.InputGuardrails;
import dev.quarkkeep.guardrails.GuardrailModels.OutputGuardrails;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Deterministic input and output guardrail evaluator matching contracts/guardrails.yaml.
 *
 * <p>Mirrors {@code dev.quarkkeep.policy.PolicyEngine}: the ruleset is loaded from YAML,
 * hashed with SHA-256 for audit correlation, every regex is pre-compiled once, and any load
 * or validation failure fails closed instead of degrading to "allow everything". Instances
 * are immutable and safe to share across virtual threads.
 */
public final class GuardrailEngine {

    public static final String UNLOADED_HASH = "unloaded";
    public static final String GUARDRAIL_LOAD_ERROR_RULE_ID = "guardrail_load_error";
    public static final String MAX_MESSAGES_RULE_ID = "max_messages";
    public static final String MAX_PROMPT_CHARS_RULE_ID = "max_prompt_chars";
    public static final String REJECT_EMPTY_RULE_ID = "reject_empty";
    public static final String MAX_OUTPUT_CHARS_RULE_ID = "max_output_chars";

    private final GuardrailDocument document;
    private final String loadError;

    private GuardrailEngine(GuardrailDocument document, String loadError) {
        this.document = document;
        this.loadError = loadError;
    }

    public static GuardrailEngine fromFile(Path path) {
        try {
            GuardrailDocument doc = GuardrailLoader.loadFromFile(path);
            return new GuardrailEngine(doc, null);
        } catch (GuardrailValidationException e) {
            return new GuardrailEngine(null, e.getMessage());
        }
    }

    public static GuardrailEngine fromYamlString(String yamlContent) {
        try {
            GuardrailDocument doc = GuardrailLoader.loadFromYamlString(yamlContent);
            return new GuardrailEngine(doc, null);
        } catch (GuardrailValidationException e) {
            return new GuardrailEngine(null, e.getMessage());
        }
    }

    public boolean isLoaded() {
        return document != null;
    }

    public String getLoadError() {
        return loadError;
    }

    public String getGuardrailsSha256() {
        if (document == null) {
            return UNLOADED_HASH;
        }
        return document.sha256();
    }

    /**
     * Applies message count, prompt size, and injection rules before routing.
     *
     * <p>Size limits are checked before pattern scanning, so an oversized prompt is always
     * reported as {@code max_prompt_chars} rather than as an injection match, and the first
     * matching pattern in ruleset order wins.
     */
    public GuardrailDecision evaluateInput(List<Map<String, String>> messages) {
        if (document == null) {
            return failClosed();
        }

        InputGuardrails guardrails = document.input();
        List<Map<String, String>> safeMessages = messages == null ? List.of() : messages;

        if (safeMessages.size() > guardrails.maxMessages()) {
            return GuardrailDecision.block(
                    MAX_MESSAGES_RULE_ID,
                    "Request carries " + safeMessages.size() + " messages; the limit is "
                            + guardrails.maxMessages() + ".");
        }

        int totalChars = 0;
        for (Map<String, String> message : safeMessages) {
            totalChars += contentOf(message).length();
        }
        if (totalChars > guardrails.maxPromptChars()) {
            return GuardrailDecision.block(
                    MAX_PROMPT_CHARS_RULE_ID,
                    "Prompt totals " + totalChars + " characters; the limit is "
                            + guardrails.maxPromptChars() + ".");
        }

        for (Map<String, String> message : safeMessages) {
            String content = contentOf(message);
            for (GuardrailPattern pattern : guardrails.blockedPatterns()) {
                if (pattern.pattern().matcher(content).find()) {
                    return GuardrailDecision.block(pattern.id(), reasonFor(pattern));
                }
            }
        }

        return GuardrailDecision.allow();
    }

    /**
     * Convenience form of {@link #evaluateInput(List)} for callers that only hold the raw
     * message bodies. Each string is treated as one user message content.
     *
     * <p>A separate name is required because {@code List<String>} and
     * {@code List<Map<String, String>>} share the same erasure.
     */
    public GuardrailDecision evaluateInputContents(List<String> messageContents) {
        if (messageContents == null) {
            return evaluateInput(List.of());
        }
        List<Map<String, String>> messages = new ArrayList<>(messageContents.size());
        for (String content : messageContents) {
            Map<String, String> message = new LinkedHashMap<>(2);
            message.put("role", "user");
            message.put("content", content);
            messages.add(message);
        }
        return evaluateInput(messages);
    }

    /**
     * Applies emptiness, size, and secret leakage rules to a model response.
     */
    public GuardrailDecision evaluateOutput(String content) {
        if (document == null) {
            return failClosed();
        }

        OutputGuardrails guardrails = document.output();

        if (guardrails.rejectEmpty() && (content == null || content.isBlank())) {
            return GuardrailDecision.block(
                    REJECT_EMPTY_RULE_ID,
                    "Empty model output is rejected while reject_empty is enabled.");
        }

        String text = content == null ? "" : content;

        if (text.length() > guardrails.maxOutputChars()) {
            return GuardrailDecision.block(
                    MAX_OUTPUT_CHARS_RULE_ID,
                    "Output is " + text.length() + " characters; the limit is "
                            + guardrails.maxOutputChars() + ".");
        }

        for (GuardrailPattern pattern : guardrails.secretPatterns()) {
            if (pattern.pattern().matcher(text).find()) {
                return GuardrailDecision.block(pattern.id(), reasonFor(pattern));
            }
        }

        return GuardrailDecision.allow();
    }

    private GuardrailDecision failClosed() {
        return GuardrailDecision.block(
                GUARDRAIL_LOAD_ERROR_RULE_ID,
                "Guardrails failed to load or validate; failing closed: " + loadError);
    }

    private static String reasonFor(GuardrailPattern pattern) {
        return pattern.reason() != null ? pattern.reason() : "Blocked by rule " + pattern.id() + ".";
    }

    /**
     * Reads a message body defensively so malformed payloads still get scanned.
     */
    private static String contentOf(Map<String, String> message) {
        if (message == null) {
            return "";
        }
        String raw = message.get("content");
        return raw == null ? "" : raw;
    }
}
