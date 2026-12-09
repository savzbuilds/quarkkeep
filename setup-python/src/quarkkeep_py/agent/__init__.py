"""Guardrail and policy interception orchestration for the chat-completion surface.

``ChatOrchestrator`` walks the deterministic state machine described in Section 4
of ``docs/ARCHITECTURE.md`` (``input_guard -> route_llm -> policy_gate ->
tool_exec -> output_guard -> retry_or_finish``) with explicit, typed edges rather
than hidden prompt wrappers, so both gateway stacks block and retry identically.
"""

from __future__ import annotations

from quarkkeep_py.agent.orchestrator import (
    DEFAULT_APPROVAL_REASON,
    DEFAULT_DENIAL_REASON,
    DEFAULT_MAX_TOOL_TURNS,
    ChatOrchestrator,
    InputGuardrailBlockedError,
)

__all__ = [
    "DEFAULT_APPROVAL_REASON",
    "DEFAULT_DENIAL_REASON",
    "DEFAULT_MAX_TOOL_TURNS",
    "ChatOrchestrator",
    "InputGuardrailBlockedError",
]
