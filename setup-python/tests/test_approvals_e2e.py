"""End-to-end HTTP tests for the Milestone 3 human-in-the-loop approval flow.

These tests drive the real FastAPI app over the ASGI HTTP surface and verify the
contract in ``contracts/approvals.schema.yaml`` from the operator's side:

* a ``require_approval`` policy outcome raises a durable ``tool_approvals`` ticket
  instead of executing the tool, on both ``POST /v1/tool-calls`` and the guarded
  ``POST /v1/chat/completions`` loop,
* the ticket id is handed back to the model and to the REST caller,
* an operator decision transitions ``pending -> approved`` / ``pending -> rejected``
  exactly once, persists the reviewer, and appends an ``tool_audit_log`` row,
* a second decision on the same ticket is a 409, and an unknown ticket is a 404.

Persistence is asserted by reading the SQLite file directly, so a test can never
pass on the strength of an in-process cache alone.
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

from quarkkeep_py.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = REPO_ROOT / "contracts" / "default-policy.yaml"
DEFAULT_GUARDRAILS_PATH = REPO_ROOT / "contracts" / "guardrails.yaml"

MOCK_MODEL = "local-default"
TOOL_CALLS_ENDPOINT = "/v1/tool-calls"
CHAT_ENDPOINT = "/v1/chat/completions"
APPROVALS_ENDPOINT = "/v1/approvals"

# The default policy allows reads inside /workspace, requires approval for writes
# inside /workspace, and denies everything else.
WRITE_TOOL = "fs.write_file"
WRITE_PATH = "/workspace/out.txt"
WRITE_RULE_ID = "approve-workspace-write"
WRITE_REASON = "File mutations require operator approval."

READ_TOOL = "fs.read_file"
READ_PATH = "/workspace/README.md"

UNKNOWN_APPROVAL_ID = str(uuid.uuid4())

# Sentinel columns the decision audit row records because tool_approvals does not
# persist a model id or a turn index (see contracts/approvals.schema.yaml).
DECISION_AUDIT_MODEL_ID = "unknown"
DECISION_AUDIT_TURN_INDEX = 0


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
    """A real local HTTP server replaying a scripted list of chat completions.

    Beyond serving the guarded chat loop it doubles as a spy: ``call_count`` proves
    a ``require_approval`` tool call was never forwarded upstream.
    """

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
# Fixtures and direct SQLite readers
# --------------------------------------------------------------------------- #


@contextmanager
def _gateway(
    tmp_path: Path,
    mock: _MockLlm,
    *,
    name: str,
) -> Iterator[tuple[TestClient, FastAPI, Path]]:
    """Boot the real app against the mock LLM and yield an HTTP client."""
    db_path = tmp_path / f"{name}-gateway.db"
    app = create_app(
        policy_path=DEFAULT_POLICY_PATH,
        guardrails_path=DEFAULT_GUARDRAILS_PATH,
        audit_db_path=db_path,
        model_base_url=f"http://127.0.0.1:{mock.port}/v1",
    )
    with TestClient(app) as client:
        yield client, app, db_path


def _tool_call_request(call_id: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """A well-formed ``POST /v1/tool-calls`` body."""
    return {
        "call_id": call_id,
        "trace_id": uuid.uuid4().hex,
        "session_id": "approvals-e2e",
        "turn_index": 0,
        "model_id": MOCK_MODEL,
        "tool_name": tool_name,
        "arguments": arguments,
        "requested_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _approval_rows(db_path: Path) -> list[dict[str, Any]]:
    """Read every ticket straight from SQLite, independent of the app's handles."""
    with _connect(db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM tool_approvals ORDER BY rowid")]


def _audit_rows(db_path: Path) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM tool_audit_log ORDER BY rowid")]


def _audit_row_for(db_path: Path, call_id: str) -> dict[str, Any] | None:
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM tool_audit_log WHERE call_id = ?",
            (call_id,),
        ).fetchone()
    return None if row is None else dict(row)


def _assert_not_found(body: dict[str, Any]) -> None:
    error = body["error"]
    assert error["code"] == "approval_not_found"
    assert error["message"]


def _assert_pending_ticket(ticket: dict[str, Any], *, call_id: str) -> None:
    """Shape assertions shared by every pending ticket in this suite."""
    uuid.UUID(ticket["approval_id"])  # raises unless the id is a UUID
    assert ticket["call_id"] == call_id
    assert ticket["tool_name"] == WRITE_TOOL
    assert ticket["arguments"] == {"path": WRITE_PATH}
    assert ticket["matched_rule_id"] == WRITE_RULE_ID
    assert ticket["reason"] == WRITE_REASON
    assert ticket["status"] == "pending"
    assert ticket["reviewer"] is None
    assert ticket["review_reason"] is None
    assert ticket["reviewed_at_utc"] is None
    assert ticket["created_at_utc"].endswith("Z")


# --------------------------------------------------------------------------- #
# 1. POST /v1/tool-calls raises a ticket
# --------------------------------------------------------------------------- #


def test_workspace_write_creates_a_pending_approval_ticket(tmp_path: Path) -> None:
    mock = _MockLlm([_assistant_completion("unused")])
    mock.start()
    try:
        with _gateway(tmp_path, mock, name="ticket") as (client, _app, db_path):
            call_id = str(uuid.uuid4())
            request_body = _tool_call_request(call_id, WRITE_TOOL, {"path": WRITE_PATH})
            resp = client.post(TOOL_CALLS_ENDPOINT, json=request_body)

            listed = client.get(APPROVALS_ENDPOINT, params={"status": "pending"})
    finally:
        mock.stop()

    # The response stays backwards-compatible: same envelope, one new optional field.
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["decision"]["action"] == "require_approval"
    assert body["decision"]["matched_rule_id"] == WRITE_RULE_ID
    assert body["result"]["status"] == "pending_approval"
    assert body["result"]["error_code"] == "approval_required"
    assert body["result"]["content"][0]["text"] == WRITE_REASON

    approval_id = body["result"]["approval_id"]
    assert approval_id
    uuid.UUID(approval_id)

    assert listed.status_code == 200, listed.text
    listing = listed.json()
    assert listing["object"] == "list"
    assert [ticket["approval_id"] for ticket in listing["data"]] == [approval_id]
    _assert_pending_ticket(listing["data"][0], call_id=call_id)

    # The tool itself was never executed or forwarded upstream.
    assert mock.call_count == 0

    # Both tables live in the one WAL-mode database file.
    with _connect(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert {"tool_audit_log", "tool_approvals"} <= tables

    stored = _approval_rows(db_path)
    assert len(stored) == 1
    assert stored[0]["approval_id"] == approval_id
    assert stored[0]["call_id"] == call_id
    assert stored[0]["trace_id"] == request_body["trace_id"]
    assert stored[0]["session_id"] == request_body["session_id"]
    assert json.loads(stored[0]["arguments_json"]) == {"path": WRITE_PATH}
    assert stored[0]["status"] == "pending"
    assert stored[0]["reviewer"] is None
    assert stored[0]["reviewed_at_utc"] is None

    # The interception audit row is unchanged by the ticket.
    audited = _audit_row_for(db_path, call_id)
    assert audited is not None
    assert audited["decision_action"] == "require_approval"
    assert audited["matched_rule_id"] == WRITE_RULE_ID
    assert audited["execution_status"] == "pending_approval"


def test_allow_and_deny_outcomes_carry_no_approval_id(tmp_path: Path) -> None:
    """``approval_id`` defaults to null, so pre-Milestone-3 clients keep working."""
    mock = _MockLlm([_assistant_completion("forwarded-ok")])
    mock.start()
    try:
        with _gateway(tmp_path, mock, name="no-ticket") as (client, _app, db_path):
            allowed = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(str(uuid.uuid4()), READ_TOOL, {"path": READ_PATH}),
            )
            denied = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(str(uuid.uuid4()), "shell.exec", {"command": "id"}),
            )
            listed = client.get(APPROVALS_ENDPOINT)
    finally:
        mock.stop()

    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["decision"]["action"] == "allow"
    assert allowed.json()["result"]["status"] == "ok"
    assert allowed.json()["result"]["approval_id"] is None

    assert denied.status_code == 200, denied.text
    assert denied.json()["decision"]["action"] == "deny"
    assert denied.json()["result"]["status"] == "denied"
    assert denied.json()["result"]["approval_id"] is None

    assert listed.status_code == 200, listed.text
    assert listed.json() == {"object": "list", "data": []}
    assert _approval_rows(db_path) == []


# --------------------------------------------------------------------------- #
# 2. Approving a ticket
# --------------------------------------------------------------------------- #


def test_approve_persists_reviewer_and_writes_an_audit_row(tmp_path: Path) -> None:
    mock = _MockLlm([_assistant_completion("unused")])
    mock.start()
    try:
        with _gateway(tmp_path, mock, name="approve") as (client, _app, db_path):
            call_id = str(uuid.uuid4())
            created = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(call_id, WRITE_TOOL, {"path": WRITE_PATH}),
            )
            approval_id = created.json()["result"]["approval_id"]

            approved = client.post(
                f"{APPROVALS_ENDPOINT}/{approval_id}/approve",
                json={"reviewer": "operator", "reason": "Reviewed the diff by hand."},
            )

            # A second decision on a decided ticket is a conflict, never a rewrite.
            conflicting = client.post(
                f"{APPROVALS_ENDPOINT}/{approval_id}/approve",
                json={"reviewer": "someone-else"},
            )
            fetched = client.get(f"{APPROVALS_ENDPOINT}/{approval_id}")
    finally:
        mock.stop()

    assert approved.status_code == 200, approved.text
    record = approved.json()
    assert record["approval_id"] == approval_id
    assert record["status"] == "approved"
    assert record["reviewer"] == "operator"
    assert record["review_reason"] == "Reviewed the diff by hand."
    assert record["reviewed_at_utc"].endswith("Z")
    assert record["created_at_utc"] <= record["reviewed_at_utc"]

    assert conflicting.status_code == 409, conflicting.text
    conflict = conflicting.json()["error"]
    assert conflict["code"] == "approval_already_decided"
    assert conflict["current_status"] == "approved"

    assert fetched.status_code == 200, fetched.text
    assert fetched.json() == record

    # The reviewer survived the round trip into SQLite.
    stored = _approval_rows(db_path)
    assert len(stored) == 1
    assert stored[0]["status"] == "approved"
    assert stored[0]["reviewer"] == "operator"
    assert stored[0]["review_reason"] == "Reviewed the diff by hand."
    assert stored[0]["reviewed_at_utc"] is not None

    # One decision audit row, keyed distinctly so the interception row survives.
    decision_row = _audit_row_for(db_path, f"approval-{approval_id}")
    assert decision_row is not None
    assert decision_row["decision_action"] == "approved_by_operator"
    assert decision_row["execution_status"] == "approved"
    assert decision_row["tool_name"] == WRITE_TOOL
    assert json.loads(decision_row["arguments_json"]) == {"path": WRITE_PATH}
    assert decision_row["matched_rule_id"] == WRITE_RULE_ID
    assert decision_row["decision_reason"] == "Reviewed the diff by hand."
    assert decision_row["model_id"] == DECISION_AUDIT_MODEL_ID
    assert decision_row["turn_index"] == DECISION_AUDIT_TURN_INDEX
    assert decision_row["created_at_utc"].endswith("Z")

    original = _audit_row_for(db_path, call_id)
    assert original is not None
    assert original["decision_action"] == "require_approval"
    assert original["execution_status"] == "pending_approval"


def test_approve_without_a_reviewer_is_rejected(tmp_path: Path) -> None:
    mock = _MockLlm([_assistant_completion("unused")])
    mock.start()
    try:
        with _gateway(tmp_path, mock, name="no-reviewer") as (client, _app, db_path):
            created = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(str(uuid.uuid4()), WRITE_TOOL, {"path": WRITE_PATH}),
            )
            approval_id = created.json()["result"]["approval_id"]

            missing = client.post(f"{APPROVALS_ENDPOINT}/{approval_id}/approve", json={})
            blank = client.post(
                f"{APPROVALS_ENDPOINT}/{approval_id}/approve",
                json={"reviewer": "   "},
            )
            still_pending = client.get(f"{APPROVALS_ENDPOINT}/{approval_id}")
    finally:
        mock.stop()

    assert missing.status_code == 422, missing.text
    assert blank.status_code == 422, blank.text

    # Neither malformed request touched the ticket.
    assert still_pending.status_code == 200, still_pending.text
    assert still_pending.json()["status"] == "pending"
    assert _audit_row_for(db_path, f"approval-{approval_id}") is None


# --------------------------------------------------------------------------- #
# 3. The guarded chat loop raises a ticket an operator can reject
# --------------------------------------------------------------------------- #


def test_chat_completion_write_is_rejected_by_the_operator(tmp_path: Path) -> None:
    write_call = _tool_call("call_write", WRITE_TOOL, {"path": WRITE_PATH})
    mock = _MockLlm(
        [
            _assistant_completion(None, tool_calls=[write_call]),
            _assistant_completion("I cannot write that file without approval."),
        ]
    )
    mock.start()
    try:
        with _gateway(tmp_path, mock, name="chat-reject") as (client, _app, db_path):
            resp = client.post(
                CHAT_ENDPOINT,
                json={
                    "model": MOCK_MODEL,
                    "messages": [{"role": "user", "content": f"Write the report to {WRITE_PATH}."}],
                },
            )
            listed = client.get(APPROVALS_ENDPOINT, params={"status": "pending"})
            approval_id = listed.json()["data"][0]["approval_id"]

            rejected = client.post(
                f"{APPROVALS_ENDPOINT}/{approval_id}/reject",
                json={"reviewer": "operator", "reason": "Not in this session."},
            )
            fetched = client.get(f"{APPROVALS_ENDPOINT}/{approval_id}")
            pending_after = client.get(APPROVALS_ENDPOINT, params={"status": "pending"})
    finally:
        mock.stop()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    trace_id = body["quarkkeep_audit"]["trace_id"]
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["quarkkeep_audit"]["tool_calls_evaluated"] == 1
    assert body["quarkkeep_audit"]["tool_calls_denied"] == 1

    # The model was told about a hold, and handed the ticket id to quote back.
    tool_message = json.loads(mock.requests[1]["messages"][-1]["content"])
    assert tool_message["status"] == "pending_approval"
    assert tool_message["error_code"] == "approval_required"
    assert tool_message["reason"] == WRITE_REASON
    assert mock.requests[1]["messages"][-1]["tool_call_id"] == "call_write"

    # That id is the durable ticket, linked to this request's trace.
    assert listed.status_code == 200, listed.text
    ticket = listed.json()["data"][0]
    assert tool_message["approval_id"] == ticket["approval_id"]
    assert ticket["trace_id"] == trace_id
    assert ticket["session_id"]
    assert ticket["call_id"] == "call_write"
    assert ticket["arguments"] == {"path": WRITE_PATH}

    assert rejected.status_code == 200, rejected.text
    record = rejected.json()
    assert record["status"] == "rejected"
    assert record["reviewer"] == "operator"
    assert record["review_reason"] == "Not in this session."
    assert record["reviewed_at_utc"].endswith("Z")

    assert fetched.json() == record
    assert pending_after.json()["data"] == []

    stored = _approval_rows(db_path)
    assert len(stored) == 1
    assert stored[0]["status"] == "rejected"
    assert stored[0]["reviewer"] == "operator"

    decision_row = _audit_row_for(db_path, f"approval-{approval_id}")
    assert decision_row is not None
    assert decision_row["decision_action"] == "rejected_by_operator"
    assert decision_row["execution_status"] == "rejected"
    assert decision_row["matched_rule_id"] == WRITE_RULE_ID
    assert decision_row["trace_id"] == trace_id
    assert decision_row["decision_reason"] == "Not in this session."

    # The interception row still records the original require_approval outcome.
    interception = _audit_row_for(db_path, "call_write")
    assert interception is not None
    assert interception["decision_action"] == "require_approval"
    assert interception["execution_status"] == "pending_approval"


def test_rejected_ticket_cannot_be_approved_afterwards(tmp_path: Path) -> None:
    mock = _MockLlm([_assistant_completion("unused")])
    mock.start()
    try:
        with _gateway(tmp_path, mock, name="reject-then-approve") as (client, _app, db_path):
            created = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(str(uuid.uuid4()), WRITE_TOOL, {"path": WRITE_PATH}),
            )
            approval_id = created.json()["result"]["approval_id"]
            client.post(f"{APPROVALS_ENDPOINT}/{approval_id}/reject", json={"reviewer": "operator"})

            late_approval = client.post(
                f"{APPROVALS_ENDPOINT}/{approval_id}/approve",
                json={"reviewer": "operator"},
            )
            fetched = client.get(f"{APPROVALS_ENDPOINT}/{approval_id}")
    finally:
        mock.stop()

    assert late_approval.status_code == 409, late_approval.text
    assert late_approval.json()["error"]["current_status"] == "rejected"

    # The first decision stands: reviewer and status are untouched.
    assert fetched.json()["status"] == "rejected"
    assert fetched.json()["reviewer"] == "operator"
    assert fetched.json()["review_reason"] is None


# --------------------------------------------------------------------------- #
# 4. Unknown tickets and listing semantics
# --------------------------------------------------------------------------- #


def test_unknown_approval_id_returns_404_on_every_path(tmp_path: Path) -> None:
    mock = _MockLlm([_assistant_completion("unused")])
    mock.start()
    try:
        with _gateway(tmp_path, mock, name="unknown") as (client, _app, db_path):
            fetched = client.get(f"{APPROVALS_ENDPOINT}/{UNKNOWN_APPROVAL_ID}")
            approved = client.post(
                f"{APPROVALS_ENDPOINT}/{UNKNOWN_APPROVAL_ID}/approve",
                json={"reviewer": "operator"},
            )
            rejected = client.post(
                f"{APPROVALS_ENDPOINT}/{UNKNOWN_APPROVAL_ID}/reject",
                json={"reviewer": "operator"},
            )
    finally:
        mock.stop()

    assert fetched.status_code == 404, fetched.text
    _assert_not_found(fetched.json())

    assert approved.status_code == 404, approved.text
    _assert_not_found(approved.json())

    assert rejected.status_code == 404, rejected.text
    _assert_not_found(rejected.json())

    # A 404 never leaves a stray decision audit row behind.
    assert _audit_rows(db_path) == []


def test_listing_filters_by_status_and_rejects_unknown_statuses(tmp_path: Path) -> None:
    mock = _MockLlm([_assistant_completion("unused")])
    mock.start()
    try:
        with _gateway(tmp_path, mock, name="listing") as (client, _app, db_path):
            first = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(str(uuid.uuid4()), WRITE_TOOL, {"path": "/workspace/a.txt"}),
            ).json()["result"]["approval_id"]
            second = client.post(
                TOOL_CALLS_ENDPOINT,
                json=_tool_call_request(str(uuid.uuid4()), WRITE_TOOL, {"path": "/workspace/b.txt"}),
            ).json()["result"]["approval_id"]
            approved_response = client.post(
                f"{APPROVALS_ENDPOINT}/{first}/approve",
                json={"reviewer": "operator"},
            )
            assert approved_response.status_code == 200, approved_response.text

            everything = client.get(APPROVALS_ENDPOINT)
            pending = client.get(APPROVALS_ENDPOINT, params={"status": "pending"})
            approved = client.get(APPROVALS_ENDPOINT, params={"status": "approved"})
            rejected = client.get(APPROVALS_ENDPOINT, params={"status": "rejected"})
            bogus = client.get(APPROVALS_ENDPOINT, params={"status": "maybe"})
    finally:
        mock.stop()

    assert everything.status_code == 200, everything.text
    assert {ticket["approval_id"] for ticket in everything.json()["data"]} == {first, second}

    assert [ticket["approval_id"] for ticket in pending.json()["data"]] == [second]
    assert [ticket["approval_id"] for ticket in approved.json()["data"]] == [first]
    assert rejected.json()["data"] == []

    assert bogus.status_code == 422, bogus.text

    # A rejected filter is a validation error, so no ticket changed state.
    assert [row["status"] for row in _approval_rows(db_path)] == ["approved", "pending"]
