"""Policy engine models and schema validation matching contracts/policy-rules.schema.yaml."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Literal

import yaml

PolicyAction = Literal["allow", "deny", "require_approval"]

UNLOADED_HASH = "unloaded"
POLICY_LOAD_ERROR_RULE_ID = "policy_load_error"
DEFAULT_ACTION_RULE_ID = "default_action"

# Mirrors the contract default in contracts/policy-rules.schema.yaml; used when a
# policy fails to load so the guarded loop still stays bounded instead of unbounded.
DEFAULT_MAX_RETRIES = 2

RULE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
ALLOWED_ACTIONS = frozenset({"allow", "deny", "require_approval"})
ALLOWED_OPERATORS = frozenset({"equals", "prefix", "regex", "not_prefix", "max_length"})

_MISSING = object()


class PolicyValidationError(ValueError):
    """Raised when a policy YAML file fails parsing or schema validation."""


@dataclass(frozen=True)
class RateLimit:
    max_calls: int
    window_seconds: int


@dataclass(frozen=True)
class ArgConstraint:
    path: str
    path_segments: tuple[str, ...]
    operator: str
    value: str | int | bool
    compiled_regex: re.Pattern[str] | None = None


@dataclass(frozen=True)
class PolicyRule:
    id: str
    description: str | None
    tool_glob: str
    compiled_tool_pattern: re.Pattern[str]
    action: PolicyAction
    arg_constraints: tuple[ArgConstraint, ...]
    rate_limit: RateLimit | None
    reason: str | None


@dataclass(frozen=True)
class PolicyDocument:
    version: str
    default_action: PolicyAction
    max_retries: int
    rules: tuple[PolicyRule, ...]
    sha256: str


@dataclass(frozen=True)
class PolicyDecision:
    call_id: str
    action: PolicyAction
    matched_rule_id: str
    reason: str | None
    evaluated_at_utc: str
    evaluation_ms: float


class _StrictUniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys."""


def _construct_unique_mapping(loader: _StrictUniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise PolicyValidationError(f"Duplicate YAML key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictUniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def compile_glob(glob_pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    for ch in glob_pattern:
        if ch == "*":
            parts.append(".*")
        elif ch == "?":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    parts.append("$")
    return re.compile("".join(parts), re.DOTALL)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_string(mapping: dict[Any, Any], key: str, ctx: str) -> str:
    if key not in mapping:
        raise PolicyValidationError(f"Missing required field: {ctx}.{key}")
    val = mapping[key]
    if not isinstance(val, str):
        raise PolicyValidationError(f"Field {ctx}.{key} must be a string.")
    return val


def _optional_string(mapping: dict[Any, Any], key: str, ctx: str) -> str | None:
    if key not in mapping or mapping[key] is None:
        return None
    val = mapping[key]
    if not isinstance(val, str):
        raise PolicyValidationError(f"Field {ctx}.{key} must be a string.")
    return val


def _parse_action(value: str, ctx: str) -> PolicyAction:
    if value not in ALLOWED_ACTIONS:
        raise PolicyValidationError(f"Invalid action at {ctx}: {value}")
    return value  # type: ignore[return-value]


def _parse_constraint(raw: Any, ctx: str) -> ArgConstraint:
    if not isinstance(raw, dict):
        raise PolicyValidationError(f"{ctx} must be a YAML mapping.")
    path = _require_string(raw, "path", ctx)
    if not path:
        raise PolicyValidationError(f"{ctx}.path must not be empty.")
    segments = tuple(path.split("."))
    if any(not seg for seg in segments):
        raise PolicyValidationError(f"{ctx}.path has empty segment: {path}")

    operator = _require_string(raw, "operator", ctx)
    if operator not in ALLOWED_OPERATORS:
        raise PolicyValidationError(f"{ctx}.operator is not supported: {operator}")

    if "value" not in raw or raw["value"] is None:
        raise PolicyValidationError(f"Missing required field: {ctx}.value")
    val = raw["value"]

    compiled_regex: re.Pattern[str] | None = None
    if operator in ("prefix", "not_prefix", "regex"):
        if not isinstance(val, str):
            raise PolicyValidationError(f"{ctx}.value must be a string for operator {operator}")
        if operator == "regex":
            try:
                compiled_regex = re.compile(val)
            except re.error as exc:
                raise PolicyValidationError(f"{ctx}.value is not a valid regex: {val}") from exc
    elif operator == "max_length":
        if not _is_strict_int(val) or val < 0:
            raise PolicyValidationError(f"{ctx}.value must be a non-negative integer.")
    else:
        # equals: string, integer, or boolean
        if not (isinstance(val, (str, bool)) or _is_strict_int(val)):
            raise PolicyValidationError(f"{ctx}.value must be a string, integer, or boolean.")

    return ArgConstraint(
        path=path,
        path_segments=segments,
        operator=operator,
        value=val,
        compiled_regex=compiled_regex,
    )


def _parse_rate_limit(raw: Any, ctx: str) -> RateLimit:
    if not isinstance(raw, dict):
        raise PolicyValidationError(f"{ctx} must be a YAML mapping.")
    if "max_calls" not in raw:
        raise PolicyValidationError(f"Missing required field: {ctx}.max_calls")
    if "window_seconds" not in raw:
        raise PolicyValidationError(f"Missing required field: {ctx}.window_seconds")
    max_calls = raw["max_calls"]
    window_seconds = raw["window_seconds"]
    if not _is_strict_int(max_calls) or max_calls < 1:
        raise PolicyValidationError(f"{ctx}.max_calls must be an integer >= 1.")
    if not _is_strict_int(window_seconds) or window_seconds < 1:
        raise PolicyValidationError(f"{ctx}.window_seconds must be an integer >= 1.")
    return RateLimit(max_calls=max_calls, window_seconds=window_seconds)


def _parse_rule(raw: Any, index: int) -> PolicyRule:
    ctx = f"rules[{index}]"
    if not isinstance(raw, dict):
        raise PolicyValidationError(f"{ctx} must be a YAML mapping.")

    rule_id = _require_string(raw, "id", ctx)
    if not RULE_ID_PATTERN.match(rule_id):
        raise PolicyValidationError(f"{ctx}.id does not match schema pattern: {rule_id}")

    description = _optional_string(raw, "description", ctx)
    tool = _require_string(raw, "tool", ctx)
    if not tool:
        raise PolicyValidationError(f"{ctx}.tool must not be empty.")
    compiled_tool = compile_glob(tool)

    action = _parse_action(_require_string(raw, "action", ctx), f"{ctx}.action")
    reason = _optional_string(raw, "reason", ctx)

    constraints: list[ArgConstraint] = []
    if "arg_constraints" in raw and raw["arg_constraints"] is not None:
        raw_constraints = raw["arg_constraints"]
        if not isinstance(raw_constraints, list):
            raise PolicyValidationError(f"{ctx}.arg_constraints must be a list.")
        for j, item in enumerate(raw_constraints):
            constraints.append(_parse_constraint(item, f"{ctx}.arg_constraints[{j}]"))

    rate_limit: RateLimit | None = None
    if "rate_limit" in raw and raw["rate_limit"] is not None:
        rate_limit = _parse_rate_limit(raw["rate_limit"], f"{ctx}.rate_limit")

    return PolicyRule(
        id=rule_id,
        description=description,
        tool_glob=tool,
        compiled_tool_pattern=compiled_tool,
        action=action,
        arg_constraints=tuple(constraints),
        rate_limit=rate_limit,
        reason=reason,
    )


def load_policy_bytes(raw_bytes: bytes) -> PolicyDocument:
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        text = raw_bytes.decode("utf-8")
        parsed = yaml.load(text, Loader=_StrictUniqueKeyLoader)
    except (UnicodeDecodeError, yaml.YAMLError, PolicyValidationError) as exc:
        raise PolicyValidationError(f"Malformed YAML policy: {exc}") from exc

    if not isinstance(parsed, dict):
        raise PolicyValidationError("Policy root must be a YAML mapping.")

    version = _require_string(parsed, "version", "policy")
    if version != "1.0":
        raise PolicyValidationError(f"Unsupported policy version: {version}")

    default_action = _parse_action(
        _require_string(parsed, "default_action", "policy"),
        "policy.default_action",
    )

    max_retries = 2
    if "max_retries" in parsed and parsed["max_retries"] is not None:
        raw_retries = parsed["max_retries"]
        if not _is_strict_int(raw_retries) or raw_retries < 0 or raw_retries > 5:
            raise PolicyValidationError("policy.max_retries must be an integer between 0 and 5.")
        max_retries = raw_retries

    if "rules" not in parsed:
        raise PolicyValidationError("Missing required field: rules.")
    raw_rules = parsed["rules"]
    if not isinstance(raw_rules, list):
        raise PolicyValidationError("Field rules must be a YAML sequence.")

    rules = tuple(_parse_rule(item, idx) for idx, item in enumerate(raw_rules))
    return PolicyDocument(
        version=version,
        default_action=default_action,
        max_retries=max_retries,
        rules=rules,
        sha256=sha256,
    )


def load_policy_file(path: Path) -> PolicyDocument:
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise PolicyValidationError(f"Unable to read policy file: {path}") from exc
    return load_policy_bytes(raw_bytes)


class PolicyEngine:
    """Deterministic YAML policy evaluator with explicit-deny precedence and fail-closed errors."""

    def __init__(
        self,
        document: PolicyDocument | None,
        load_error: str | None = None,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._document = document
        self._load_error = load_error
        self._mono_clock = mono_clock
        self._lock = threading.Lock()
        self._rate_windows: dict[str, deque[float]] = {}

    @classmethod
    def from_file(
        cls,
        path: Path,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> PolicyEngine:
        try:
            doc = load_policy_file(path)
            return cls(doc, None, mono_clock)
        except PolicyValidationError as exc:
            return cls(None, str(exc), mono_clock)

    @classmethod
    def from_yaml_string(
        cls,
        yaml_content: str,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> PolicyEngine:
        try:
            doc = load_policy_bytes(yaml_content.encode("utf-8"))
            return cls(doc, None, mono_clock)
        except PolicyValidationError as exc:
            return cls(None, str(exc), mono_clock)

    @property
    def is_loaded(self) -> bool:
        return self._document is not None

    @property
    def load_error(self) -> str | None:
        return self._load_error

    @property
    def policy_sha256(self) -> str:
        if self._document is None:
            return UNLOADED_HASH
        return self._document.sha256

    @property
    def max_retries(self) -> int:
        """Bounded output-guardrail retry budget shared by both gateway stacks.

        Falls back to the contract default of 2 when the policy failed to load, so
        a broken ruleset can never turn the retry loop into an unbounded one.
        """
        if self._document is None:
            return DEFAULT_MAX_RETRIES
        return self._document.max_retries

    def evaluate(
        self,
        call_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None,
    ) -> PolicyDecision:
        start = time.perf_counter()
        evaluated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        if self._document is None:
            return PolicyDecision(
                call_id=call_id,
                action="deny",
                matched_rule_id=POLICY_LOAD_ERROR_RULE_ID,
                reason=f"Policy failed to load or validate; failing closed: {self._load_error}",
                evaluated_at_utc=evaluated_at,
                evaluation_ms=_elapsed_ms(start),
            )

        if not tool_name:
            return PolicyDecision(
                call_id=call_id,
                action="deny",
                matched_rule_id=DEFAULT_ACTION_RULE_ID,
                reason="Empty tool name denied.",
                evaluated_at_utc=evaluated_at,
                evaluation_ms=_elapsed_ms(start),
            )

        safe_args = arguments if arguments is not None else {}

        first_deny: PolicyRule | None = None
        first_non_deny: PolicyRule | None = None

        for rule in self._document.rules:
            if not _matches_rule(rule, tool_name, safe_args):
                continue
            if rule.action == "deny":
                first_deny = rule
                break
            if first_non_deny is None:
                first_non_deny = rule

        winner = first_deny if first_deny is not None else first_non_deny
        if winner is None:
            return PolicyDecision(
                call_id=call_id,
                action=self._document.default_action,
                matched_rule_id=DEFAULT_ACTION_RULE_ID,
                reason="No matching rule; applied default_action.",
                evaluated_at_utc=evaluated_at,
                evaluation_ms=_elapsed_ms(start),
            )

        if winner.rate_limit is not None:
            if not self._try_acquire_rate_limit(winner.id, winner.rate_limit):
                return PolicyDecision(
                    call_id=call_id,
                    action="deny",
                    matched_rule_id=winner.id,
                    reason=f"Rate limit exceeded for rule {winner.id}.",
                    evaluated_at_utc=evaluated_at,
                    evaluation_ms=_elapsed_ms(start),
                )

        return PolicyDecision(
            call_id=call_id,
            action=winner.action,
            matched_rule_id=winner.id,
            reason=winner.reason,
            evaluated_at_utc=evaluated_at,
            evaluation_ms=_elapsed_ms(start),
        )

    def _try_acquire_rate_limit(self, rule_id: str, rate_limit: RateLimit) -> bool:
        now = self._mono_clock()
        cutoff = now - rate_limit.window_seconds
        with self._lock:
            timestamps = self._rate_windows.setdefault(rule_id, deque())
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()
            if len(timestamps) >= rate_limit.max_calls:
                return False
            timestamps.append(now)
            return True


def _matches_rule(rule: PolicyRule, tool_name: str, arguments: dict[str, Any]) -> bool:
    if rule.compiled_tool_pattern.match(tool_name) is None:
        return False
    for constraint in rule.arg_constraints:
        if not _matches_constraint(constraint, arguments):
            return False
    return True


def _matches_constraint(constraint: ArgConstraint, arguments: dict[str, Any]) -> bool:
    resolved = _resolve_path(arguments, constraint.path_segments)
    if resolved is _MISSING or resolved is None:
        return False

    op = constraint.operator
    if op == "equals":
        return _equals_strict(resolved, constraint.value)
    if op == "prefix":
        return isinstance(resolved, str) and resolved.startswith(str(constraint.value))
    if op == "not_prefix":
        return isinstance(resolved, str) and not resolved.startswith(str(constraint.value))
    if op == "regex":
        if not isinstance(resolved, str) or constraint.compiled_regex is None:
            return False
        return constraint.compiled_regex.search(resolved) is not None
    if op == "max_length":
        return isinstance(resolved, str) and len(resolved) <= int(constraint.value)
    return False


def _equals_strict(actual: Any, expected: str | int | bool) -> bool:
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual == expected
    if _is_strict_int(expected):
        return _is_strict_int(actual) and actual == expected
    if isinstance(expected, str):
        return isinstance(actual, str) and actual == expected
    return False


def _resolve_path(arguments: dict[str, Any], segments: tuple[str, ...]) -> Any:
    current: Any = arguments
    for segment in segments:
        if not isinstance(current, dict) or segment not in current:
            return _MISSING
        current = current[segment]
    return current


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 3)
