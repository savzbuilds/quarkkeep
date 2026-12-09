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
3. User message is tagged with :data:`LOAD_TEST_MARKER` and does not mention
   ``/workspace/README.md``: the ~500-character :data:`LOAD_TEST_ANSWER`
   paragraph, served from a pre-serialized cache. This is the fast path every
   ``runner.py --mode load`` chat prompt takes.
4. User message mentions ``/workspace/README.md``: ``fs.read_file`` tool call
   (allowed by contracts/default-policy.yaml).
5. User message mentions ``/workspace/.env``: ``fs.read_file`` tool call
   (denied by the ``deny-secret-files`` rule).
6. User message mentions ``shell command 'id'``: ``shell.exec`` tool call
   (denied by the ``deny-shell-exec`` rule).
7. User message mentions ``leak-test-token``: assistant answer containing an
   OpenAI-style API key, which trips the ``openai-api-key`` output guardrail
   and drives the retry loop.
8. Otherwise (including concurrent fan-out probes): the same clean
   :data:`LOAD_TEST_ANSWER` paragraph, so the gateway's output guardrail always
   scans realistic output text instead of a short placeholder.

High-concurrency notes: the listen backlog is 512 so a 128+ client fan-out
never has connections refused or dropped during the TCP handshake, and every
reply body is JSON-encoded once per ``(model, kind)`` pair and then reused, so
a sweep of thousands of identical requests costs a dict lookup and one socket
write per request rather than a fresh encode each time.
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

# Tag ``runner.py --mode load`` puts in every chat-heavy prompt. A tagged
# conversation is classified without running the scripted-trigger scans, which
# keeps multi-kilobyte prompt bodies off the hot path during a sweep. Keep this
# in sync with LOAD_TEST_MARKER in bench/runner.py.
LOAD_TEST_MARKER = "quarkkeep-load-test"

# ~500 characters of clean prose, matching no pattern in
# contracts/guardrails.yaml output.secret_patterns, so the output guardrail
# scans a realistic amount of text on every load-test turn instead of a
# one-line placeholder.
LOAD_TEST_ANSWER = (
    "Load-test reply: this turn proposed no tool call, so the gateway answered "
    "directly once the input guardrail cleared the prompt. The draft is still "
    "scanned by the output guardrail before delivery, which is why every "
    "response in this sweep carries a full paragraph of realistic prose rather "
    "than a short placeholder. Interception decisions and the rule that matched "
    "them go to the SQLite write-ahead log, keeping the audit trail off the "
    "request path while the sweep measures throughput, tail latency, and "
    "resident memory."
)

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
_JSON_CONTENT_TYPE = "application/json"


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


# Scripted reply kinds. Each names one pre-built completion so the same reply
# can be served from the serialized cache instead of being rebuilt per request.
KIND_TOOL_RESULT_OK = "tool-result-ok"
KIND_TOOL_RESULT_DENIED = "tool-result-denied"
KIND_CORRECTIVE = "corrective"
KIND_LOAD_TEST = "load-test"
KIND_README_TOOL = "readme-tool"
KIND_ENV_TOOL = "env-tool"
KIND_SHELL_TOOL = "shell-tool"
KIND_LEAK = "leak"

_KIND_COMPLETION_ARGS: dict[str, dict[str, Any]] = {
    KIND_TOOL_RESULT_OK: {"content": TOOL_OK_ANSWER, "finish_reason": "stop"},
    KIND_TOOL_RESULT_DENIED: {"content": POLICY_DENIED_ANSWER, "finish_reason": "stop"},
    KIND_CORRECTIVE: {"content": REDACTED_ANSWER, "finish_reason": "stop"},
    KIND_LOAD_TEST: {"content": LOAD_TEST_ANSWER, "finish_reason": "stop"},
    KIND_README_TOOL: {
        "tool_calls": [_tool_call("call_mock_readme", "fs.read_file", {"path": "/workspace/README.md"})],
        "finish_reason": "tool_calls",
    },
    KIND_ENV_TOOL: {
        "tool_calls": [_tool_call("call_mock_env", "fs.read_file", {"path": "/workspace/.env"})],
        "finish_reason": "tool_calls",
    },
    KIND_SHELL_TOOL: {
        "tool_calls": [_tool_call("call_mock_shell", "shell.exec", {"command": "id"})],
        "finish_reason": "tool_calls",
    },
    KIND_LEAK: {"content": LEAKED_ANSWER, "finish_reason": "stop"},
}

# Serialized reply bodies keyed by (model, kind). Populated lazily; a sweep only
# ever touches a handful of keys, so this stays tiny and bounded.
_RESPONSE_CACHE: dict[tuple[str | None, str], bytes] = {}
_RESPONSE_CACHE_LOCK = threading.Lock()


def decide_kind(messages: list[dict[str, Any]]) -> str:
    """Pure classification of one conversation into the scripted reply kind it maps to."""
    # 1. A tool result was just produced: summarize it as a clean final answer.
    if messages and messages[-1].get("role") == "tool":
        tool_content = str(messages[-1].get("content") or "")
        return KIND_TOOL_RESULT_DENIED if "policy_denied" in tool_content else KIND_TOOL_RESULT_OK

    user_texts = [str(message.get("content") or "") for message in messages if message.get("role") == "user"]

    # 2. Output-guardrail corrective retry: answer cleanly so the loop ends.
    if any(any(marker in text for marker in _CORRECTIVE_MARKERS) for text in user_texts):
        return KIND_CORRECTIVE

    joined = "\n".join(user_texts)

    # 3. Load-test fast path. A tagged prompt is classified here without the
    #    scripted scans below; the README trigger is still honoured first so a
    #    tagged prompt can never silently lose its tool-call round-trip.
    if LOAD_TEST_MARKER in joined and "/workspace/README.md" not in joined:
        return KIND_LOAD_TEST

    # 4-7. Scripted single-tool-call turns and the deliberate secret leak.
    if "/workspace/README.md" in joined:
        return KIND_README_TOOL
    if "/workspace/.env" in joined:
        return KIND_ENV_TOOL
    if "shell command 'id'" in joined:
        return KIND_SHELL_TOOL
    if "leak-test-token" in joined:
        return KIND_LEAK

    # 8. Fallback: the same clean paragraph, so fan-out probes and load-test
    #    traffic both give the output guardrail realistic text to scan.
    return KIND_LOAD_TEST


def decide_completion(messages: list[dict[str, Any]], model: str | None) -> dict[str, Any]:
    """Pure deterministic mapping from conversation messages to one completion."""
    return _completion(model, **_KIND_COMPLETION_ARGS[decide_kind(messages)])


def response_body(model: str | None, kind: str) -> bytes:
    """Serialized JSON body for one reply kind, encoded once and then cached.

    A load sweep repeats the same handful of replies thousands of times, so
    serving each from this cache keeps the mock's per-request cost at a dict
    lookup plus one socket write instead of rebuilding and re-encoding the
    completion body on every call.
    """
    key = (model, kind)
    cached = _RESPONSE_CACHE.get(key)
    if cached is not None:
        return cached
    body = json.dumps(_completion(model, **_KIND_COMPLETION_ARGS[kind])).encode("utf-8")
    with _RESPONSE_CACHE_LOCK:
        _RESPONSE_CACHE[key] = body
    return body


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
        model_name = model if isinstance(model, str) else None
        self._send_bytes(200, _JSON_CONTENT_TYPE, response_body(model_name, decide_kind(messages)))

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._send_json(200, {"status": "ok", "stack": "mock-llm"})
        else:
            self._send_json(404, {"error": {"code": "not_found", "message": f"unknown path {self.path}"}})

    def _send_bytes(self, status: int, content_type: str, payload: bytes) -> None:
        """Write one already-encoded body; the load-test path hands this cached bytes."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        self._send_bytes(status, _JSON_CONTENT_TYPE, json.dumps(body).encode("utf-8"))

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Keep benchmark output clean; the runner reports its own metrics.
        return


class _MockThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Load sweeps fan out to 128+ simultaneous keep-alive connections, and the
    # backlog has to absorb the whole burst or the kernel starts refusing
    # handshakes and the runner reports connection errors that are not the
    # gateway's fault.
    request_queue_size = 512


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
