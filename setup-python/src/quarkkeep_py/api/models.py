"""Pydantic v2 models mirroring contracts/mcp-tool-call.schema.yaml and OpenAPI contract."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    stack: str
    policy_sha256: str


class ModelObject(BaseModel):
    """One entry of the OpenAI-compatible model listing."""

    id: str
    object: Literal["model"] = "model"


class ModelListResponse(BaseModel):
    """``GET /v1/models`` envelope from contracts/openai-endpoint.openapi.yaml."""

    object: Literal["list"] = "list"
    data: list[ModelObject]


class ToolCallRequest(BaseModel):
    call_id: str = Field(min_length=1)
    trace_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    turn_index: int = Field(ge=0)
    model_id: str | None = None
    tool_name: str = Field(min_length=1)
    arguments: dict[str, Any]
    requested_at_utc: str = Field(min_length=1)


class PolicyDecisionModel(BaseModel):
    call_id: str
    action: Literal["allow", "deny", "require_approval"]
    matched_rule_id: str
    reason: str | None = None
    evaluated_at_utc: str
    evaluation_ms: float = Field(ge=0.0)


class ContentBlock(BaseModel):
    type: Literal["text", "json"] = "text"
    text: str


class ToolCallResultModel(BaseModel):
    call_id: str
    status: Literal["ok", "denied", "pending_approval", "guardrail_blocked", "error"]
    content: list[ContentBlock] = Field(default_factory=list)
    error_code: str | None = None
    duration_ms: float = Field(ge=0.0)


class ToolCallResponse(BaseModel):
    call_id: str
    policy_sha256: str
    decision: PolicyDecisionModel
    result: ToolCallResultModel


class ChatMessage(BaseModel):
    """One OpenAI-compatible conversation turn.

    ``tool_calls`` stays an untyped list of dicts because the upstream provider
    shape (``id``, ``type``, ``function.name``, ``function.arguments``) is passed
    through to the policy engine verbatim rather than re-modelled here.
    """

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = ""
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ChatCompletionRequest(BaseModel):
    """``POST /v1/chat/completions`` request body from the shared OpenAPI contract."""

    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    temperature: float = 0.0
    seed: int | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    stream: bool = False


class ChatCompletionChoice(BaseModel):
    index: int
    message: ChatMessage
    finish_reason: Literal["stop", "length", "tool_calls", "policy_denied"]


class QuarkKeepAuditSummary(BaseModel):
    """QuarkKeep-only extension carrying the interception counters for one request."""

    trace_id: str
    tool_calls_evaluated: int = Field(ge=0)
    tool_calls_denied: int = Field(ge=0)
    retries: int = Field(ge=0)


class ChatCompletionResponse(BaseModel):
    """``POST /v1/chat/completions`` 200 body: OpenAI fields plus ``quarkkeep_audit``."""

    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    quarkkeep_audit: QuarkKeepAuditSummary
