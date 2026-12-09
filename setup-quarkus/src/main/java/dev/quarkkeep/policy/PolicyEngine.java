package dev.quarkkeep.policy;

import dev.quarkkeep.policy.PolicyModels.ArgConstraint;
import dev.quarkkeep.policy.PolicyModels.PolicyDecision;
import dev.quarkkeep.policy.PolicyModels.PolicyDocument;
import dev.quarkkeep.policy.PolicyModels.PolicyRule;
import dev.quarkkeep.policy.PolicyModels.PolicyValidationException;
import dev.quarkkeep.policy.PolicyModels.RateLimit;
import java.nio.file.Path;
import java.time.Instant;
import java.util.ArrayDeque;
import java.util.Deque;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.function.LongSupplier;

/**
 * Deterministic YAML policy evaluator with explicit-deny precedence,
 * argument predicates, per-rule sliding-window rate limits, and fail-closed errors.
 */
public final class PolicyEngine {

    public static final String UNLOADED_HASH = "unloaded";
    public static final String POLICY_LOAD_ERROR_RULE_ID = "policy_load_error";
    public static final String DEFAULT_ACTION_RULE_ID = "default_action";

    /**
     * Retry budget used when the policy document is missing or failed to load.
     *
     * <p>Mirrors {@code quarkkeep_py.policy.engine.DEFAULT_MAX_RETRIES}: the guarded
     * chat-completion loop stays bounded even with no policy loaded, so a broken
     * ruleset can never turn the bounded retry loop into an unbounded one.
     */
    public static final int DEFAULT_MAX_RETRIES = 2;

    private static final Object MISSING_SENTINEL = new Object();

    private final PolicyDocument document;
    private final String loadError;
    private final LongSupplier nanoClock;
    private final Map<String, Deque<Long>> rateWindows = new HashMap<>();

    private PolicyEngine(PolicyDocument document, String loadError, LongSupplier nanoClock) {
        this.document = document;
        this.loadError = loadError;
        this.nanoClock = nanoClock;
    }

    public static PolicyEngine fromFile(Path path) {
        return fromFile(path, System::nanoTime);
    }

    public static PolicyEngine fromFile(Path path, LongSupplier nanoClock) {
        try {
            PolicyDocument doc = PolicyLoader.loadFromFile(path);
            return new PolicyEngine(doc, null, nanoClock);
        } catch (PolicyValidationException e) {
            return new PolicyEngine(null, e.getMessage(), nanoClock);
        }
    }

    public static PolicyEngine fromYamlString(String yamlContent) {
        return fromYamlString(yamlContent, System::nanoTime);
    }

    public static PolicyEngine fromYamlString(String yamlContent, LongSupplier nanoClock) {
        try {
            PolicyDocument doc = PolicyLoader.loadFromYamlString(yamlContent);
            return new PolicyEngine(doc, null, nanoClock);
        } catch (PolicyValidationException e) {
            return new PolicyEngine(null, e.getMessage(), nanoClock);
        }
    }

    public boolean isLoaded() {
        return document != null;
    }

    public String getLoadError() {
        return loadError;
    }

    public String getPolicySha256() {
        if (document == null) {
            return UNLOADED_HASH;
        }
        return document.sha256();
    }

    /**
     * Output-guardrail retry budget declared by {@code policy.max_retries}.
     *
     * <p>Falls back to {@link #DEFAULT_MAX_RETRIES} when the policy failed to load, so an
     * unloaded engine degrades to the contract default instead of an unbounded budget.
     */
    public int getMaxRetries() {
        return document == null ? DEFAULT_MAX_RETRIES : document.maxRetries();
    }

    public PolicyDecision evaluate(String callId, String toolName, Map<String, Object> arguments) {
        long startNanos = System.nanoTime();
        String evaluatedAt = Instant.now().toString();

        if (document == null) {
            double evalMs = elapsedMs(startNanos);
            return new PolicyDecision(
                    callId,
                    PolicyAction.DENY,
                    POLICY_LOAD_ERROR_RULE_ID,
                    "Policy failed to load or validate; failing closed: " + loadError,
                    evaluatedAt,
                    evalMs);
        }

        if (toolName == null || toolName.isEmpty()) {
            double evalMs = elapsedMs(startNanos);
            return new PolicyDecision(
                    callId,
                    PolicyAction.DENY,
                    DEFAULT_ACTION_RULE_ID,
                    "Empty tool name denied.",
                    evaluatedAt,
                    evalMs);
        }

        Map<String, Object> safeArgs = arguments == null ? Map.of() : arguments;

        PolicyRule firstDeny = null;
        PolicyRule firstNonDeny = null;

        for (PolicyRule rule : document.rules()) {
            if (!matchesRule(rule, toolName, safeArgs)) {
                continue;
            }
            if (rule.action() == PolicyAction.DENY) {
                firstDeny = rule;
                break;
            }
            if (firstNonDeny == null) {
                firstNonDeny = rule;
            }
        }

        PolicyRule winner = firstDeny != null ? firstDeny : firstNonDeny;
        if (winner == null) {
            double evalMs = elapsedMs(startNanos);
            return new PolicyDecision(
                    callId,
                    document.defaultAction(),
                    DEFAULT_ACTION_RULE_ID,
                    "No matching rule; applied default_action.",
                    evaluatedAt,
                    evalMs);
        }

        if (winner.rateLimit() != null) {
            if (!tryAcquireRateLimit(winner.id(), winner.rateLimit())) {
                double evalMs = elapsedMs(startNanos);
                return new PolicyDecision(
                        callId,
                        PolicyAction.DENY,
                        winner.id(),
                        "Rate limit exceeded for rule " + winner.id() + ".",
                        evaluatedAt,
                        evalMs);
            }
        }

        double evalMs = elapsedMs(startNanos);
        return new PolicyDecision(
                callId,
                winner.action(),
                winner.id(),
                winner.reason(),
                evaluatedAt,
                evalMs);
    }

    private synchronized boolean tryAcquireRateLimit(String ruleId, RateLimit rateLimit) {
        long nowNanos = nanoClock.getAsLong();
        long windowNanos = rateLimit.windowSeconds() * 1_000_000_000L;
        Deque<Long> timestamps = rateWindows.computeIfAbsent(ruleId, ignored -> new ArrayDeque<>());

        while (!timestamps.isEmpty()) {
            long oldest = timestamps.peekFirst();
            if (nowNanos - oldest >= windowNanos) {
                timestamps.removeFirst();
            } else {
                break;
            }
        }

        if (timestamps.size() >= rateLimit.maxCalls()) {
            return false;
        }
        timestamps.addLast(nowNanos);
        return true;
    }

    private static boolean matchesRule(PolicyRule rule, String toolName, Map<String, Object> arguments) {
        if (!rule.compiledToolPattern().matcher(toolName).matches()) {
            return false;
        }
        for (ArgConstraint constraint : rule.argConstraints()) {
            if (!matchesConstraint(constraint, arguments)) {
                return false;
            }
        }
        return true;
    }

    private static boolean matchesConstraint(ArgConstraint constraint, Map<String, Object> arguments) {
        Object resolved = resolvePath(arguments, constraint.pathSegments());
        if (resolved == MISSING_SENTINEL || resolved == null) {
            return false;
        }

        return switch (constraint.operator()) {
            case "equals" -> equalsStrict(resolved, constraint.value());
            case "prefix" -> {
                if (!(resolved instanceof String s)) {
                    yield false;
                }
                yield s.startsWith((String) constraint.value());
            }
            case "not_prefix" -> {
                if (!(resolved instanceof String s)) {
                    yield false;
                }
                yield !s.startsWith((String) constraint.value());
            }
            case "regex" -> {
                if (!(resolved instanceof String s)) {
                    yield false;
                }
                yield constraint.compiledRegex().matcher(s).find();
            }
            case "max_length" -> {
                if (!(resolved instanceof String s)) {
                    yield false;
                }
                int limit = (Integer) constraint.value();
                yield s.codePointCount(0, s.length()) <= limit;
            }
            default -> false;
        };
    }

    private static boolean equalsStrict(Object actual, Object expected) {
        if (expected instanceof Boolean b) {
            if (actual instanceof Boolean actualBool) {
                return actualBool.equals(b);
            }
            return false;
        }
        if (expected instanceof Long expectedLong) {
            if (actual instanceof Integer actualInt) {
                return expectedLong.equals(actualInt.longValue());
            }
            if (actual instanceof Long actualLong) {
                return expectedLong.equals(actualLong);
            }
            return false;
        }
        if (expected instanceof String expectedStr) {
            if (actual instanceof String actualStr) {
                return expectedStr.equals(actualStr);
            }
            return false;
        }
        return false;
    }

    private static Object resolvePath(Map<String, Object> arguments, List<String> segments) {
        Object current = arguments;
        for (String segment : segments) {
            if (!(current instanceof Map<?, ?> map)) {
                return MISSING_SENTINEL;
            }
            if (!map.containsKey(segment)) {
                return MISSING_SENTINEL;
            }
            current = map.get(segment);
        }
        return current;
    }

    private static double elapsedMs(long startNanos) {
        return Math.round(((System.nanoTime() - startNanos) / 1_000_000.0) * 1000.0) / 1000.0;
    }
}
