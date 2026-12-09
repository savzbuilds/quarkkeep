"""FastAPI entrypoint implementing the shared QuarkKeep HTTP and policy contracts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Literal

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from quarkkeep_py.agent import (
    DEFAULT_APPROVAL_REASON,
    DEFAULT_DENIAL_REASON,
    ChatOrchestrator,
    InputGuardrailBlockedError,
)
from quarkkeep_py.api.models import (
    ApprovalDecisionRequest,
    ApprovalListResponse,
    ApprovalRecordModel,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ContentBlock,
    HealthResponse,
    ModelListResponse,
    ModelObject,
    PolicyDecisionModel,
    ToolCallRequest,
    ToolCallResponse,
    ToolCallResultModel,
)
from quarkkeep_py.api.router_client import (
    OpenAiModelClient,
    UpstreamError,
    parse_model_aliases,
)
from quarkkeep_py.audit.approvals import (
    STATUS_APPROVED,
    STATUS_REJECTED,
    ApprovalConflictError,
    ApprovalNotFoundError,
    ApprovalRecord,
    ApprovalRepository,
    ApprovalStatus,
    decode_arguments,
    utc_now_rfc3339,
)
from quarkkeep_py.audit.repository import AuditRecord, AuditRepository
from quarkkeep_py.guardrails.engine import GuardrailEngine
from quarkkeep_py.mcp_server import SandboxToolExecutor
from quarkkeep_py.policy.engine import PolicyEngine

logger = logging.getLogger(__name__)

APPROVAL_NOT_FOUND_CODE = "approval_not_found"
APPROVAL_ALREADY_DECIDED_CODE = "approval_already_decided"

# Tools the gateway executes inside the sandbox once an operator approves them.
# Keeping this explicit means a future require_approval tool is never run on
# disk before someone has decided that it is safe to sandbox.
SANDBOX_EXECUTABLE_TOOLS = frozenset({"fs.write_file", "fs.read_file"})

# Sentinel fields for the operator-decision audit row. ``tool_approvals`` does not
# persist a model id or a turn index, so the decision row records documented
# placeholders rather than inventing values that would not survive a join.
DECISION_AUDIT_CALL_ID_PREFIX = "approval-"
DECISION_AUDIT_MODEL_ID = "unknown"
DECISION_AUDIT_TURN_INDEX = 0


def create_app(
    policy_path: Path | str | None = None,
    guardrails_path: Path | str | None = None,
    audit_db_path: Path | str | None = None,
    model_base_url: str | None = None,
) -> FastAPI:
    resolved_policy_path = Path(
        policy_path
        if policy_path is not None
        else os.environ.get("QUARKKEEP_POLICY_PATH", "../contracts/default-policy.yaml")
    )
    resolved_guardrails_path = Path(
        guardrails_path
        if guardrails_path is not None
        else os.environ.get("QUARKKEEP_GUARDRAILS_PATH", "../contracts/guardrails.yaml")
    )
    # One database file holds both tool_audit_log and tool_approvals, so an operator
    # review is visible to whichever stack owns the file (contracts/approvals.schema.yaml).
    resolved_audit_db = (
        str(audit_db_path)
        if audit_db_path is not None
        else os.environ.get("QUARKKEEP_AUDIT_DB", "./quarkkeep-python-audit.db")
    )
    resolved_model_base_url = (
        model_base_url
        if model_base_url is not None
        else os.environ.get("QUARKKEEP_MODEL_BASE_URL", "http://localhost:8080/v1")
    )
    api_key = os.environ.get("QUARKKEEP_MODEL_API_KEY", "local-llama-cpp")
    default_model = os.environ.get("QUARKKEEP_MODEL_NAME", "local-default")
    # Optional multi-model routing table: 'fast=LFM3-1.7B,reasoning=Qwen4-35B-A3B'.
    resolved_model_aliases = parse_model_aliases(os.environ.get("QUARKKEEP_MODEL_ALIASES", ""))
    # Optional sandbox root for fs.* tool execution; blank keeps the gateway on
    # the deterministic stub so existing tests and benchmarks are untouched.
    resolved_workspace_dir = os.environ.get("QUARKKEEP_WORKSPACE_DIR", "")

    policy_engine = PolicyEngine.from_file(resolved_policy_path)
    guardrail_engine = GuardrailEngine.from_file(resolved_guardrails_path)
    audit_repo = AuditRepository(resolved_audit_db)
    approval_repo = ApprovalRepository(resolved_audit_db)
    model_client = OpenAiModelClient(
        base_url=resolved_model_base_url,
        api_key=api_key,
        default_model_name=default_model,
        model_aliases=resolved_model_aliases,
    )
    sandbox_tool_executor = SandboxToolExecutor(workspace_dir=resolved_workspace_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """Own the pooled upstream client for the lifetime of the server."""
        try:
            yield
        finally:
            await model_client.close()

    gateway = FastAPI(
        title="QuarkKeep Python Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    chat_orchestrator = ChatOrchestrator(
        guardrail_engine=guardrail_engine,
        policy_engine=policy_engine,
        audit_repo=audit_repo,
        approval_repo=approval_repo,
        model_client=model_client,
        tool_executor=sandbox_tool_executor,
    )

    gateway.state.policy_engine = policy_engine
    gateway.state.guardrail_engine = guardrail_engine
    gateway.state.audit_repo = audit_repo
    gateway.state.approval_repo = approval_repo
    gateway.state.model_client = model_client
    gateway.state.chat_orchestrator = chat_orchestrator
    gateway.state.sandbox_tool_executor = sandbox_tool_executor

    @gateway.exception_handler(InputGuardrailBlockedError)
    async def input_guardrail_blocked(
        _request: Request,
        exc: InputGuardrailBlockedError,
    ) -> JSONResponse:
        """Input guardrail rejections surface as 403 policy_denied, never as a 500."""
        return JSONResponse(
            status_code=403,
            content={
                "error": {
                    "code": "policy_denied",
                    "rule_id": exc.rule_id,
                    "message": exc.reason,
                }
            },
        )

    @gateway.exception_handler(UpstreamError)
    async def upstream_failed(_request: Request, exc: UpstreamError) -> JSONResponse:
        """An unreachable or failing model backend is a bad gateway, not a policy denial."""
        return JSONResponse(
            status_code=502,
            content={"error": {"code": exc.error_code, "message": exc.message}},
        )

    @gateway.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            stack="python-cpython",
            policy_sha256=policy_engine.policy_sha256,
        )

    @gateway.get("/v1/models", response_model=ModelListResponse)
    async def list_models() -> ModelListResponse:
        """Advertise the default model plus every configured route alias."""
        return ModelListResponse(
            data=[ModelObject(id=model_id) for model_id in model_client.list_advertised_models()]
        )

    @gateway.post("/v1/chat/completions", response_model=ChatCompletionResponse)
    async def create_chat_completion(
        request: ChatCompletionRequest,
    ) -> ChatCompletionResponse:
        """Policy-gated chat completion: input guard, tool policy loop, output guard."""
        return await chat_orchestrator.run(request)

    @gateway.post("/v1/tool-calls", response_model=ToolCallResponse)
    async def handle_tool_call(request: ToolCallRequest) -> ToolCallResponse:
        model_id = model_client.resolve_model_id(request.model_id)
        decision = policy_engine.evaluate(
            call_id=request.call_id,
            tool_name=request.tool_name,
            arguments=request.arguments,
        )

        if decision.action == "allow":
            result = await model_client.forward_allowed_tool_call(request, model_id)
        elif decision.action == "require_approval":
            msg = decision.reason if decision.reason is not None else DEFAULT_APPROVAL_REASON
            # The call is never executed; it becomes a ticket an operator can decide
            # later through /v1/approvals, and the id is handed back to the caller.
            ticket = await asyncio.to_thread(
                approval_repo.create_pending,
                call_id=request.call_id,
                trace_id=request.trace_id,
                session_id=request.session_id,
                tool_name=request.tool_name,
                arguments=request.arguments,
                matched_rule_id=decision.matched_rule_id,
                reason=msg,
            )
            result = ToolCallResultModel(
                call_id=request.call_id,
                status="pending_approval",
                content=[ContentBlock(type="text", text=msg)],
                error_code="approval_required",
                duration_ms=0.0,
                approval_id=ticket.approval_id,
            )
        else:
            msg = decision.reason if decision.reason is not None else DEFAULT_DENIAL_REASON
            result = ToolCallResultModel(
                call_id=request.call_id,
                status="denied",
                content=[ContentBlock(type="text", text=msg)],
                error_code="policy_denied",
                duration_ms=0.0,
            )

        arguments_json = json.dumps(request.arguments, separators=(",", ":"))
        audit_row = AuditRecord(
            call_id=request.call_id,
            trace_id=request.trace_id,
            session_id=request.session_id,
            turn_index=request.turn_index,
            model_id=model_id,
            tool_name=request.tool_name,
            arguments_json=arguments_json,
            decision_action=decision.action,
            matched_rule_id=decision.matched_rule_id,
            decision_reason=decision.reason,
            execution_status=result.status,
            evaluation_ms=decision.evaluation_ms,
            duration_ms=result.duration_ms,
            created_at_utc=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        )
        await asyncio.to_thread(audit_repo.record, audit_row)

        decision_model = PolicyDecisionModel(
            call_id=decision.call_id,
            action=decision.action,
            matched_rule_id=decision.matched_rule_id,
            reason=decision.reason,
            evaluated_at_utc=decision.evaluated_at_utc,
            evaluation_ms=decision.evaluation_ms,
        )
        return ToolCallResponse(
            call_id=request.call_id,
            policy_sha256=policy_engine.policy_sha256,
            decision=decision_model,
            result=result,
        )

    @gateway.get("/v1/approvals", response_model=ApprovalListResponse)
    async def list_approvals(
        status: Literal["pending", "approved", "rejected"] | None = None,
    ) -> ApprovalListResponse:
        """List approval tickets newest-first, optionally filtered by status."""
        records = await asyncio.to_thread(approval_repo.list, status)
        return ApprovalListResponse(data=[_to_approval_model(record) for record in records])

    @gateway.get(
        "/v1/approvals/{approval_id}",
        response_model=ApprovalRecordModel,
        responses={404: {"description": "No ticket exists for this approval_id."}},
    )
    async def get_approval(approval_id: str) -> ApprovalRecordModel:
        """Fetch one approval ticket, or 404 when no such ticket exists."""
        record = await asyncio.to_thread(approval_repo.find, approval_id)
        if record is None:
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": APPROVAL_NOT_FOUND_CODE,
                        "message": f"Unknown approval_id: {approval_id}",
                    }
                },
            )
        return _to_approval_model(record)

    @gateway.post(
        "/v1/approvals/{approval_id}/approve",
        response_model=ApprovalRecordModel,
        responses={
            404: {"description": "No ticket exists for this approval_id."},
            409: {"description": "The ticket was already decided."},
        },
    )
    async def approve_approval(
        approval_id: str,
        body: ApprovalDecisionRequest,
    ) -> Response:
        """Operator approves a pending ticket: ``pending -> approved`` plus an audit row."""
        return await _decide_approval(
            approval_id,
            body,
            status=STATUS_APPROVED,
            audit_action="approved_by_operator",
        )

    @gateway.post(
        "/v1/approvals/{approval_id}/reject",
        response_model=ApprovalRecordModel,
        responses={
            404: {"description": "No ticket exists for this approval_id."},
            409: {"description": "The ticket was already decided."},
        },
    )
    async def reject_approval(
        approval_id: str,
        body: ApprovalDecisionRequest,
    ) -> Response:
        """Operator rejects a pending ticket: ``pending -> rejected`` plus an audit row."""
        return await _decide_approval(
            approval_id,
            body,
            status=STATUS_REJECTED,
            audit_action="rejected_by_operator",
        )

    async def _decide_approval(
        approval_id: str,
        body: ApprovalDecisionRequest,
        *,
        status: ApprovalStatus,
        audit_action: str,
    ) -> Response:
        """Shared body of the approve and reject endpoints.

        The status transition is committed first and the audit row second, so a
        crash in between can never leave an audit row claiming a decision that was
        not taken. Errors are returned as ``JSONResponse`` rather than raised, to
        keep the ``{"error": {...}}`` envelope this gateway already uses for
        guardrail and upstream failures instead of FastAPI's ``{"detail": ...}``.
        """
        start = time.perf_counter()
        try:
            record = await asyncio.to_thread(
                approval_repo.decide,
                approval_id,
                status=status,
                reviewer=body.reviewer,
                review_reason=body.reason,
            )
        except ApprovalNotFoundError:
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": APPROVAL_NOT_FOUND_CODE,
                        "message": f"Unknown approval_id: {approval_id}",
                    }
                },
            )
        except ApprovalConflictError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "error": {
                        "code": APPROVAL_ALREADY_DECIDED_CODE,
                        "current_status": exc.current_status,
                        "message": f"Approval {approval_id} is already {exc.current_status}.",
                    }
                },
            )
        duration_ms = round((time.perf_counter() - start) * 1000.0, 3)

        audit_row = _decision_audit_row(
            record,
            audit_action=audit_action,
            reviewer=body.reviewer,
            review_reason=body.reason,
            duration_ms=duration_ms,
        )
        await asyncio.to_thread(audit_repo.record, audit_row)

        if status == STATUS_APPROVED:
            # The approval is now durable, so the approved fs.* call is executed
            # inside the sandbox right after: with QUARKKEEP_WORKSPACE_DIR set,
            # an approved fs.write_file genuinely lands on disk. The response
            # stays the untouched ApprovalRecord schema (contracts/approvals.
            # schema.yaml), and an executor failure can never turn a committed
            # decision into a 500.
            await _execute_approved_tool(record, sandbox_tool_executor)

        return JSONResponse(status_code=200, content=_to_approval_model(record).model_dump())

    return gateway


async def _execute_approved_tool(
    record: ApprovalRecord,
    sandbox_tool_executor: SandboxToolExecutor,
) -> None:
    """Best-effort sandbox execution of one approved ``fs.*`` ticket.

    Runs only for tools on the sandbox allow-list; an unconfigured executor is
    a no-op stub, so this is safe (and cheap) whether or not
    ``QUARKKEEP_WORKSPACE_DIR`` was set.
    """
    if record.tool_name not in SANDBOX_EXECUTABLE_TOOLS:
        return
    try:
        await asyncio.to_thread(
            sandbox_tool_executor.execute_tool,
            record.tool_name,
            decode_arguments(record.arguments_json),
        )
    except Exception:  # noqa: BLE001 - a sandbox failure must not lose the decision
        logger.exception(
            "Sandbox execution failed for approved ticket %s (%s)",
            record.approval_id,
            record.tool_name,
        )


def _to_approval_model(record: ApprovalRecord) -> ApprovalRecordModel:
    """Project a stored ticket onto the REST shape, decoding ``arguments_json``."""
    return ApprovalRecordModel(
        approval_id=record.approval_id,
        call_id=record.call_id,
        trace_id=record.trace_id,
        session_id=record.session_id,
        tool_name=record.tool_name,
        arguments=decode_arguments(record.arguments_json),
        matched_rule_id=record.matched_rule_id,
        reason=record.reason,
        status=record.status,  # type: ignore[arg-type]
        reviewer=record.reviewer,
        review_reason=record.review_reason,
        created_at_utc=record.created_at_utc,
        reviewed_at_utc=record.reviewed_at_utc,
    )


def _decision_audit_row(
    record: ApprovalRecord,
    *,
    audit_action: str,
    reviewer: str,
    review_reason: str | None,
    duration_ms: float,
) -> AuditRecord:
    """Build the ``tool_audit_log`` row that records one operator decision.

    ``tool_audit_log`` is keyed on ``call_id``, so the decision row is prefixed
    with ``approval-`` to keep it distinct from the original interception row for
    the same tool call: auditing a review must never overwrite the decision that
    caused it.
    """
    return AuditRecord(
        call_id=f"{DECISION_AUDIT_CALL_ID_PREFIX}{record.approval_id}",
        trace_id=record.trace_id,
        session_id=record.session_id,
        turn_index=DECISION_AUDIT_TURN_INDEX,
        model_id=DECISION_AUDIT_MODEL_ID,
        tool_name=record.tool_name,
        arguments_json=record.arguments_json,
        decision_action=audit_action,
        matched_rule_id=record.matched_rule_id,
        decision_reason=review_reason if review_reason is not None else f"{audit_action} by {reviewer}",
        execution_status=record.status,
        evaluation_ms=0.0,
        duration_ms=duration_ms,
        created_at_utc=utc_now_rfc3339(),
    )


app = create_app()
