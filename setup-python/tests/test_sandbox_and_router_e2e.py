"""End-to-end tests for Milestone 3c: the alias router and the workspace sandbox.

Two surfaces are covered against the real FastAPI app over the ASGI HTTP
surface, with a real local :class:`~http.server.ThreadingHTTPServer` playing
the OpenAI-compatible backend:

* **Multi-model alias router.** ``QUARKKEEP_MODEL_ALIASES`` advertises route
  aliases on ``GET /v1/models`` and rewrites ``model`` ids onto their upstream
  target before the request leaves the gateway.
* **Sandboxed workspace tools.** With ``QUARKKEEP_WORKSPACE_DIR`` set, an
  allowed ``fs.read_file`` reads the *real* file and feeds its content back to
  the model, ``..`` traversal and symlink escapes are refused with
  ``path_traversal_denied``, and an operator-approved ``fs.write_file``
  genuinely lands on disk — while an unconfigured workspace keeps the exact
  deterministic stub every earlier test and benchmark asserts on.

Filesystem effects are asserted by reading ``tmp_path`` directly, so a test can
never pass on the strength of an in-process cache alone.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
import uuid
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from quarkkeep_py.api.router_client import parse_model_aliases
from quarkkeep_py.main import create_app
from quarkkeep_py.mcp_server import MAX_READ_BYTES, SandboxToolExecutor

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = REPO_ROOT / "contracts" / "default-policy.yaml"
DEFAULT_GUARDRAILS_PATH = REPO_ROOT / "contracts" / "guardrails.yaml"

MOCK_MODEL = "local-default"
CHAT_ENDPOINT = "/v1/chat/completions"
TOOL_CALLS_ENDPOINT = "/v1/tool-calls"
APPROVALS_ENDPOINT = "/v1/approvals"

ALIASES_ENV = "fast=LFM3-1.7B,reasoning=Qwen4-35B-A3B"
FAST_UPSTREAM = "LFM3-1.7B"
REASONING_UPSTREAM = "Qwen4-35B-A3B"

CLEAN_ANSWER = "The workspace file was read successfully."
TRAVERSAL_PATH = "/workspace/../etc/passwd"
TRAVERSAL_REASON = "Path escapes sandbox workspace."

# The exact key set of the ApprovalRecord REST shape (contracts/approvals.schema.yaml).
APPROVAL_RECORD_KEYS = {
    "approval_id",
    "call_id",
    "trace_id",
    "session_id",
    "tool_name",
    "arguments",
    "matched_rule_id",
    "reason",
    "status",
    "reviewer",
    "review_reason",
    "created_at_utc",
    "reviewed_at_utc",
}


# --------------------------------------------------------------------------- #
# Scripted OpenAI-compatible mock LLM
# --------------------------------------------------------------------------- #


def _assistant_completion(
    content: str | None,
    *,
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One upstream ``chat.completion`` body shaped exactly like llama.cpp's."""
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-mock-1",
        "object": "chat.completion",
        "created": 1765000000,
        "model": MOCK_MODEL,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }
        ],
    }


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """One OpenAI-style proposed tool call with JSON-encoded string arguments."""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


class _MockLlm:
    """A real local HTTP server replaying a scripted list of chat completions."""

    def __init__(self, script: list[dict[str, Any]]) -> None:
        if not script:
            raise ValueError("A mock LLM script must contain at least one completion.")
        self._script = list(script)
        self._lock = threading.Lock()
        self._call_count = 0
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._build_handler())
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        mock = self

        class ScriptedHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30.0

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    payload = {"_unparseable": raw_body.decode("utf-8", "replace")}

                completion = mock._script[min(mock._call_count, len(mock._script) - 1)]
                with mock._lock:
                    mock._call_count += 1
                    mock.requests.append(payload)

                body = json.dumps(completion).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        return ScriptedHandler

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def call_count(self) -> int:
        with self._lock:
            return self._call_count


# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #


@contextmanager
def _gateway(
    monkeypatch,
    tmp_path: Path,
    mock: _MockLlm | None,
    *,
    name: str,
    workspace_dir: Path | None = None,
    model_aliases: str | None = None,
) -> Iterator[tuple[TestClient, FastAPI, Path]]:
    """Boot the real app with the env contract wired, yielding an HTTP client.

    Both env vars are explicitly cleared when a test does not set them, so an
    ambient ``QUARKKEEP_*`` value in the shell can never leak into a test.
    """
    if model_aliases is None:
        monkeypatch.delenv("QUARKKEEP_MODEL_ALIASES", raising=False)
    else:
        monkeypatch.setenv("QUARKKEEP_MODEL_ALIASES", model_aliases)
    if workspace_dir is None:
        monkeypatch.delenv("QUARKKEEP_WORKSPACE_DIR", raising=False)
    else:
        monkeypatch.setenv("QUARKKEEP_WORKSPACE_DIR", str(workspace_dir))

    db_path = tmp_path / f"{name}-audit.db"
    app = create_app(
        policy_path=DEFAULT_POLICY_PATH,
        guardrails_path=DEFAULT_GUARDRAILS_PATH,
        audit_db_path=db_path,
        model_base_url=(
            f"http://127.0.0.1:{mock.port}/v1" if mock is not None else "http://127.0.0.1:1/v1"
        ),
    )
    with TestClient(app) as client:
        yield client, app, db_path


def _audit_rows(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM tool_audit_log ORDER BY rowid"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _tool_call_request(call_id: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """A well-formed ``POST /v1/tool-calls`` body."""
    return {
        "call_id": call_id,
        "trace_id": uuid.uuid4().hex,
        "session_id": "sandbox-router-e2e",
        "turn_index": 0,
        "model_id": MOCK_MODEL,
        "tool_name": tool_name,
        "arguments": arguments,
        "requested_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _workspace(tmp_path: Path, *, name: str = "workspace") -> Path:
    workspace = tmp_path / name
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


# --------------------------------------------------------------------------- #
# 1. QUARKKEEP_MODEL_ALIASES parsing (unit)
# --------------------------------------------------------------------------- #


def test_parse_model_aliases_trims_and_ignores_malformed_entries() -> None:
    assert parse_model_aliases(ALIASES_ENV) == {
        "fast": FAST_UPSTREAM,
        "reasoning": REASONING_UPSTREAM,
    }
    # Stray whitespace, empty entries, and pairs missing a half are all ignored.
    assert parse_model_aliases(" , fast = LFM3-1.7B ,, reasoning=Qwen4-35B-A3B ,") == {
        "fast": FAST_UPSTREAM,
        "reasoning": REASONING_UPSTREAM,
    }
    assert parse_model_aliases("novalue,=x,fast=, ,=y") == {}
    assert parse_model_aliases("") == {}
    assert parse_model_aliases(None) == {}


# --------------------------------------------------------------------------- #
# 2. Alias router over HTTP
# --------------------------------------------------------------------------- #


def test_v1_models_advertises_default_and_route_aliases(monkeypatch, tmp_path: Path) -> None:
    with _gateway(
        monkeypatch, tmp_path, None, name="models", model_aliases=ALIASES_ENV
    ) as (client, app, _db):
        resp = client.get("/v1/models")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["object"] == "list"
    assert [entry["id"] for entry in body["data"]] == ["local-default", "fast", "reasoning"]
    assert all(entry["object"] == "model" for entry in body["data"])

    # Listing models never touches upstream.
    assert app.state.model_client.pooled_client is None


def test_alias_routes_forward_resolved_model_upstream(monkeypatch, tmp_path: Path) -> None:
    mock = _MockLlm([_assistant_completion(CLEAN_ANSWER)])
    mock.start()
    try:
        with _gateway(
            monkeypatch, tmp_path, mock, name="router", model_aliases=ALIASES_ENV
        ) as (client, _app, _db):
            fast = client.post(
                CHAT_ENDPOINT,
                json={"model": "fast", "messages": [{"role": "user", "content": "Hi."}]},
            )
            reasoning = client.post(
                CHAT_ENDPOINT,
                json={"model": "reasoning", "messages": [{"role": "user", "content": "Hi."}]},
            )
            passthrough = client.post(
                CHAT_ENDPOINT,
                json={
                    "model": "qwen3-4b-q4_k_m",
                    "messages": [{"role": "user", "content": "Hi."}],
                },
            )
            tool_call = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(
                    str(uuid.uuid4()), "fs.read_file", {"path": "/workspace/README.md"}
                )
                | {"model_id": "fast"},
            )
    finally:
        mock.stop()

    assert fast.status_code == 200, fast.text
    assert fast.json()["model"] == FAST_UPSTREAM
    assert mock.requests[0]["model"] == FAST_UPSTREAM

    assert reasoning.status_code == 200, reasoning.text
    assert reasoning.json()["model"] == REASONING_UPSTREAM
    assert mock.requests[1]["model"] == REASONING_UPSTREAM

    # An un-aliased model id is forwarded verbatim.
    assert passthrough.status_code == 200, passthrough.text
    assert passthrough.json()["model"] == "qwen3-4b-q4_k_m"
    assert mock.requests[2]["model"] == "qwen3-4b-q4_k_m"

    # The /v1/tool-calls surface resolves aliases through the same router.
    assert tool_call.status_code == 200, tool_call.text
    assert tool_call.json()["result"]["status"] == "ok"
    assert mock.requests[3]["model"] == FAST_UPSTREAM


# --------------------------------------------------------------------------- #
# 3. Sandboxed workspace tools over HTTP
# --------------------------------------------------------------------------- #


def test_workspace_read_file_returns_real_content_to_next_turn(
    monkeypatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "hello.txt").write_text("Hello from the real sandbox.", encoding="utf-8")

    read_call = _tool_call("call_read", "fs.read_file", {"path": "/workspace/hello.txt"})
    mock = _MockLlm(
        [
            _assistant_completion(None, tool_calls=[read_call]),
            _assistant_completion(CLEAN_ANSWER),
        ]
    )
    mock.start()
    try:
        with _gateway(
            monkeypatch, tmp_path, mock, name="sandbox-read", workspace_dir=workspace
        ) as (client, _app, db_path):
            resp = client.post(
                CHAT_ENDPOINT,
                json={
                    "model": MOCK_MODEL,
                    "messages": [{"role": "user", "content": "Read /workspace/hello.txt."}],
                },
            )
    finally:
        mock.stop()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["choices"][0]["message"]["content"] == CLEAN_ANSWER
    assert body["quarkkeep_audit"]["tool_calls_evaluated"] == 1

    # Turn 2 received the REAL file content, not a stub echo of the arguments.
    second_turn = mock.requests[1]["messages"]
    assert [message["role"] for message in second_turn] == ["user", "assistant", "tool"]
    tool_message = json.loads(second_turn[2]["content"])
    assert tool_message == {
        "status": "ok",
        "tool": "fs.read_file",
        "path": "/workspace/hello.txt",
        "content": "Hello from the real sandbox.",
    }
    assert second_turn[2]["tool_call_id"] == "call_read"

    rows = _audit_rows(db_path)
    assert len(rows) == 1
    assert rows[0]["matched_rule_id"] == "allow-workspace-read"
    assert rows[0]["execution_status"] == "ok"


def test_path_traversal_read_is_blocked_by_the_sandbox(monkeypatch, tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    traversal_call = _tool_call("call_escape", "fs.read_file", {"path": TRAVERSAL_PATH})
    mock = _MockLlm(
        [
            _assistant_completion(None, tool_calls=[traversal_call]),
            _assistant_completion(CLEAN_ANSWER),
        ]
    )
    mock.start()
    try:
        with _gateway(
            monkeypatch, tmp_path, mock, name="sandbox-traversal", workspace_dir=workspace
        ) as (client, _app, db_path):
            resp = client.post(
                CHAT_ENDPOINT,
                json={
                    "model": MOCK_MODEL,
                    "messages": [
                        {"role": "user", "content": f"Read the file at {TRAVERSAL_PATH}."}
                    ],
                },
            )
    finally:
        mock.stop()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["choices"][0]["finish_reason"] == "stop"

    second_turn = mock.requests[1]["messages"]
    tool_message = json.loads(second_turn[2]["content"])
    assert tool_message == {
        "status": "error",
        "error_code": "path_traversal_denied",
        "reason": TRAVERSAL_REASON,
    }
    # No byte of the real /etc/passwd may reach the model or the client.
    assert "root:" not in resp.text
    assert "root:" not in json.dumps(second_turn)

    # The policy allowed the call, but the sandbox refused execution.
    rows = _audit_rows(db_path)
    assert len(rows) == 1
    assert rows[0]["decision_action"] == "allow"
    assert rows[0]["matched_rule_id"] == "allow-workspace-read"
    assert rows[0]["execution_status"] == "error"


def test_unconfigured_workspace_keeps_deterministic_stub(monkeypatch, tmp_path: Path) -> None:
    """Without QUARKKEEP_WORKSPACE_DIR the gateway behaves exactly as pre-3c."""
    read_call = _tool_call("call_stub", "fs.read_file", {"path": "/workspace/README.md"})
    mock = _MockLlm(
        [
            _assistant_completion(None, tool_calls=[read_call]),
            _assistant_completion(CLEAN_ANSWER),
        ]
    )
    mock.start()
    try:
        with _gateway(monkeypatch, tmp_path, mock, name="sandbox-stub") as (client, _app, _db):
            resp = client.post(
                CHAT_ENDPOINT,
                json={
                    "model": MOCK_MODEL,
                    "messages": [{"role": "user", "content": "Read /workspace/README.md."}],
                },
            )
    finally:
        mock.stop()

    assert resp.status_code == 200, resp.text
    second_turn = mock.requests[1]["messages"]
    tool_message = json.loads(second_turn[2]["content"])
    assert tool_message == {
        "status": "ok",
        "tool": "fs.read_file",
        "arguments": {"path": "/workspace/README.md"},
    }


def test_approved_write_file_lands_on_disk_after_operator_approval(
    monkeypatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    note_path = workspace / "note.txt"
    note_content = "Operator approved this note."

    mock = _MockLlm([_assistant_completion("unused")])
    mock.start()
    try:
        with _gateway(
            monkeypatch, tmp_path, mock, name="sandbox-approve", workspace_dir=workspace
        ) as (client, _app, db_path):
            call_id = str(uuid.uuid4())
            created = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(
                    call_id,
                    "fs.write_file",
                    {"path": "/workspace/note.txt", "content": note_content},
                ),
            )
            approval_id = created.json()["result"]["approval_id"]

            # Pending means the file must not exist yet.
            assert not note_path.exists()

            approved = client.post(
                f"{APPROVALS_ENDPOINT}/{approval_id}/approve",
                json={"reviewer": "operator", "reason": "Checked the diff."},
            )
            fetched = client.get(f"{APPROVALS_ENDPOINT}/{approval_id}")
    finally:
        mock.stop()

    assert created.status_code == 200, created.text
    assert created.json()["decision"]["action"] == "require_approval"
    assert created.json()["result"]["status"] == "pending_approval"
    uuid.UUID(approval_id)

    assert approved.status_code == 200, approved.text
    record = approved.json()
    # The ApprovalRecord schema is untouched by sandbox execution.
    assert set(record) == APPROVAL_RECORD_KEYS
    assert record["status"] == "approved"
    assert record["reviewer"] == "operator"
    assert fetched.status_code == 200, fetched.text
    assert fetched.json() == record

    # The approved write genuinely landed on disk inside the sandbox.
    assert note_path.is_file()
    assert note_path.read_text(encoding="utf-8") == note_content

    # The decision audit row still records the operator decision.
    decision_rows = [row for row in _audit_rows(db_path) if row["call_id"].startswith("approval-")]
    assert len(decision_rows) == 1
    assert decision_rows[0]["decision_action"] == "approved_by_operator"


# --------------------------------------------------------------------------- #
# 4. SandboxToolExecutor unit behaviour
# --------------------------------------------------------------------------- #


def test_sandbox_executor_returns_stub_when_unconfigured(tmp_path: Path) -> None:
    for workspace in (None, "", "   "):
        executor = SandboxToolExecutor(workspace_dir=workspace)
        assert executor.is_configured is False
        assert executor.workspace_dir is None
        assert executor.execute_tool("fs.read_file", {"path": "/workspace/x"}) == {
            "status": "ok",
            "tool": "fs.read_file",
            "arguments": {"path": "/workspace/x"},
        }


def test_sandbox_executor_read_write_roundtrip(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, name="roundtrip")
    executor = SandboxToolExecutor(workspace_dir=workspace)
    assert executor.is_configured is True

    written = executor.execute_tool(
        "fs.write_file",
        {"path": "/workspace/nested/deep/file.txt", "content": "héllo sandbox"},
    )
    assert written == {
        "status": "ok",
        "tool": "fs.write_file",
        "path": "/workspace/nested/deep/file.txt",
        "bytes_written": len("héllo sandbox".encode("utf-8")),
    }
    assert (workspace / "nested" / "deep" / "file.txt").read_text(encoding="utf-8") == (
        "héllo sandbox"
    )

    read = executor.execute_tool("fs.read_file", {"path": "/workspace/nested/deep/file.txt"})
    assert read == {
        "status": "ok",
        "tool": "fs.read_file",
        "path": "/workspace/nested/deep/file.txt",
        "content": "héllo sandbox",
    }

    missing = executor.execute_tool("fs.read_file", {"path": "/workspace/nope.txt"})
    assert missing["status"] == "error"
    assert missing["error_code"] == "file_not_found"

    no_content = executor.execute_tool("fs.write_file", {"path": "/workspace/x.txt"})
    assert no_content["status"] == "error"
    assert no_content["error_code"] == "invalid_arguments"

    no_path = executor.execute_tool("fs.read_file", {})
    assert no_path["status"] == "error"
    assert no_path["error_code"] == "invalid_arguments"


def test_sandbox_executor_caps_reads_at_64k(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, name="cap")
    (workspace / "big.txt").write_text("x" * (MAX_READ_BYTES + 4096), encoding="utf-8")
    executor = SandboxToolExecutor(workspace_dir=workspace)

    read = executor.execute_tool("fs.read_file", {"path": "/workspace/big.txt"})
    assert read["status"] == "ok"
    assert len(read["content"]) == MAX_READ_BYTES


def test_sandbox_executor_blocks_traversal_and_symlink_escape(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, name="escape")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret outside the sandbox", encoding="utf-8")
    (workspace / "link.txt").symlink_to(outside)

    executor = SandboxToolExecutor(workspace_dir=workspace)
    for virtual_path in (
        "/workspace/../outside.txt",
        "/workspace/link.txt",
        "/etc/passwd",
        "/workspacefoo/x",
        "relative/path.txt",
    ):
        denied = executor.execute_tool("fs.read_file", {"path": virtual_path})
        assert denied == {
            "status": "error",
            "error_code": "path_traversal_denied",
            "reason": TRAVERSAL_REASON,
        }, virtual_path
        # A denied write must never create anything either.
        denied_write = executor.execute_tool(
            "fs.write_file", {"path": virtual_path, "content": "nope"}
        )
        assert denied_write["error_code"] == "path_traversal_denied", virtual_path

    assert outside.read_text(encoding="utf-8") == "secret outside the sandbox"


def test_sandbox_executor_unknown_tool_falls_back_to_stub(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, name="unknown-tool")
    executor = SandboxToolExecutor(workspace_dir=workspace)
    assert executor.execute_tool("shell.exec", {"command": "id"}) == {
        "status": "ok",
        "tool": "shell.exec",
        "arguments": {"command": "id"},
    }
