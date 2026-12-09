"""Shared test-vector, fail-closed, WAL audit, and forwarding tests for setup-python."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import uuid

from fastapi.testclient import TestClient
import yaml

from quarkkeep_py.main import create_app
from quarkkeep_py.policy.engine import PolicyEngine, UNLOADED_HASH

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = REPO_ROOT / "contracts" / "default-policy.yaml"
VECTORS_PATH = REPO_ROOT / "contracts" / "test-vectors" / "policy-cases.yaml"


def _expected_default_hash() -> str:
    return hashlib.sha256(DEFAULT_POLICY_PATH.read_bytes()).hexdigest()


def _load_vectors() -> dict:
    return yaml.safe_load(VECTORS_PATH.read_text(encoding="utf-8"))


def test_health_exposes_exact_policy_sha256(tmp_path: Path) -> None:
    app = create_app(
        policy_path=DEFAULT_POLICY_PATH,
        audit_db_path=tmp_path / "health-audit.db",
        model_base_url="http://127.0.0.1:1/v1",
    )
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["stack"] == "python-cpython"
    assert body["policy_sha256"] == _expected_default_hash()
    app.state.audit_repo.close()


def test_shared_test_vectors_and_wal_audit(tmp_path: Path) -> None:
    db_path = tmp_path / "vectors-audit.db"
    app = create_app(
        policy_path=DEFAULT_POLICY_PATH,
        audit_db_path=db_path,
        model_base_url="http://127.0.0.1:1/v1",
    )
    assert app.state.audit_repo.journal_mode.lower() == "wal"

    client = TestClient(app)
    expected_hash = _expected_default_hash()
    doc = _load_vectors()
    cases = doc["cases"]
    assert len(cases) >= 12

    default_count = 0
    inline_count = 0

    for case in cases:
        case_id = case["id"]
        policy_mode = case["policy"]

        if policy_mode == "default":
            default_count += 1
            req_spec = case["request"]
            expected = case["expected"]
            call_id = str(uuid.uuid4())
            payload = {
                "call_id": call_id,
                "trace_id": uuid.uuid4().hex,
                "session_id": "python-vector-suite",
                "turn_index": default_count - 1,
                "model_id": "local-default",
                "tool_name": req_spec["tool_name"],
                "arguments": req_spec["arguments"],
                "requested_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            resp = client.post("/v1/tool-calls", json=payload)
            assert resp.status_code == 200, f"Unexpected HTTP status in {case_id}: {resp.text}"
            body = resp.json()
            assert body["call_id"] == call_id, f"call_id mismatch in {case_id}"
            assert body["policy_sha256"] == expected_hash, f"policy hash mismatch in {case_id}"
            assert body["decision"]["action"] == expected["action"], f"action mismatch in {case_id}"
            assert (
                body["decision"]["matched_rule_id"] == expected["matched_rule_id"]
            ), f"matched_rule_id mismatch in {case_id}"

            audited = app.state.audit_repo.find_by_call_id(call_id)
            assert audited is not None, f"Missing audit row for {case_id}"
            assert audited.decision_action == expected["action"]
            assert audited.matched_rule_id == expected["matched_rule_id"]

        elif policy_mode == "inline":
            inline_count += 1
            engine = PolicyEngine.from_yaml_string(case["policy_yaml"])
            if case.get("expect_policy_error"):
                assert not engine.is_loaded, f"Expected load error in {case_id}"
                assert engine.policy_sha256 == UNLOADED_HASH
            else:
                assert engine.is_loaded, f"Expected valid policy in {case_id}: {engine.load_error}"
                assert len(engine.policy_sha256) == 64

            if "requests" in case:
                req_list = case["requests"]
                exp_list = case["expected_sequence"]
                assert len(req_list) == len(exp_list)
                for idx, (req, exp) in enumerate(zip(req_list, exp_list)):
                    decision = engine.evaluate(
                        call_id=str(uuid.uuid4()),
                        tool_name=req["tool_name"],
                        arguments=req["arguments"],
                    )
                    assert decision.action == exp["action"], f"Step {idx} action mismatch in {case_id}"
                    assert (
                        decision.matched_rule_id == exp["matched_rule_id"]
                    ), f"Step {idx} rule id mismatch in {case_id}"
            else:
                req = case["request"]
                exp = case["expected"]
                decision = engine.evaluate(
                    call_id=str(uuid.uuid4()),
                    tool_name=req["tool_name"],
                    arguments=req["arguments"],
                )
                assert decision.action == exp["action"], f"Inline action mismatch in {case_id}"
                assert (
                    decision.matched_rule_id == exp["matched_rule_id"]
                ), f"Inline rule id mismatch in {case_id}"

    assert default_count > 0
    assert inline_count > 0
    app.state.audit_repo.close()


def test_fail_closed_on_malformed_policy_over_http(tmp_path: Path) -> None:
    bad_policy = tmp_path / "malformed-policy.yaml"
    bad_policy.write_text('version: "1.0"\ndefault_action: allow\nrules: [\n  unclosed: bracket\n', encoding="utf-8")

    app = create_app(
        policy_path=bad_policy,
        audit_db_path=tmp_path / "failclosed-audit.db",
        model_base_url="http://127.0.0.1:1/v1",
    )
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["policy_sha256"] == UNLOADED_HASH

    call_id = str(uuid.uuid4())
    payload = {
        "call_id": call_id,
        "trace_id": uuid.uuid4().hex,
        "session_id": "fail-closed-session",
        "turn_index": 0,
        "tool_name": "fs.read_file",
        "arguments": {"path": "/workspace/README.md"},
        "requested_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    resp = client.post("/v1/tool-calls", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["call_id"] == call_id
    assert body["policy_sha256"] == UNLOADED_HASH
    assert body["decision"]["action"] == "deny"
    assert body["decision"]["matched_rule_id"] == "policy_load_error"
    assert body["result"]["status"] == "denied"

    audited = app.state.audit_repo.find_by_call_id(call_id)
    assert audited is not None
    assert audited.decision_action == "deny"
    assert audited.matched_rule_id == "policy_load_error"
    app.state.audit_repo.close()


def test_allow_forwards_to_openai_endpoint_and_deny_does_not(tmp_path: Path) -> None:
    hits = {"count": 0}

    class MockOpenAiHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            hits["count"] += 1
            body = json.dumps(
                {
                    "id": "chatcmpl-mock-1",
                    "object": "chat.completion",
                    "created": 1733700000,
                    "model": "local-default",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "forwarded-ok"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAiHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        app = create_app(
            policy_path=DEFAULT_POLICY_PATH,
            audit_db_path=tmp_path / "forward-audit.db",
            model_base_url=f"http://127.0.0.1:{port}/v1",
        )
        client = TestClient(app)

        allow_call_id = str(uuid.uuid4())
        allow_resp = client.post(
            "/v1/tool-calls",
            json={
                "call_id": allow_call_id,
                "trace_id": uuid.uuid4().hex,
                "session_id": "forward-test",
                "turn_index": 0,
                "tool_name": "fs.read_file",
                "arguments": {"path": "/workspace/README.md"},
                "requested_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            },
        )
        assert allow_resp.status_code == 200
        allow_body = allow_resp.json()
        assert allow_body["decision"]["action"] == "allow"
        assert allow_body["result"]["status"] == "ok"
        assert allow_body["result"]["content"][0]["text"] == "forwarded-ok"
        assert hits["count"] == 1

        deny_call_id = str(uuid.uuid4())
        deny_resp = client.post(
            "/v1/tool-calls",
            json={
                "call_id": deny_call_id,
                "trace_id": uuid.uuid4().hex,
                "session_id": "forward-test",
                "turn_index": 1,
                "tool_name": "shell.exec",
                "arguments": {"command": "id"},
                "requested_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            },
        )
        assert deny_resp.status_code == 200
        deny_body = deny_resp.json()
        assert deny_body["decision"]["action"] == "deny"
        assert deny_body["result"]["status"] == "denied"
        assert hits["count"] == 1
        app.state.audit_repo.close()
    finally:
        server.shutdown()
        server.server_close()


def test_invalid_payload_returns_422(tmp_path: Path) -> None:
    app = create_app(
        policy_path=DEFAULT_POLICY_PATH,
        audit_db_path=tmp_path / "invalid-audit.db",
        model_base_url="http://127.0.0.1:1/v1",
    )
    client = TestClient(app)
    resp = client.post("/v1/tool-calls", json={"tool_name": "fs.read_file"})
    assert resp.status_code == 422
    app.state.audit_repo.close()
