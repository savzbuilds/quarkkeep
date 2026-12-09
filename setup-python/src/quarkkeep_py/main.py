"""FastAPI entrypoint implementing the shared QuarkKeep HTTP and policy contracts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from quarkkeep_py.agent import ChatOrchestrator, InputGuardrailBlockedError
from quarkkeep_py.api.models import (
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
from quarkkeep_py.api.router_client import OpenAiModelClient, UpstreamError
from quarkkeep_py.audit.repository import AuditRecord, AuditRepository
from quarkkeep_py.guardrails.engine import GuardrailEngine
from quarkkeep_py.policy.engine import PolicyEngine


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

    policy_engine = PolicyEngine.from_file(resolved_policy_path)
    guardrail_engine = GuardrailEngine.from_file(resolved_guardrails_path)
    audit_repo = AuditRepository(resolved_audit_db)
    model_client = OpenAiModelClient(
        base_url=resolved_model_base_url,
        api_key=api_key,
        default_model_name=default_model,
    )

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
        model_client=model_client,
    )

    gateway.state.policy_engine = policy_engine
    gateway.state.guardrail_engine = guardrail_engine
    gateway.state.audit_repo = audit_repo
    gateway.state.model_client = model_client
    gateway.state.chat_orchestrator = chat_orchestrator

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
        return ModelListResponse(data=[ModelObject(id=model_client.get_default_model_name())])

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
            msg = decision.reason if decision.reason is not None else "Approval required by policy."
            result = ToolCallResultModel(
                call_id=request.call_id,
                status="pending_approval",
                content=[ContentBlock(type="text", text=msg)],
                error_code="approval_required",
                duration_ms=0.0,
            )
        else:
            msg = decision.reason if decision.reason is not None else "Denied by policy."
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

    return gateway


app = create_app()
