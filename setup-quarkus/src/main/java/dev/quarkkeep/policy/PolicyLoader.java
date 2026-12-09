package dev.quarkkeep.policy;

import dev.quarkkeep.policy.PolicyModels.ArgConstraint;
import dev.quarkkeep.policy.PolicyModels.PolicyDocument;
import dev.quarkkeep.policy.PolicyModels.PolicyRule;
import dev.quarkkeep.policy.PolicyModels.PolicyValidationException;
import dev.quarkkeep.policy.PolicyModels.RateLimit;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;
import java.util.regex.PatternSyntaxException;
import org.yaml.snakeyaml.LoaderOptions;
import org.yaml.snakeyaml.Yaml;
import org.yaml.snakeyaml.constructor.SafeConstructor;

/**
 * Loads and validates YAML policy files against contracts/policy-rules.schema.yaml.
 */
public final class PolicyLoader {

    private static final Pattern RULE_ID_PATTERN = Pattern.compile("^[a-z0-9][a-z0-9-]{2,63}$");
    private static final Set<String> ALLOWED_OPERATORS = Set.of(
            "equals",
            "prefix",
            "regex",
            "not_prefix",
            "max_length");

    private PolicyLoader() {
    }

    public static PolicyDocument loadFromFile(Path path) {
        if (path == null) {
            throw new PolicyValidationException("Policy path must not be null.");
        }
        byte[] rawBytes;
        try {
            rawBytes = Files.readAllBytes(path);
        } catch (IOException e) {
            throw new PolicyValidationException("Unable to read policy file: " + path, e);
        }
        return loadFromBytes(rawBytes);
    }

    public static PolicyDocument loadFromYamlString(String yamlContent) {
        if (yamlContent == null) {
            throw new PolicyValidationException("Policy YAML content must not be null.");
        }
        return loadFromBytes(yamlContent.getBytes(StandardCharsets.UTF_8));
    }

    public static PolicyDocument loadFromBytes(byte[] rawBytes) {
        String sha256 = sha256Hex(rawBytes);
        String content = new String(rawBytes, StandardCharsets.UTF_8);
        Object parsed;
        try {
            LoaderOptions options = new LoaderOptions();
            options.setAllowDuplicateKeys(false);
            Yaml yaml = new Yaml(new SafeConstructor(options));
            parsed = yaml.load(content);
        } catch (RuntimeException e) {
            throw new PolicyValidationException("Malformed YAML policy: " + e.getMessage(), e);
        }

        if (!(parsed instanceof Map<?, ?> root)) {
            throw new PolicyValidationException("Policy root must be a YAML mapping.");
        }

        String version = requireString(root, "version", "policy");
        if (!"1.0".equals(version)) {
            throw new PolicyValidationException("Unsupported policy version: " + version);
        }

        PolicyAction defaultAction = parseAction(requireString(root, "default_action", "policy"), "policy.default_action");

        int maxRetries = 2;
        if (root.containsKey("max_retries")) {
            Object rawRetries = root.get("max_retries");
            if (rawRetries != null) {
                int parsedRetries = requireStrictInt(rawRetries, "policy.max_retries");
                if (parsedRetries < 0) {
                    throw new PolicyValidationException("policy.max_retries must be between 0 and 5.");
                }
                if (parsedRetries > 5) {
                    throw new PolicyValidationException("policy.max_retries must be between 0 and 5.");
                }
                maxRetries = parsedRetries;
            }
        }

        if (!root.containsKey("rules")) {
            throw new PolicyValidationException("Missing required field: rules.");
        }
        Object rawRules = root.get("rules");
        if (!(rawRules instanceof List<?> ruleList)) {
            throw new PolicyValidationException("Field rules must be a YAML sequence.");
        }

        List<PolicyRule> rules = new ArrayList<>(ruleList.size());
        for (int i = 0; i < ruleList.size(); i++) {
            rules.add(parseRule(ruleList.get(i), i));
        }

        return new PolicyDocument(version, defaultAction, maxRetries, List.copyOf(rules), sha256);
    }

    private static PolicyRule parseRule(Object rawRule, int index) {
        String ctx = "rules[" + index + "]";
        if (!(rawRule instanceof Map<?, ?> map)) {
            throw new PolicyValidationException(ctx + " must be a YAML mapping.");
        }

        String id = requireString(map, "id", ctx);
        if (!RULE_ID_PATTERN.matcher(id).matches()) {
            throw new PolicyValidationException(ctx + ".id does not match schema pattern: " + id);
        }

        String description = optionalString(map, "description", ctx);

        String tool = requireString(map, "tool", ctx);
        if (tool.isEmpty()) {
            throw new PolicyValidationException(ctx + ".tool must not be empty.");
        }
        Pattern compiledTool = compileGlob(tool);

        PolicyAction action = parseAction(requireString(map, "action", ctx), ctx + ".action");
        String reason = optionalString(map, "reason", ctx);

        List<ArgConstraint> constraints = new ArrayList<>();
        if (map.containsKey("arg_constraints")) {
            Object rawConstraints = map.get("arg_constraints");
            if (rawConstraints != null) {
                if (!(rawConstraints instanceof List<?> list)) {
                    throw new PolicyValidationException(ctx + ".arg_constraints must be a list.");
                }
                for (int j = 0; j < list.size(); j++) {
                    constraints.add(parseConstraint(list.get(j), ctx + ".arg_constraints[" + j + "]"));
                }
            }
        }

        RateLimit rateLimit = null;
        if (map.containsKey("rate_limit")) {
            Object rawRate = map.get("rate_limit");
            if (rawRate != null) {
                rateLimit = parseRateLimit(rawRate, ctx + ".rate_limit");
            }
        }

        return new PolicyRule(
                id,
                description,
                tool,
                compiledTool,
                action,
                List.copyOf(constraints),
                rateLimit,
                reason);
    }

    private static ArgConstraint parseConstraint(Object raw, String ctx) {
        if (!(raw instanceof Map<?, ?> map)) {
            throw new PolicyValidationException(ctx + " must be a YAML mapping.");
        }

        String path = requireString(map, "path", ctx);
        if (path.isEmpty()) {
            throw new PolicyValidationException(ctx + ".path must not be empty.");
        }
        List<String> segments = Arrays.asList(path.split("\\.", -1));
        for (String segment : segments) {
            if (segment.isEmpty()) {
                throw new PolicyValidationException(ctx + ".path has empty segment: " + path);
            }
        }

        String operator = requireString(map, "operator", ctx);
        if (!ALLOWED_OPERATORS.contains(operator)) {
            throw new PolicyValidationException(ctx + ".operator is not supported: " + operator);
        }

        if (!map.containsKey("value")) {
            throw new PolicyValidationException("Missing required field: " + ctx + ".value");
        }
        Object rawValue = map.get("value");
        if (rawValue == null) {
            throw new PolicyValidationException(ctx + ".value must not be null.");
        }

        Object normalizedValue = normalizeConstraintValue(rawValue, operator, ctx + ".value");
        Pattern compiledRegex = null;
        if ("regex".equals(operator)) {
            String patternText = (String) normalizedValue;
            try {
                compiledRegex = Pattern.compile(patternText);
            } catch (PatternSyntaxException e) {
                throw new PolicyValidationException(ctx + ".value is not a valid regex: " + patternText, e);
            }
        }

        return new ArgConstraint(path, List.copyOf(segments), operator, normalizedValue, compiledRegex);
    }

    private static Object normalizeConstraintValue(Object rawValue, String operator, String ctx) {
        if ("prefix".equals(operator) || "not_prefix".equals(operator) || "regex".equals(operator)) {
            if (!(rawValue instanceof String s)) {
                throw new PolicyValidationException(ctx + " must be a string for operator " + operator);
            }
            return s;
        }
        if ("max_length".equals(operator)) {
            int maxLen = requireStrictInt(rawValue, ctx);
            if (maxLen < 0) {
                throw new PolicyValidationException(ctx + " must be a non-negative integer.");
            }
            return maxLen;
        }
        // operator == "equals": string, integer, or boolean
        if (rawValue instanceof String || rawValue instanceof Boolean) {
            return rawValue;
        }
        if (rawValue instanceof Integer || rawValue instanceof Long) {
            return ((Number) rawValue).longValue();
        }
        throw new PolicyValidationException(ctx + " must be a string, integer, or boolean.");
    }

    private static RateLimit parseRateLimit(Object raw, String ctx) {
        if (!(raw instanceof Map<?, ?> map)) {
            throw new PolicyValidationException(ctx + " must be a YAML mapping.");
        }
        if (!map.containsKey("max_calls")) {
            throw new PolicyValidationException("Missing required field: " + ctx + ".max_calls");
        }
        if (!map.containsKey("window_seconds")) {
            throw new PolicyValidationException("Missing required field: " + ctx + ".window_seconds");
        }
        int maxCalls = requireStrictInt(map.get("max_calls"), ctx + ".max_calls");
        int windowSeconds = requireStrictInt(map.get("window_seconds"), ctx + ".window_seconds");
        if (maxCalls < 1) {
            throw new PolicyValidationException(ctx + ".max_calls must be at least 1.");
        }
        if (windowSeconds < 1) {
            throw new PolicyValidationException(ctx + ".window_seconds must be at least 1.");
        }
        return new RateLimit(maxCalls, windowSeconds);
    }

    private static String requireString(Map<?, ?> map, String key, String ctx) {
        if (!map.containsKey(key)) {
            throw new PolicyValidationException("Missing required field: " + ctx + "." + key);
        }
        Object val = map.get(key);
        if (!(val instanceof String s)) {
            throw new PolicyValidationException("Field " + ctx + "." + key + " must be a string.");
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
            throw new PolicyValidationException("Field " + ctx + "." + key + " must be a string.");
        }
        return s;
    }

    private static int requireStrictInt(Object val, String ctx) {
        if (val instanceof Integer i) {
            return i;
        }
        if (val instanceof Long l) {
            if (l < Integer.MIN_VALUE || l > Integer.MAX_VALUE) {
                throw new PolicyValidationException("Field " + ctx + " integer out of range.");
            }
            return l.intValue();
        }
        throw new PolicyValidationException("Field " + ctx + " must be an integer.");
    }

    private static PolicyAction parseAction(String value, String ctx) {
        try {
            return PolicyAction.fromWireValue(value);
        } catch (IllegalArgumentException e) {
            throw new PolicyValidationException("Invalid action at " + ctx + ": " + value, e);
        }
    }

    public static Pattern compileGlob(String glob) {
        StringBuilder regex = new StringBuilder("^");
        for (int i = 0; i < glob.length(); i++) {
            char c = glob.charAt(i);
            if (c == '*') {
                regex.append(".*");
            } else if (c == '?') {
                regex.append('.');
            } else {
                regex.append(Pattern.quote(String.valueOf(c)));
            }
        }
        regex.append('$');
        return Pattern.compile(regex.toString(), Pattern.DOTALL);
    }

    public static String sha256Hex(byte[] bytes) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(bytes);
            return HexFormat.of().formatHex(digest);
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 algorithm unavailable.", e);
        }
    }
}
