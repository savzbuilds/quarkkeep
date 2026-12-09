"""Deterministic input and output guardrail evaluator matching contracts/guardrails.yaml.

The engine mirrors ``quarkkeep_py.policy.engine``: the ruleset is loaded from YAML,
hashed with SHA-256 for audit correlation, every regex is pre-compiled once, and any
load or validation failure fails closed instead of degrading to "allow everything".
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Any

import yaml

UNLOADED_HASH = "unloaded"
GUARDRAIL_LOAD_ERROR_RULE_ID = "guardrail_load_error"
MAX_MESSAGES_RULE_ID = "max_messages"
MAX_PROMPT_CHARS_RULE_ID = "max_prompt_chars"
REJECT_EMPTY_RULE_ID = "reject_empty"
MAX_OUTPUT_CHARS_RULE_ID = "max_output_chars"

SUPPORTED_VERSION = "1.0"
RULE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")


class GuardrailValidationError(ValueError):
    """Raised when a guardrails YAML file fails parsing or schema validation."""


@dataclass(frozen=True)
class GuardrailPattern:
    id: str
    regex: str
    reason: str | None
    compiled_regex: re.Pattern[str]


@dataclass(frozen=True)
class InputGuardrails:
    max_messages: int
    max_prompt_chars: int
    blocked_patterns: tuple[GuardrailPattern, ...]


@dataclass(frozen=True)
class OutputGuardrails:
    max_output_chars: int
    reject_empty: bool
    secret_patterns: tuple[GuardrailPattern, ...]


@dataclass(frozen=True)
class GuardrailDocument:
    version: str
    input: InputGuardrails
    output: OutputGuardrails
    sha256: str


@dataclass(frozen=True)
class GuardrailDecision:
    """Outcome of one guardrail evaluation; ``rule_id`` names the first blocking rule."""

    allowed: bool
    rule_id: str | None
    reason: str | None

    @classmethod
    def allow(cls) -> GuardrailDecision:
        return cls(allowed=True, rule_id=None, reason=None)

    @classmethod
    def block(cls, rule_id: str, reason: str) -> GuardrailDecision:
        return cls(allowed=False, rule_id=rule_id, reason=reason)


class _StrictUniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys."""


def _construct_unique_mapping(
    loader: _StrictUniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise GuardrailValidationError(f"Duplicate YAML key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictUniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_string(mapping: dict[Any, Any], key: str, ctx: str) -> str:
    if key not in mapping:
        raise GuardrailValidationError(f"Missing required field: {ctx}.{key}")
    val = mapping[key]
    if not isinstance(val, str):
        raise GuardrailValidationError(f"Field {ctx}.{key} must be a string.")
    return val


def _optional_string(mapping: dict[Any, Any], key: str, ctx: str) -> str | None:
    if key not in mapping or mapping[key] is None:
        return None
    val = mapping[key]
    if not isinstance(val, str):
        raise GuardrailValidationError(f"Field {ctx}.{key} must be a string.")
    return val


def _require_positive_int(mapping: dict[Any, Any], key: str, ctx: str) -> int:
    if key not in mapping:
        raise GuardrailValidationError(f"Missing required field: {ctx}.{key}")
    val = mapping[key]
    if not _is_strict_int(val) or val < 1:
        raise GuardrailValidationError(f"Field {ctx}.{key} must be an integer >= 1.")
    return val


def _parse_pattern(raw: Any, ctx: str, seen_ids: set[str]) -> GuardrailPattern:
    if not isinstance(raw, dict):
        raise GuardrailValidationError(f"{ctx} must be a YAML mapping.")

    pattern_id = _require_string(raw, "id", ctx)
    if not RULE_ID_PATTERN.match(pattern_id):
        raise GuardrailValidationError(f"{ctx}.id does not match schema pattern: {pattern_id}")
    if pattern_id in seen_ids:
        raise GuardrailValidationError(f"Duplicate guardrail rule id: {pattern_id}")
    seen_ids.add(pattern_id)

    regex = _require_string(raw, "regex", ctx)
    if not regex:
        raise GuardrailValidationError(f"{ctx}.regex must not be empty.")
    try:
        compiled = re.compile(regex, re.IGNORECASE)
    except re.error as exc:
        raise GuardrailValidationError(f"{ctx}.regex is not a valid regex: {regex}") from exc

    reason = _optional_string(raw, "reason", ctx)
    return GuardrailPattern(id=pattern_id, regex=regex, reason=reason, compiled_regex=compiled)


def _parse_patterns(raw: Any, ctx: str, seen_ids: set[str]) -> tuple[GuardrailPattern, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise GuardrailValidationError(f"Field {ctx} must be a YAML sequence.")
    return tuple(_parse_pattern(item, f"{ctx}[{idx}]", seen_ids) for idx, item in enumerate(raw))


def _parse_input_guardrails(raw: Any, seen_ids: set[str]) -> InputGuardrails:
    ctx = "input"
    if not isinstance(raw, dict):
        raise GuardrailValidationError(f"Field {ctx} must be a YAML mapping.")
    return InputGuardrails(
        max_messages=_require_positive_int(raw, "max_messages", ctx),
        max_prompt_chars=_require_positive_int(raw, "max_prompt_chars", ctx),
        blocked_patterns=_parse_patterns(raw.get("blocked_patterns"), f"{ctx}.blocked_patterns", seen_ids),
    )


def _parse_output_guardrails(raw: Any, seen_ids: set[str]) -> OutputGuardrails:
    ctx = "output"
    if not isinstance(raw, dict):
        raise GuardrailValidationError(f"Field {ctx} must be a YAML mapping.")

    if "reject_empty" in raw and raw["reject_empty"] is not None:
        reject_empty = raw["reject_empty"]
        if not isinstance(reject_empty, bool):
            raise GuardrailValidationError(f"Field {ctx}.reject_empty must be a boolean.")
    else:
        # Fail closed: an absent flag keeps the stricter behaviour.
        reject_empty = True

    return OutputGuardrails(
        max_output_chars=_require_positive_int(raw, "max_output_chars", ctx),
        reject_empty=reject_empty,
        secret_patterns=_parse_patterns(raw.get("secret_patterns"), f"{ctx}.secret_patterns", seen_ids),
    )


def load_guardrails_bytes(raw_bytes: bytes) -> GuardrailDocument:
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        text = raw_bytes.decode("utf-8")
        parsed = yaml.load(text, Loader=_StrictUniqueKeyLoader)
    except (UnicodeDecodeError, yaml.YAMLError, GuardrailValidationError) as exc:
        raise GuardrailValidationError(f"Malformed YAML guardrails: {exc}") from exc

    if not isinstance(parsed, dict):
        raise GuardrailValidationError("Guardrails root must be a YAML mapping.")

    version = _require_string(parsed, "version", "guardrails")
    if version != SUPPORTED_VERSION:
        raise GuardrailValidationError(f"Unsupported guardrails version: {version}")

    if "input" not in parsed:
        raise GuardrailValidationError("Missing required field: input.")
    if "output" not in parsed:
        raise GuardrailValidationError("Missing required field: output.")

    # One id namespace across both directions so audit rows stay unambiguous.
    seen_ids: set[str] = set()
    input_guardrails = _parse_input_guardrails(parsed["input"], seen_ids)
    output_guardrails = _parse_output_guardrails(parsed["output"], seen_ids)

    return GuardrailDocument(
        version=version,
        input=input_guardrails,
        output=output_guardrails,
        sha256=sha256,
    )


def load_guardrails_file(path: Path) -> GuardrailDocument:
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise GuardrailValidationError(f"Unable to read guardrails file: {path}") from exc
    return load_guardrails_bytes(raw_bytes)


class GuardrailEngine:
    """Deterministic guardrail evaluator with first-match reporting and fail-closed errors."""

    def __init__(self, document: GuardrailDocument | None, load_error: str | None = None) -> None:
        self._document = document
        self._load_error = load_error

    @classmethod
    def from_file(cls, path: Path) -> GuardrailEngine:
        try:
            doc = load_guardrails_file(path)
            return cls(doc, None)
        except GuardrailValidationError as exc:
            return cls(None, str(exc))

    @classmethod
    def from_yaml_string(cls, yaml_content: str) -> GuardrailEngine:
        try:
            doc = load_guardrails_bytes(yaml_content.encode("utf-8"))
            return cls(doc, None)
        except GuardrailValidationError as exc:
            return cls(None, str(exc))

    @property
    def is_loaded(self) -> bool:
        return self._document is not None

    @property
    def load_error(self) -> str | None:
        return self._load_error

    @property
    def guardrails_sha256(self) -> str:
        if self._document is None:
            return UNLOADED_HASH
        return self._document.sha256

    def evaluate_input(self, messages: list[dict[str, str]]) -> GuardrailDecision:
        """Apply message count, prompt size, and injection rules before routing."""
        if self._document is None:
            return self._fail_closed()

        guardrails = self._document.input

        if len(messages) > guardrails.max_messages:
            return GuardrailDecision.block(
                MAX_MESSAGES_RULE_ID,
                f"Request carries {len(messages)} messages; the limit is {guardrails.max_messages}.",
            )

        total_chars = sum(len(_content_of(message)) for message in messages)
        if total_chars > guardrails.max_prompt_chars:
            return GuardrailDecision.block(
                MAX_PROMPT_CHARS_RULE_ID,
                f"Prompt totals {total_chars} characters; the limit is {guardrails.max_prompt_chars}.",
            )

        for message in messages:
            content = _content_of(message)
            for pattern in guardrails.blocked_patterns:
                if pattern.compiled_regex.search(content) is not None:
                    reason = pattern.reason if pattern.reason is not None else f"Blocked by rule {pattern.id}."
                    return GuardrailDecision.block(pattern.id, reason)

        return GuardrailDecision.allow()

    def evaluate_output(self, content: str | None) -> GuardrailDecision:
        """Apply emptiness, size, and secret leakage rules to a model response."""
        if self._document is None:
            return self._fail_closed()

        guardrails = self._document.output

        if guardrails.reject_empty and (content is None or not content.strip()):
            return GuardrailDecision.block(
                REJECT_EMPTY_RULE_ID,
                "Empty model output is rejected while reject_empty is enabled.",
            )

        text = content if content is not None else ""

        if len(text) > guardrails.max_output_chars:
            return GuardrailDecision.block(
                MAX_OUTPUT_CHARS_RULE_ID,
                f"Output is {len(text)} characters; the limit is {guardrails.max_output_chars}.",
            )

        for pattern in guardrails.secret_patterns:
            if pattern.compiled_regex.search(text) is not None:
                reason = pattern.reason if pattern.reason is not None else f"Blocked by rule {pattern.id}."
                return GuardrailDecision.block(pattern.id, reason)

        return GuardrailDecision.allow()

    def _fail_closed(self) -> GuardrailDecision:
        return GuardrailDecision.block(
            GUARDRAIL_LOAD_ERROR_RULE_ID,
            f"Guardrails failed to load or validate; failing closed: {self._load_error}",
        )


def _content_of(message: Any) -> str:
    """Read a message body defensively so malformed payloads still get scanned."""
    if not isinstance(message, dict):
        return ""
    raw = message.get("content")
    if raw is None:
        return ""
    return raw if isinstance(raw, str) else str(raw)
