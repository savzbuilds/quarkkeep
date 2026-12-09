"""OpenAI-compatible HTTP client forwarding allowed tool calls."""

from __future__ import annotations

import json
import time

import httpx

from quarkkeep_py.api.models import ContentBlock, ToolCallRequest, ToolCallResultModel


class OpenAiModelClient:
    """Forwards allowed tool calls to the configured OpenAI-compatible base URL."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "local-llama-cpp",
        default_model_name: str = "local-default",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.default_model_name = default_model_name

    def resolve_model_id(self, requested_model_id: str | None) -> str:
        if requested_model_id is None or not requested_model_id.strip():
            return self.default_model_name
        return requested_model_id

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
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0)) as client:
                resp = await client.post(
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
