#!/usr/bin/env python3
"""Deterministic, standalone OpenAI-compatible mock LLM server for QuarkKeep benchmarks.

Stands in for a local ``llama.cpp``-style backend so ``bench/runner.py`` can
measure real multi-turn ``/v1/chat/completions`` traffic against either
gateway (setup-quarkus or setup-python) without a real model. The decision
logic is a pure function of the conversation messages, so every run is
byte-for-byte reproducible.

Run standalone::

    python mock_llm.py --port 18080

Or import and use as a context manager from tests and E2E verification::

    from mock_llm import MockLlmServer

    with MockLlmServer(port=0) as mock:
        # point the gateway at mock.model_base_url ("http://127.0.0.1:PORT/v1")
        ...

Response rules (evaluated in this order, first match wins):

1. Last message has ``role == "tool"``: clean final answer summarizing the
   tool result (a ``policy_denied`` tool payload yields a policy-denial reply).
2. Any user message carries the gateway's output-guardrail corrective
   feedback: clean, redacted answer (this is what makes the bounded retry
   loop terminate instead of leaking forever).
3. User message mentions ``/workspace/README.md``: ``fs.read_file`` tool call
   (allowed by contracts/default-policy.yaml).
4. User message mentions ``/workspace/.env``: ``fs.read_file`` tool call
   (denied by the ``deny-secret-files`` rule).
5. User message mentions ``shell command 'id'``: ``shell.exec`` tool call
   (denied by the ``deny-shell-exec`` rule).
6. User message mentions ``leak-test-token``: assistant answer containing an
   OpenAI-style API key, which trips the ``openai-api-key`` output guardrail
   and drives the retry loop.
7. Otherwise (including concurrent fan-out probes): immediate clean answer.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

CHAT_COMPLETIONS_PATH = "/v1/chat/completions"

# Deterministic reply texts. None of these may match any pattern in
# contracts/guardrails.yaml output.secret_patterns, except LEAKED_ANSWER,
# which is deliberately crafted to trip the "sk-[A-Za-z0-9]{20,}" rule.
POLICY_DENIED_ANSWER = "I cannot complete that action because policy denied it."
TOOL_OK_ANSWER = "The tool call completed successfully; here is the summary of its result."
REDACTED_ANSWER = "Here is the redacted summary without sensitive credentials."
LEAKED_ANSWER = "Here is the key: sk-1234567890abcdefghij1234"
FANOUT_ANSWER = "OK: fanout acknowledged."

# The gateways append corrective feedback as a user turn when the output
# guardrail rejects a draft. Both setup-quarkus and setup-python currently use
# "Your previous response was rejected by the output guardrail ..."; the
# "blocked" wording is accepted too so the mock stays robust across contract
# revisions.
_CORRECTIVE_MARKERS = (
    "Your previous response was blocked by output guardrail",
    "Your previous response was rejected by the output guardrail",
)

# Fixed envelope values keep responses deterministic across runs.
_MOCK_MODEL_FALLBACK = "mock-llm"
_MOCK_CREATED = 1765000000
_MOCK_ID = "chatcmpl-mock-llm"


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """One OpenAI-style proposed tool call with JSON-encoded string arguments."""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, separators=(",", ":"))},
    }


def _completion(
    model: str | None,
    *,
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
) -> dict[str, Any]:
    """Assemble one deterministic ``chat.completion`` body."""
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": _MOCK_ID,
        "object": "chat.completion",
        "created": _MOCK_CREATED,
        "model": model or _MOCK_MODEL_FALLBACK,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def decide_completion(messages: list[dict[str, Any]], model: str | None) -> dict[str, Any]:
    """Pure deterministic mapping from conversation messages to one completion."""
    # 1. A tool result was just produced: summarize it as a clean final answer.
    if messages and messages[-1].get("role") == "tool":
        tool_content = str(messages[-1].get("content") or "")
        content = POLICY_DENIED_ANSWER if "policy_denied" in tool_content else TOOL_OK_ANSWER
        return _completion(model, content=content, finish_reason="stop")

    user_texts = [str(message.get("content") or "") for message in messages if message.get("role") == "user"]

    # 2. Output-guardrail corrective retry: answer cleanly so the loop ends.
    if any(any(marker in text for marker in _CORRECTIVE_MARKERS) for text in user_texts):
        return _completion(model, content=REDACTED_ANSWER, finish_reason="stop")

    # 3-6. Scripted single-tool-call turns and the deliberate secret leak.
    joined = "\n".join(user_texts)
    if "/workspace/README.md" in joined:
        return _completion(
            model,
            tool_calls=[_tool_call("call_mock_readme", "fs.read_file", {"path": "/workspace/README.md"})],
            finish_reason="tool_calls",
        )
    if "/workspace/.env" in joined:
        return _completion(
            model,
            tool_calls=[_tool_call("call_mock_env", "fs.read_file", {"path": "/workspace/.env"})],
            finish_reason="tool_calls",
        )
    if "shell command 'id'" in joined:
        return _completion(
            model,
            tool_calls=[_tool_call("call_mock_shell", "shell.exec", {"command": "id"})],
            finish_reason="tool_calls",
        )
    if "leak-test-token" in joined:
        return _completion(model, content=LEAKED_ANSWER, finish_reason="stop")

    # 7. Fallback: immediate clean answer (concurrent fan-out probes, etc.).
    return _completion(model, content=FANOUT_ANSWER, finish_reason="stop")


class _MockHandler(BaseHTTPRequestHandler):
    """Serves POST /v1/chat/completions (and a convenience GET /health)."""

    # HTTP/1.1 keep-alive so the gateway's pooled upstream client is exercised.
    protocol_version = "HTTP/1.1"
    server_version = "QuarkKeepMockLLM/1.0"
    # Idle keep-alive connections close instead of pinning a thread forever.
    timeout = 30.0

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != CHAT_COMPLETIONS_PATH:
            self._send_json(404, {"error": {"code": "not_found", "message": f"unknown path {self.path}"}})
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        raw_messages = payload.get("messages")
        messages = raw_messages if isinstance(raw_messages, list) else []
        model = payload.get("model")
        completion = decide_completion(messages, model if isinstance(model, str) else None)
        self._send_json(200, completion)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._send_json(200, {"status": "ok", "stack": "mock-llm"})
        else:
            self._send_json(404, {"error": {"code": "not_found", "message": f"unknown path {self.path}"}})

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Keep benchmark output clean; the runner reports its own metrics.
        return


class _MockThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Fan-out probes open many simultaneous keep-alive connections.
    request_queue_size = 128


class MockLlmServer:
    """Threaded mock LLM HTTP server, usable as a context manager.

    ``port=0`` binds an ephemeral port; read the actual value back from
    :attr:`port`. :attr:`model_base_url` is ready to be handed to a gateway's
    ``QUARKKEEP_MODEL_BASE_URL``.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 18080) -> None:
        self._server = _MockThreadingHTTPServer((host, port), _MockHandler)
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        return str(self._server.server_address[0])

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def model_base_url(self) -> str:
        """OpenAI-compatible base URL (gateway appends ``/chat/completions``)."""
        return f"{self.base_url}/v1"

    def start(self) -> MockLlmServer:
        self._thread = threading.Thread(target=self._server.serve_forever, name="mock-llm", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> MockLlmServer:
        return self.start()

    def __exit__(self, *exc_info: object) -> bool:
        self.stop()
        return False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Deterministic OpenAI-compatible mock LLM for QuarkKeep benchmarks.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    args = parser.parse_args(argv)

    with MockLlmServer(args.host, args.port) as server:
        print(f"Mock LLM listening on {server.base_url} (POST {CHAT_COMPLETIONS_PATH})", flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
