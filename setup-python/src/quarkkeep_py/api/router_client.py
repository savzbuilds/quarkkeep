"""OpenAI-compatible HTTP client forwarding allowed tool calls."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

from quarkkeep_py.api.models import ContentBlock, ToolCallRequest, ToolCallResultModel

UPSTREAM_TIMEOUT = httpx.Timeout(5.0, connect=2.0)

# Sized for the concurrent_fanout benchmark, which fires up to 64 parallel
# /v1/chat/completions sessions. Keeping the ceiling above the fan-out width
# means the pool never queues a request, so measured latency reflects gateway
# work rather than self-inflicted connection contention.
UPSTREAM_MAX_CONNECTIONS = 100
UPSTREAM_MAX_KEEPALIVE_CONNECTIONS = 64


def parse_model_aliases(raw: str | None) -> dict[str, str]:
    """Parse the ``QUARKKEEP_MODEL_ALIASES`` env value into an alias map.

    The wire format is comma-separated ``alias=upstream_model`` pairs, e.g.
    ``'fast=LFM3-1.7B,reasoning=Qwen4-35B-A3B'``. Empty entries and malformed
    pairs (no ``=``, blank alias, or blank upstream) are ignored, and every
    token is trimmed, so a hand-edited env var with stray spaces or a trailing
    comma still routes exactly the pairs the operator meant.
    """
    aliases: dict[str, str] = {}
    if not raw:
        return aliases
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        alias, separator, upstream = entry.partition("=")
        alias = alias.strip()
        upstream = upstream.strip()
        if not separator or not alias or not upstream:
            continue
        aliases[alias] = upstream
    return aliases


class UpstreamError(RuntimeError):
    """Raised when the OpenAI-compatible upstream fails or is unreachable.

    The chat-completion loop must never silently degrade into an empty answer,
    so transport and non-2xx failures surface here and the REST layer maps them
    onto HTTP 502.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str = "upstream_error",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code


class OpenAiModelClient:
    """Forwards allowed tool calls to the configured OpenAI-compatible base URL.

    A single :class:`httpx.AsyncClient` is built on first use and then reused for
    every subsequent request, so upstream TCP connections stay warm inside one
    shared pool. This mirrors the singleton ``java.net.http.HttpClient`` held by
    ``dev.quarkkeep.router.OpenAiModelClient`` in setup-quarkus and keeps the
    concurrent fan-out benchmark fair across both stacks instead of charging
    Python a fresh TCP handshake per call.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str = "local-llama-cpp",
        default_model_name: str = "local-default",
        timeout: httpx.Timeout | None = None,
        model_aliases: dict[str, str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.default_model_name = default_model_name
        # Copy so a later mutation of the caller's dict cannot rewrite routing
        # behind the client's back.
        self.model_aliases: dict[str, str] = dict(model_aliases) if model_aliases else {}
        self._timeout = UPSTREAM_TIMEOUT if timeout is None else timeout
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    def get_default_model_name(self) -> str:
        """Model id advertised by ``GET /v1/models`` when no model is requested."""
        return self.default_model_name

    def list_advertised_models(self) -> list[str]:
        """Every model id ``GET /v1/models`` should expose.

        That is the default model plus every configured route alias, sorted by
        alias so the listing is deterministic. An alias equal to the default
        model is not advertised twice.
        """
        advertised = [self.default_model_name]
        advertised.extend(
            sorted(alias for alias in self.model_aliases if alias != self.default_model_name)
        )
        return advertised

    @property
    def pooled_client(self) -> httpx.AsyncClient | None:
        """The shared pooled client, or ``None`` before first use and after :meth:`close`."""
        return self._client

    def _acquire_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is not None and self._client_loop is not loop:
            # Only reachable when the app is driven from a second event loop, which
            # is what a per-request starlette TestClient portal does. Those sockets
            # belong to a loop that already finished, so drop the pool and rebuild
            # rather than reusing dead connections. A real server run (Uvicorn) has
            # one loop for its whole lifetime and therefore keeps a single pool.
            self._client = None
            self._client_loop = None
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                limits=httpx.Limits(
                    max_connections=UPSTREAM_MAX_CONNECTIONS,
                    max_keepalive_connections=UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
                ),
            )
            self._client_loop = loop
        return self._client

    async def close(self) -> None:
        """Close the pooled transport. Safe to call more than once."""
        client = self._client
        self._client = None
        self._client_loop = None
        if client is not None:
            await client.aclose()

    def resolve_model_id(self, requested_model_id: str | None) -> str:
        """Map a requested model id onto the upstream model id.

        A blank request falls back to the default model; a request naming a
        configured alias is rewritten to its upstream target; anything else is
        forwarded verbatim so un-aliased model ids keep working unchanged.
        """
        if requested_model_id is None or not requested_model_id.strip():
            return self.default_model_name
        aliased = self.model_aliases.get(requested_model_id)
        if aliased is not None:
            return aliased
        return requested_model_id

    async def create_chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST one OpenAI chat-completion payload upstream and return the decoded body.

        Unlike :meth:`forward_allowed_tool_call`, which folds failures into a
        tool result envelope, this raises :class:`UpstreamError` because the
        guarded chat loop has no useful answer to return without the model.
        """
        target_url = f"{self.base_url}/chat/completions"
        try:
            resp = await self._acquire_client().post(
                target_url,
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(
                f"Upstream unreachable: {exc}",
                error_code="upstream_unreachable",
            ) from exc

        if not 200 <= resp.status_code < 300:
            raise UpstreamError(
                f"Upstream returned HTTP {resp.status_code}",
                status_code=resp.status_code,
                error_code=f"upstream_http_{resp.status_code}",
            )

        try:
            parsed = resp.json()
        except ValueError as exc:
            raise UpstreamError(
                "Upstream returned a body that is not valid JSON.",
                status_code=resp.status_code,
                error_code="upstream_bad_json",
            ) from exc

        if not isinstance(parsed, dict):
            raise UpstreamError(
                "Upstream returned a JSON body that is not an object.",
                status_code=resp.status_code,
                error_code="upstream_bad_json",
            )
        return parsed

    async def forward_allowed_tool_call(
        self,
        request: ToolCallRequest,
        model_id: str,
    ) -> ToolCallResultModel:
        start = time.perf_counter()
        target_url = f"{self.base_url}/chat/completions"

        tool_payload = {
            "call_id": request.call_id,
            "tool_name": request.tool_name,
            "arguments": request.arguments,
        }
        body = {
            "model": model_id,
            "temperature": 0.0,
            "messages": [
                {
                    "role": "user",
                    "content": json.dumps(tool_payload, separators=(",", ":")),
                }
            ],
        }

        try:
            resp = await self._acquire_client().post(
                target_url,
                json=body,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            duration_ms = round((time.perf_counter() - start) * 1000.0, 3)

            if 200 <= resp.status_code < 300:
                text = _extract_assistant_content(resp.text)
                return ToolCallResultModel(
                    call_id=request.call_id,
                    status="ok",
                    content=[ContentBlock(type="text", text=text)],
                    error_code=None,
                    duration_ms=duration_ms,
                )

            return ToolCallResultModel(
                call_id=request.call_id,
                status="error",
                content=[ContentBlock(type="text", text=f"Upstream returned HTTP {resp.status_code}")],
                error_code=f"upstream_http_{resp.status_code}",
                duration_ms=duration_ms,
            )
        except httpx.HTTPError as exc:
            duration_ms = round((time.perf_counter() - start) * 1000.0, 3)
            return ToolCallResultModel(
                call_id=request.call_id,
                status="error",
                content=[ContentBlock(type="text", text=f"Upstream unreachable: {exc}")],
                error_code="upstream_unreachable",
                duration_ms=duration_ms,
            )


def _extract_assistant_content(raw_body: str) -> str:
    if not raw_body.strip():
        return ""
    try:
        parsed = json.loads(raw_body)
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return message["content"]
    except (ValueError, TypeError, AttributeError):
        pass
    return raw_body
