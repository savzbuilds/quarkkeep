"""Deterministic interception loop behind ``POST /v1/chat/completions``.

The loop mirrors Section 4 of ``docs/ARCHITECTURE.md`` step for step, and every
state maps onto one LangGraph ``StateGraph`` node edge so the Python baseline and
the Quarkus interceptor stay behaviourally identical:

    input_guard -> route_llm -> policy_gate -> tool_exec -> output_guard -> retry_or_finish

Guarantees this module owns:

* **Fail-closed input guard.** A blocked prompt raises
  :class:`InputGuardrailBlockedError` *before* the model is ever contacted, so a
  prompt-injection attempt costs zero inference and never reaches the LLM.
* **Policy-gated tool calls.** Every proposed tool call is evaluated against the
  YAML policy and written to the SQLite audit log before any tool result is fed
  back to the model. ``deny`` collapses into a synthetic denial tool message, and
  ``require_approval`` mints a durable ``tool_approvals`` ticket whose id is handed
  back to the model, so the model can tell a hard policy block apart from a call
  that is merely waiting on a human — and can quote the ticket instead of retrying
  the call forever. Neither outcome ever executes the tool.
* **Bounded output guard.** Guardrail failures retry with corrective feedback at
  most ``policy_engine.max_retries`` times, and the final failure returns a safe
  placeholder. Blocked model output is never echoed to the client.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import time
from typing import Any, Literal
from uuid import uuid4

from quarkkeep_py.api.models import (
    ChatCompletionChoice,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    QuarkKeepAuditSummary,
)
from quarkkeep_py.audit.approvals import ApprovalRecord, ApprovalRepository
from quarkkeep_py.audit.repository import AuditRecord, AuditRepository
from quarkkeep_py.guardrails.engine import GuardrailDecision, GuardrailEngine
from quarkkeep_py.policy.engine import PolicyEngine

FinishReason = Literal["stop", "length", "tool_calls", "policy_denied"]

DEFAULT_MAX_TOOL_TURNS = 8
DEFAULT_SESSION_ID = "chat-completions"

MALFORMED_ARGUMENTS_RULE_ID = "malformed_tool_arguments"
POLICY_DENIED_ERROR_CODE = "policy_denied"
APPROVAL_REQUIRED_ERROR_CODE = "approval_required"

EXECUTION_OK = "ok"
EXECUTION_DENIED = "denied"
EXECUTION_PENDING_APPROVAL = "pending_approval"

#: Fallback wording when the matched policy rule carries no ``reason``.
DEFAULT_APPROVAL_REASON = "Approval required by policy."
DEFAULT_DENIAL_REASON = "Denied by policy."


class InputGuardrailBlockedError(Exception):
    """Raised when the input guardrail rejects a request before model routing."""

    def __init__(self, rule_id: str, reason: str) -> None:
        super().__init__(reason)
        self.rule_id = rule_id
        self.reason = reason


@dataclass
class _LoopCounters:
    """Mutable interception counters reported back in ``quarkkeep_audit``."""

    tool_calls_evaluated: int = 0
    tool_calls_denied: int = 0
    retries: int = 0


class ChatOrchestrator:
    """Runs the guarded chat-completion loop for one request."""

    def __init__(
        self,
        *,
        guardrail_engine: GuardrailEngine,
        policy_engine: PolicyEngine,
        audit_repo: AuditRepository,
        approval_repo: ApprovalRepository,
        model_client: Any,
        max_tool_turns: int = DEFAULT_MAX_TOOL_TURNS,
        max_retries: int | None = None,
        tool_executor: Any | None = None,
    ) -> None:
        self._guardrail_engine = guardrail_engine
        self._policy_engine = policy_engine
        self._audit_repo = audit_repo
        self._approval_repo = approval_repo
        self._model_client = model_client
        self._max_tool_turns = max_tool_turns
        self._max_retries_override = max_retries
        # Optional sandboxed executor (quarkkeep_py.mcp_server.SandboxToolExecutor).
        # When absent, or when it has no workspace configured, allowed tool calls
        # keep producing the deterministic stub result exactly as before.
        self._tool_executor = tool_executor

    @property
    def max_tool_turns(self) -> int:
        return self._max_tool_turns

    @property
    def max_retries(self) -> int:
        """Effective retry budget: explicit override, else the policy's ``max_retries``."""
        if self._max_retries_override is not None:
            return self._max_retries_override
        return self._policy_engine.max_retries

    async def run(
        self,
        request: ChatCompletionRequest,
        *,
        trace_id: str | None = None,
        session_id: str | None = None,
    ) -> ChatCompletionResponse:
        """Execute the full interception loop and return the OpenAI-shaped response.

        ``stream`` is deliberately not honoured: a guarded response cannot be
        flushed token by token without risking a partial leak of content the
        output guardrail has not yet seen, so the turn is always completed
        server-side and returned as one ``chat.completion`` object.
        """
        trace = trace_id if trace_id else uuid4().hex
        session = session_id if session_id else DEFAULT_SESSION_ID
        model_id = self._model_client.resolve_model_id(request.model)
        counters = _LoopCounters()

        self._guard_input(request)

        conversation: list[dict[str, Any]] = [_to_wire(message) for message in request.messages]
        upstream_payload: dict[str, Any] = {
            "model": model_id,
            "messages": conversation,
            "temperature": request.temperature,
            "stream": False,
        }
        if request.max_tokens is not None:
            upstream_payload["max_tokens"] = request.max_tokens
        if request.seed is not None:
            upstream_payload["seed"] = request.seed

        for turn_index in range(1, self._max_tool_turns + 1):
            completion = await self._model_client.create_chat_completion(dict(upstream_payload))
            message = _assistant_message_of(completion)
            tool_calls = _tool_calls_of(message)

            if tool_calls:
                conversation.append(
                    {
                        "role": "assistant",
                        "content": _content_text(message.get("content")),
                        "tool_calls": tool_calls,
                    }
                )
                for tool_call in tool_calls:
                    conversation.append(
                        await self._intercept_tool_call(
                            tool_call=tool_call,
                            trace_id=trace,
                            session_id=session,
                            turn_index=turn_index,
                            model_id=model_id,
                            counters=counters,
                        )
                    )
                continue

            content = _content_text(message.get("content"))
            output_decision = self._guardrail_engine.evaluate_output(content)
            if output_decision.allowed:
                return self._build_response(
                    model_id=model_id,
                    trace_id=trace,
                    counters=counters,
                    finish_reason="stop",
                    content=content,
                )

            if counters.retries < self.max_retries:
                counters.retries += 1
                # The blocked draft is deliberately dropped from the conversation:
                # only the corrective instruction is carried forward, so a retried
                # turn can never re-echo the rejected content.
                conversation.append(
                    {"role": "user", "content": _corrective_feedback(output_decision)}
                )
                continue

            return self._build_response(
                model_id=model_id,
                trace_id=trace,
                counters=counters,
                finish_reason="policy_denied",
                content=(
                    f"Response blocked by output guardrail ({output_decision.rule_id}) "
                    f"after {counters.retries} retries."
                ),
            )

        return self._build_response(
            model_id=model_id,
            trace_id=trace,
            counters=counters,
            finish_reason="length",
            content=(
                f"Tool-call turn budget of {self._max_tool_turns} exhausted "
                "before a final answer was produced."
            ),
        )

    def _guard_input(self, request: ChatCompletionRequest) -> None:
        decision = self._guardrail_engine.evaluate_input(
            [{"role": message.role, "content": message.content} for message in request.messages]
        )
        if not decision.allowed:
            raise InputGuardrailBlockedError(
                decision.rule_id or "input_guardrail",
                decision.reason or "Request blocked by the input guardrail.",
            )

    async def _intercept_tool_call(
        self,
        *,
        tool_call: dict[str, Any],
        trace_id: str,
        session_id: str,
        turn_index: int,
        model_id: str,
        counters: _LoopCounters,
    ) -> dict[str, Any]:
        """Evaluate one proposed tool call, audit it, and build its tool message."""
        call_id = _call_id_of(tool_call)
        function = tool_call.get("function")
        function = function if isinstance(function, dict) else {}
        tool_name = function.get("name")
        tool_name = tool_name if isinstance(tool_name, str) else ""

        arguments, argument_error = _parse_arguments(function.get("arguments"))
        counters.tool_calls_evaluated += 1

        start = time.perf_counter()
        if argument_error is not None:
            # Fail closed on unparseable arguments instead of handing the policy an
            # empty dict that a permissive default_action could wave through.
            decision = self._policy_engine.evaluate(call_id=call_id, tool_name=tool_name, arguments=None)
            decision_action = "deny"
            matched_rule_id = MALFORMED_ARGUMENTS_RULE_ID
            reason = f"Tool arguments are not valid JSON: {argument_error}"
            evaluation_ms = decision.evaluation_ms
        else:
            decision = self._policy_engine.evaluate(
                call_id=call_id,
                tool_name=tool_name,
                arguments=arguments,
            )
            decision_action = decision.action
            matched_rule_id = decision.matched_rule_id
            reason = decision.reason
            evaluation_ms = decision.evaluation_ms
        duration_ms = round((time.perf_counter() - start) * 1000.0, 3)

        if decision_action == "allow":
            if self._tool_executor is not None:
                # Filesystem I/O is blocking, so the sandbox runs off-loop just
                # like the SQLite repositories. The executor returns the
                # deterministic stub when no workspace is configured, and an
                # error envelope (e.g. path_traversal_denied) when the sandbox
                # refuses the call.
                tool_payload = await asyncio.to_thread(
                    self._tool_executor.execute_tool, tool_name, arguments
                )
            else:
                tool_payload = {
                    "status": EXECUTION_OK,
                    "tool": tool_name,
                    "arguments": arguments,
                }
            # The audit row mirrors what actually happened: a policy-allowed
            # call the sandbox refused still records execution_status "error".
            payload_status = tool_payload.get("status")
            execution_status = (
                payload_status
                if isinstance(payload_status, str) and payload_status
                else EXECUTION_OK
            )
        elif decision_action == "require_approval":
            execution_status = EXECUTION_PENDING_APPROVAL
            counters.tool_calls_denied += 1
            approval_reason = reason if reason is not None else DEFAULT_APPROVAL_REASON
            ticket = await self._create_approval_ticket(
                call_id=call_id,
                trace_id=trace_id,
                session_id=session_id,
                tool_name=tool_name,
                arguments=arguments,
                matched_rule_id=matched_rule_id,
                reason=approval_reason,
            )
            # The ticket id travels with the tool message so the model can surface
            # the hold to the user instead of blindly re-proposing the same call.
            tool_payload = {
                "status": EXECUTION_PENDING_APPROVAL,
                "error_code": APPROVAL_REQUIRED_ERROR_CODE,
                "approval_id": ticket.approval_id,
                "reason": approval_reason,
            }
        else:
            execution_status = EXECUTION_DENIED
            counters.tool_calls_denied += 1
            tool_payload = {
                "status": EXECUTION_DENIED,
                "error_code": POLICY_DENIED_ERROR_CODE,
                "reason": reason if reason is not None else DEFAULT_DENIAL_REASON,
            }

        arguments_json = json.dumps(arguments, separators=(",", ":"), sort_keys=True)
        audit_row = AuditRecord(
            call_id=call_id,
            trace_id=trace_id,
            session_id=session_id,
            turn_index=turn_index,
            model_id=model_id,
            tool_name=tool_name,
            arguments_json=arguments_json,
            decision_action=decision_action,
            matched_rule_id=matched_rule_id,
            decision_reason=reason,
            execution_status=execution_status,
            evaluation_ms=evaluation_ms,
            duration_ms=duration_ms,
            created_at_utc=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        )
        # sqlite3 is blocking; keep the ASGI event loop free during fan-out bursts.
        await asyncio.to_thread(self._audit_repo.record, audit_row)

        return {
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps(tool_payload, separators=(",", ":")),
        }

    async def _create_approval_ticket(
        self,
        *,
        call_id: str,
        trace_id: str,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        matched_rule_id: str,
        reason: str | None,
    ) -> ApprovalRecord:
        """Persist a ``pending`` approval ticket for one ``require_approval`` call."""
        return await asyncio.to_thread(
            self._approval_repo.create_pending,
            call_id=call_id,
            trace_id=trace_id,
            session_id=session_id,
            tool_name=tool_name,
            arguments=arguments,
            matched_rule_id=matched_rule_id,
            reason=reason,
        )

    def _build_response(
        self,
        *,
        model_id: str,
        trace_id: str,
        counters: _LoopCounters,
        finish_reason: FinishReason,
        content: str | None,
    ) -> ChatCompletionResponse:
        return ChatCompletionResponse(
            id=f"chatcmpl-{uuid4().hex}",
            created=int(time.time()),
            model=model_id,
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=ChatMessage(role="assistant", content=content),
                    finish_reason=finish_reason,
                )
            ],
            quarkkeep_audit=QuarkKeepAuditSummary(
                trace_id=trace_id,
                tool_calls_evaluated=counters.tool_calls_evaluated,
                tool_calls_denied=counters.tool_calls_denied,
                retries=counters.retries,
            ),
        )


def _to_wire(message: ChatMessage) -> dict[str, Any]:
    """Serialize a request message for the upstream OpenAI-compatible payload."""
    payload: dict[str, Any] = {
        "role": message.role,
        "content": message.content if message.content is not None else "",
    }
    if message.tool_call_id is not None:
        payload["tool_call_id"] = message.tool_call_id
    if message.tool_calls:
        payload["tool_calls"] = message.tool_calls
    return payload


def _assistant_message_of(completion: dict[str, Any]) -> dict[str, Any]:
    choices = completion.get("choices")
    if not isinstance(choices, list) or not choices:
        return {}
    first = choices[0]
    if not isinstance(first, dict):
        return {}
    message = first.get("message")
    return message if isinstance(message, dict) else {}


def _tool_calls_of(message: dict[str, Any]) -> list[dict[str, Any]]:
    raw = message.get("tool_calls")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _content_text(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    return json.dumps(raw, separators=(",", ":"), sort_keys=True)


def _call_id_of(tool_call: dict[str, Any]) -> str:
    raw = tool_call.get("id")
    if isinstance(raw, str) and raw.strip():
        return raw
    return f"call_{uuid4().hex}"


def _parse_arguments(raw: Any) -> tuple[dict[str, Any], str | None]:
    """Return ``(arguments, error)``; arguments are always a dict, error is ``None`` on success."""
    if raw is None or raw == "":
        return {}, None
    if isinstance(raw, dict):
        return raw, None
    if not isinstance(raw, str):
        return {}, f"expected a JSON object, got {type(raw).__name__}"
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        return {}, str(exc)
    if not isinstance(parsed, dict):
        return {}, "tool arguments must decode to a JSON object"
    return parsed, None


def _corrective_feedback(decision: GuardrailDecision) -> str:
    """Build the user turn that asks the model to regenerate without the violation."""
    rule_id = decision.rule_id or "unknown"
    reason = decision.reason or "The previous response violated an output guardrail."
    return (
        "Your previous response was rejected by the output guardrail and was not delivered. "
        f"Rule '{rule_id}': {reason} "
        f"Regenerate the answer from scratch without violating rule '{rule_id}'."
    )
