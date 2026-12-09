package dev.quarkkeep.guardrails;

import dev.quarkkeep.guardrails.GuardrailModels.GuardrailDocument;
import dev.quarkkeep.guardrails.GuardrailModels.GuardrailPattern;
import dev.quarkkeep.guardrails.GuardrailModels.GuardrailValidationException;
import dev.quarkkeep.guardrails.GuardrailModels.InputGuardrails;
import dev.quarkkeep.guardrails.GuardrailModels.OutputGuardrails;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;
import java.util.regex.PatternSyntaxException;
import org.yaml.snakeyaml.LoaderOptions;
import org.yaml.snakeyaml.Yaml;
import org.yaml.snakeyaml.constructor.SafeConstructor;

/**
 * Loads and validates contracts/guardrails.yaml, mirroring {@code PolicyLoader}.
 *
 * <p>Every regex is compiled once with {@link Pattern#CASE_INSENSITIVE} so the Java engine
 * and the Python {@code re.IGNORECASE} engine see the same rules, and every structural
 * problem raises {@link GuardrailValidationException} instead of degrading silently.
 */
public final class GuardrailLoader {

    public static final String SUPPORTED_VERSION = "1.0";

    private static final Pattern RULE_ID_PATTERN = Pattern.compile("^[a-z0-9][a-z0-9-]{2,63}$");

    private GuardrailLoader() {
    }

    public static GuardrailDocument loadFromFile(Path path) {
        if (path == null) {
            throw new GuardrailValidationException("Guardrails path must not be null.");
        }
        byte[] rawBytes;
        try {
            rawBytes = Files.readAllBytes(path);
        } catch (IOException e) {
            throw new GuardrailValidationException("Unable to read guardrails file: " + path, e);
        }
        return loadFromBytes(rawBytes);
    }

    public static GuardrailDocument loadFromYamlString(String yamlContent) {
        if (yamlContent == null) {
            throw new GuardrailValidationException("Guardrails YAML content must not be null.");
        }
        return loadFromBytes(yamlContent.getBytes(StandardCharsets.UTF_8));
    }

    public static GuardrailDocument loadFromBytes(byte[] rawBytes) {
        String sha256 = sha256Hex(rawBytes);
        String content = new String(rawBytes, StandardCharsets.UTF_8);
        Object parsed;
        try {
            LoaderOptions options = new LoaderOptions();
            options.setAllowDuplicateKeys(false);
            Yaml yaml = new Yaml(new SafeConstructor(options));
            parsed = yaml.load(content);
        } catch (RuntimeException e) {
            throw new GuardrailValidationException("Malformed YAML guardrails: " + e.getMessage(), e);
        }

        if (!(parsed instanceof Map<?, ?> root)) {
            throw new GuardrailValidationException("Guardrails root must be a YAML mapping.");
        }

        String version = requireString(root, "version", "guardrails");
        if (!SUPPORTED_VERSION.equals(version)) {
            throw new GuardrailValidationException("Unsupported guardrails version: " + version);
        }

        if (!root.containsKey("input")) {
            throw new GuardrailValidationException("Missing required field: input.");
        }
        if (!root.containsKey("output")) {
            throw new GuardrailValidationException("Missing required field: output.");
        }

        // One id namespace across both directions so audit rows stay unambiguous.
        Set<String> seenIds = new HashSet<>();
        InputGuardrails input = parseInputGuardrails(root.get("input"), seenIds);
        OutputGuardrails output = parseOutputGuardrails(root.get("output"), seenIds);

        return new GuardrailDocument(version, input, output, sha256);
    }

    /**
     * Compiles one ruleset regex exactly the way both stacks must: case-insensitively.
     */
    public static Pattern compileGuardrailRegex(String regex, String ctx) {
        try {
            return Pattern.compile(regex, Pattern.CASE_INSENSITIVE);
        } catch (PatternSyntaxException e) {
            throw new GuardrailValidationException(ctx + " is not a valid regex: " + regex, e);
        }
    }

    public static String sha256Hex(byte[] bytes) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(bytes);
            return HexFormat.of().formatHex(digest);
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 algorithm unavailable.", e);
        }
    }

    private static InputGuardrails parseInputGuardrails(Object raw, Set<String> seenIds) {
        String ctx = "input";
        if (!(raw instanceof Map<?, ?> map)) {
            throw new GuardrailValidationException("Field " + ctx + " must be a YAML mapping.");
        }
        return new InputGuardrails(
                requirePositiveInt(map, "max_messages", ctx),
                requirePositiveInt(map, "max_prompt_chars", ctx),
                parsePatterns(map.get("blocked_patterns"), ctx + ".blocked_patterns", seenIds));
    }

    private static OutputGuardrails parseOutputGuardrails(Object raw, Set<String> seenIds) {
        String ctx = "output";
        if (!(raw instanceof Map<?, ?> map)) {
            throw new GuardrailValidationException("Field " + ctx + " must be a YAML mapping.");
        }

        boolean rejectEmpty = true;
        if (map.containsKey("reject_empty") && map.get("reject_empty") != null) {
            Object rawFlag = map.get("reject_empty");
            if (!(rawFlag instanceof Boolean flag)) {
                throw new GuardrailValidationException("Field " + ctx + ".reject_empty must be a boolean.");
            }
            rejectEmpty = flag;
        }
        // Fail closed: an absent flag keeps the stricter behaviour.

        return new OutputGuardrails(
                requirePositiveInt(map, "max_output_chars", ctx),
                rejectEmpty,
                parsePatterns(map.get("secret_patterns"), ctx + ".secret_patterns", seenIds));
    }

    private static GuardrailPattern parsePattern(Object raw, String ctx, Set<String> seenIds) {
        if (!(raw instanceof Map<?, ?> map)) {
            throw new GuardrailValidationException(ctx + " must be a YAML mapping.");
        }

        String id = requireString(map, "id", ctx);
        if (!RULE_ID_PATTERN.matcher(id).matches()) {
            throw new GuardrailValidationException(ctx + ".id does not match schema pattern: " + id);
        }
        if (!seenIds.add(id)) {
            throw new GuardrailValidationException("Duplicate guardrail rule id: " + id);
        }

        String regex = requireString(map, "regex", ctx);
        if (regex.isEmpty()) {
            throw new GuardrailValidationException(ctx + ".regex must not be empty.");
        }

        Pattern compiled = compileGuardrailRegex(regex, ctx + ".regex");
        String reason = optionalString(map, "reason", ctx);
        return new GuardrailPattern(id, compiled, reason);
    }

    private static List<GuardrailPattern> parsePatterns(Object raw, String ctx, Set<String> seenIds) {
        if (raw == null) {
            return List.of();
        }
        if (!(raw instanceof List<?> list)) {
            throw new GuardrailValidationException("Field " + ctx + " must be a YAML sequence.");
        }
        List<GuardrailPattern> patterns = new ArrayList<>(list.size());
        for (int i = 0; i < list.size(); i++) {
            patterns.add(parsePattern(list.get(i), ctx + "[" + i + "]", seenIds));
        }
        return List.copyOf(patterns);
    }

    private static String requireString(Map<?, ?> map, String key, String ctx) {
        if (!map.containsKey(key)) {
            throw new GuardrailValidationException("Missing required field: " + ctx + "." + key);
        }
        Object val = map.get(key);
        if (!(val instanceof String s)) {
            throw new GuardrailValidationException("Field " + ctx + "." + key + " must be a string.");
        }
        return s;
    }

    private static String optionalString(Map<?, ?> map, String key, String ctx) {
        if (!map.containsKey(key)) {
            return null;
        }
        Object val = map.get(key);
        if (val == null) {
            return null;
        }
        if (!(val instanceof String s)) {
            throw new GuardrailValidationException("Field " + ctx + "." + key + " must be a string.");
        }
        return s;
    }

    private static int requirePositiveInt(Map<?, ?> map, String key, String ctx) {
        if (!map.containsKey(key)) {
            throw new GuardrailValidationException("Missing required field: " + ctx + "." + key);
        }
        int value = requireStrictInt(map.get(key), ctx + "." + key);
        if (value < 1) {
            throw new GuardrailValidationException("Field " + ctx + "." + key + " must be an integer >= 1.");
        }
        return value;
    }

    private static int requireStrictInt(Object val, String ctx) {
        if (val instanceof Integer i) {
            return i;
        }
        if (val instanceof Long l) {
            if (l < Integer.MIN_VALUE || l > Integer.MAX_VALUE) {
                throw new GuardrailValidationException("Field " + ctx + " integer out of range.");
            }
            return l.intValue();
        }
        throw new GuardrailValidationException("Field " + ctx + " must be an integer.");
    }
}
