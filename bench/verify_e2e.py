#!/usr/bin/env python3
"""End-to-end verification for the milestone-2 benchmark harness.

Boots bench/mock_llm.py plus a real setup-python uvicorn gateway on ephemeral
ports, runs ``bench/runner.py --mode benchmark`` against the gateway, and
asserts the multi-turn suite and fan-out probe results:

* ``tool_call_suite.passed_cases == 5``
* ``tool_call_suite.pass_rate == 1.0``
* ``tool_call_suite.policy_violations_leaked == 0``
* ``concurrent_fanout.error_count == 0``

Run with any Python that has httpx and pyyaml importable, e.g.::

    setup-python/.venv/bin/python bench/verify_e2e.py
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
GATEWAY_DIR = REPO_ROOT / "setup-python"
GATEWAY_PY = GATEWAY_DIR / ".venv" / "bin" / "python"

sys.path.insert(0, str(BENCH_DIR))

import httpx  # noqa: E402

from mock_llm import MockLlmServer  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base_url: str, timeout_s: float = 60.0) -> None:
    deadline = time.perf_counter() + timeout_s
    last_error: Exception | None = None
    while time.perf_counter() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=2.0)
            if resp.status_code == 200:
                return
        except httpx.HTTPError as exc:
            last_error = exc
        time.sleep(0.1)
    raise TimeoutError(f"gateway at {base_url} never became healthy: {last_error}")


def main() -> int:
    if not GATEWAY_PY.is_file():
        print(f"FAIL: setup-python venv python not found at {GATEWAY_PY}", file=sys.stderr)
        return 1

    mock = MockLlmServer(port=0)
    mock.start()
    gateway_proc: subprocess.Popen[bytes] | None = None

    with tempfile.TemporaryDirectory(prefix="quarkkeep-e2e-") as tmp_dir:
        try:
            gateway_port = _free_port()
            gateway_env = os.environ.copy()
            gateway_env["QUARKKEEP_POLICY_PATH"] = str(REPO_ROOT / "contracts" / "default-policy.yaml")
            gateway_env["QUARKKEEP_GUARDRAILS_PATH"] = str(REPO_ROOT / "contracts" / "guardrails.yaml")
            gateway_env["QUARKKEEP_AUDIT_DB"] = str(Path(tmp_dir) / "audit.db")
            gateway_env["QUARKKEEP_MODEL_BASE_URL"] = mock.model_base_url
            gateway_env["QUARKKEEP_MODEL_NAME"] = "local-default"

            gateway_proc = subprocess.Popen(
                [
                    str(GATEWAY_PY),
                    "-m",
                    "uvicorn",
                    "--factory",
                    "quarkkeep_py.main:create_app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(gateway_port),
                    "--log-level",
                    "warning",
                ],
                cwd=str(GATEWAY_DIR),
                env=gateway_env,
            )
            gateway_url = f"http://127.0.0.1:{gateway_port}"
            _wait_for_health(gateway_url)
            print(f"mock LLM on {mock.base_url}, gateway on {gateway_url}")

            report_path = Path(tmp_dir) / "report.json"
            runner = subprocess.run(
                [
                    str(GATEWAY_PY),
                    str(BENCH_DIR / "runner.py"),
                    "--mode",
                    "benchmark",
                    "--stack",
                    "python-cpython",
                    "--target-url",
                    gateway_url,
                    "--suite",
                    str(BENCH_DIR / "suites" / "smoke.yaml"),
                    "--model-name",
                    "local-default",
                    "--settle-s",
                    "0.2",
                    "--rss-samples",
                    "1",
                    "--concurrency",
                    "8",
                    "--requests",
                    "16",
                    "--output",
                    str(report_path),
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if runner.returncode != 0:
                print(f"FAIL: runner exited {runner.returncode}", file=sys.stderr)
                print(runner.stdout, file=sys.stderr)
                print(runner.stderr, file=sys.stderr)
                return 1

            report = json.loads(report_path.read_text(encoding="utf-8"))
            suite = report["metrics"]["tool_call_suite"]
            fanout = report["metrics"]["concurrent_fanout"]

            checks = [
                ("tool_call_suite.passed_cases == 5", suite["passed_cases"] == 5),
                ("tool_call_suite.pass_rate == 1.0", suite["pass_rate"] == 1.0),
                ("tool_call_suite.policy_violations_leaked == 0", suite["policy_violations_leaked"] == 0),
                ("concurrent_fanout.error_count == 0", fanout["error_count"] == 0),
            ]

            print(json.dumps(report, indent=2))
            failed = [name for name, ok in checks if not ok]
            for name, ok in checks:
                print(f"{'PASS' if ok else 'FAIL'}: {name}")
            if failed:
                print(f"\nE2E FAILED: {len(failed)} check(s): {failed}", file=sys.stderr)
                return 1
            print("\nE2E PASSED: all benchmark checks green.")
            return 0
        finally:
            if gateway_proc is not None:
                gateway_proc.terminate()
                try:
                    gateway_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    gateway_proc.kill()
            mock.stop()


if __name__ == "__main__":
    sys.exit(main())
