"""End-to-end tests for GET /v1/models and the pooled upstream HTTP client."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import uuid

from fastapi.testclient import TestClient

from quarkkeep_py.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = REPO_ROOT / "contracts" / "default-policy.yaml"
DEFAULT_MODEL_NAME = "local-default"


def _expected_default_hash() -> str:
    return hashlib.sha256(DEFAULT_POLICY_PATH.read_bytes()).hexdigest()


def _allow_payload(turn_index: int) -> dict:
    """A tool call the default policy allows, so the gateway forwards upstream."""
    return {
        "call_id": str(uuid.uuid4()),
        "trace_id": uuid.uuid4().hex,
        "session_id": "pool-test",
        "turn_index": turn_index,
        "tool_name": "fs.read_file",
        "arguments": {"path": "/workspace/README.md"},
        "requested_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


class _UpstreamProbe:
    """A real local HTTP/1.1 server counting requests and distinct TCP connections."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests = 0
        self._peer_ports: set[int] = set()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._build_handler())
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        probe = self

        class KeepAliveHandler(BaseHTTPRequestHandler):
            # HTTP/1.1 keep-alive is what makes connection reuse observable.
            protocol_version = "HTTP/1.1"
            timeout = 30.0

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                probe.record(self.connection.getpeername()[1])
                body = json.dumps(
                    {
                        "id": "chatcmpl-mock-1",
                        "object": "chat.completion",
                        "created": 1733700000,
                        "model": DEFAULT_MODEL_NAME,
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

        return KeepAliveHandler

    def record(self, peer_port: int) -> None:
        with self._lock:
            self._requests += 1
            self._peer_ports.add(peer_port)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def request_count(self) -> int:
        with self._lock:
            return self._requests

    @property
    def connection_count(self) -> int:
        with self._lock:
            return len(self._peer_ports)


def test_v1_models_matches_openapi_contract(tmp_path: Path) -> None:
    app = create_app(
        policy_path=DEFAULT_POLICY_PATH,
        audit_db_path=tmp_path / "models-audit.db",
        model_base_url="http://127.0.0.1:1/v1",
    )

    with TestClient(app) as client:
        resp = client.get("/v1/models")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/json")

        body = resp.json()
        assert set(body) == {"object", "data"}
        assert body["object"] == "list"
        assert isinstance(body["data"], list)
        assert len(body["data"]) == 1

        entry = body["data"][0]
        assert set(entry) == {"id", "object"}
        assert entry["id"] == DEFAULT_MODEL_NAME
        assert entry["object"] == "model"

        # /health still satisfies the shared contract alongside the new route.
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["policy_sha256"] == _expected_default_hash()

        # Listing models never touches upstream, so no pooled client is opened.
        assert app.state.model_client.pooled_client is None


def test_v1_models_advertises_configured_default_model(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("QUARKKEEP_MODEL_NAME", "qwen3-4b-q4_k_m")
    app = create_app(
        policy_path=DEFAULT_POLICY_PATH,
        audit_db_path=tmp_path / "models-named-audit.db",
        model_base_url="http://127.0.0.1:1/v1",
    )

    with TestClient(app) as client:
        body = client.get("/v1/models").json()

    assert body["object"] == "list"
    assert body["data"] == [{"id": "qwen3-4b-q4_k_m", "object": "model"}]


def test_pooled_upstream_client_reuses_one_connection(tmp_path: Path) -> None:
    probe = _UpstreamProbe()
    probe.start()
    try:
        app = create_app(
            policy_path=DEFAULT_POLICY_PATH,
            audit_db_path=tmp_path / "pool-audit.db",
            model_base_url=f"http://127.0.0.1:{probe.port}/v1",
        )

        with TestClient(app) as client:
            for turn in range(6):
                resp = client.post("/v1/tool-calls", json=_allow_payload(turn))
                assert resp.status_code == 200, resp.text
                payload = resp.json()
                assert payload["decision"]["action"] == "allow"
                assert payload["result"]["status"] == "ok"
                assert payload["result"]["content"][0]["text"] == "forwarded-ok"

            pooled = app.state.model_client.pooled_client
            assert pooled is not None
            assert not pooled.is_closed

        assert probe.request_count == 6
        # Six sequential upstream calls all travelled over a single pooled TCP
        # connection, matching the singleton HttpClient reuse in setup-quarkus.
        assert probe.connection_count == 1

        # FastAPI lifespan shutdown closed the shared client.
        assert pooled.is_closed
    finally:
        probe.stop()


def test_concurrent_fanout_stays_within_the_shared_pool(tmp_path: Path) -> None:
    concurrency = 8
    probe = _UpstreamProbe()
    probe.start()
    try:
        app = create_app(
            policy_path=DEFAULT_POLICY_PATH,
            audit_db_path=tmp_path / "fanout-audit.db",
            model_base_url=f"http://127.0.0.1:{probe.port}/v1",
        )

        with TestClient(app) as client:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [
                    pool.submit(client.post, "/v1/tool-calls", json=_allow_payload(turn))
                    for turn in range(concurrency)
                ]
                responses = [future.result(timeout=30) for future in futures]

        assert probe.request_count == concurrency
        assert all(resp.status_code == 200 for resp in responses)
        assert all(resp.json()["result"]["status"] == "ok" for resp in responses)
        # Fan-out never opens more upstream connections than there are in-flight calls.
        assert probe.connection_count <= concurrency
    finally:
        probe.stop()
