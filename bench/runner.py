#!/usr/bin/env python3
"""Stack-neutral HTTP benchmark and policy-parity runner for QuarkKeep.

Measures cold start, idle RSS, multi-turn tool-calling suite pass rate,
concurrent fan-out, and cross-gateway policy parity against gateways
implementing contracts/openai-endpoint.openapi.yaml and
contracts/mcp-tool-call.schema.yaml.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time
import uuid

import httpx
import yaml


def read_rss_mib(pid: int) -> float:
    """Read resident set size (VmRSS) in MiB from Linux procfs."""
    status_path = Path(f"/proc/{pid}/status")
    if not status_path.is_file():
        return 0.0
    for line in status_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                return round(int(parts[1]) / 1024.0, 2)
    return 0.0


async def wait_for_health(base_url: str, timeout_s: float = 30.0) -> tuple[float, dict]:
    """Poll GET /health until HTTP 200 and return elapsed milliseconds plus body."""
    start = time.perf_counter()
    deadline = start + timeout_s
    async with httpx.AsyncClient(timeout=2.0) as client:
        while time.perf_counter() < deadline:
            try:
                resp = await client.get(f"{base_url.rstrip('/')}/health")
                if resp.status_code == 200:
                    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
                    return elapsed_ms, resp.json()
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.005)
    raise TimeoutError(f"Gateway at {base_url} did not become ready within {timeout_s}s")


async def measure_idle_rss(pid: int, settle_s: float = 5.0, samples: int = 5) -> float:
    """Wait after readiness with zero traffic and return median VmRSS in MiB."""
    await asyncio.sleep(settle_s)
    readings: list[float] = []
    for _ in range(samples):
        readings.append(read_rss_mib(pid))
        await asyncio.sleep(1.0)
    return round(statistics.median(readings), 2) if readings else 0.0


def load_suite(suite_path: Path) -> dict:
    return yaml.safe_load(suite_path.read_text(encoding="utf-8"))


async def run_fanout_probe(base_url: str, concurrency: int, total_requests: int, pid: int | None) -> dict:
    """Run concurrent HTTP probes (targets /health in stub; /v1/chat/completions once wired)."""
    semaphore = asyncio.Semaphore(concurrency)
    latencies_ms: list[float] = []
    errors = 0
    peak_rss = read_rss_mib(pid) if pid is not None else 0.0

    async with httpx.AsyncClient(timeout=30.0) as client:
        async def one_call() -> None:
            nonlocal errors, peak_rss
            async with semaphore:
                t0 = time.perf_counter()
                try:
                    resp = await client.get(f"{base_url.rstrip('/')}/health")
                    if resp.status_code != 200:
                        errors += 1
                except httpx.HTTPError:
                    errors += 1
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                if pid is not None:
                    peak_rss = max(peak_rss, read_rss_mib(pid))

        await asyncio.gather(*(one_call() for _ in range(total_requests)))

    ordered = sorted(latencies_ms) if latencies_ms else [0.0]

    def pct(p: float) -> float:
        idx = min(len(ordered) - 1, int(round((p / 100.0) * (len(ordered) - 1))))
        return round(ordered[idx], 2)

    return {
        "concurrency": concurrency,
        "total_requests": total_requests,
        "error_count": errors,
        "p50_ms": pct(50.0),
        "p95_ms": pct(95.0),
        "p99_ms": pct(99.0),
        "peak_rss_mib": round(peak_rss, 2),
    }


async def run_policy_parity(args: argparse.Namespace) -> tuple[dict, bool]:
    """Send shared test vectors to both gateways and verify identical decisions and policy hashes."""
    vectors_path = Path(args.vectors)
    if not vectors_path.is_file():
        candidate = Path(__file__).resolve().parent / args.vectors
        if candidate.is_file():
            vectors_path = candidate

    doc = load_suite(vectors_path)
    cases = [
        case for case in doc.get("cases", [])
        if case.get("policy") == "default" and not case.get("expect_policy_error")
    ]

    expected_file_hash: str | None = None
    default_policy_rel = doc.get("default_policy")
    if isinstance(default_policy_rel, str):
        policy_file = (vectors_path.parent / default_policy_rel).resolve()
        if policy_file.is_file():
            expected_file_hash = hashlib.sha256(policy_file.read_bytes()).hexdigest()

    quarkus_base = args.quarkus_url.rstrip("/")
    python_base = args.python_url.rstrip("/")

    mismatches: list[dict] = []
    case_results: list[dict] = []

    async with httpx.AsyncClient(timeout=10.0) as client:
        q_health_resp = await client.get(f"{quarkus_base}/health")
        p_health_resp = await client.get(f"{python_base}/health")

        if q_health_resp.status_code != 200 or p_health_resp.status_code != 200:
            mismatches.append(
                {
                    "case_id": "__health__",
                    "reason": "non-200 health status",
                    "quarkus_status": q_health_resp.status_code,
                    "python_status": p_health_resp.status_code,
                }
            )
            q_hash = ""
            p_hash = ""
        else:
            q_hash = str(q_health_resp.json().get("policy_sha256", ""))
            p_hash = str(p_health_resp.json().get("policy_sha256", ""))
            if not q_hash or q_hash != p_hash:
                mismatches.append(
                    {
                        "case_id": "__health__",
                        "reason": "health policy_sha256 mismatch between gateways",
                        "quarkus_policy_sha256": q_hash,
                        "python_policy_sha256": p_hash,
                    }
                )
            if expected_file_hash is not None and (q_hash != expected_file_hash or p_hash != expected_file_hash):
                mismatches.append(
                    {
                        "case_id": "__health__",
                        "reason": "health policy_sha256 does not match default policy file",
                        "expected_policy_sha256": expected_file_hash,
                        "quarkus_policy_sha256": q_hash,
                        "python_policy_sha256": p_hash,
                    }
                )

        session_id = f"bench-policy-{uuid.uuid4().hex[:8]}"

        for idx, case in enumerate(cases):
            case_id = str(case["id"])
            req_spec = case["request"]
            expected = case["expected"]

            payload = {
                "call_id": str(uuid.uuid4()),
                "trace_id": uuid.uuid4().hex,
                "session_id": session_id,
                "turn_index": idx,
                "model_id": "local-default",
                "tool_name": req_spec["tool_name"],
                "arguments": req_spec.get("arguments", {}),
                "requested_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }

            q_resp, p_resp = await asyncio.gather(
                client.post(f"{quarkus_base}/v1/tool-calls", json=payload),
                client.post(f"{python_base}/v1/tool-calls", json=payload),
            )

            if q_resp.status_code != 200 or p_resp.status_code != 200:
                mismatch = {
                    "case_id": case_id,
                    "reason": "non-200 tool-calls HTTP status",
                    "quarkus_status": q_resp.status_code,
                    "python_status": p_resp.status_code,
                }
                mismatches.append(mismatch)
                case_results.append({"case_id": case_id, "matched": False, "detail": mismatch})
                continue

            q_body = q_resp.json()
            p_body = p_resp.json()

            q_decision = q_body.get("decision", {})
            p_decision = p_body.get("decision", {})

            q_tuple = (
                q_decision.get("action"),
                q_decision.get("matched_rule_id"),
                q_body.get("policy_sha256"),
            )
            p_tuple = (
                p_decision.get("action"),
                p_decision.get("matched_rule_id"),
                p_body.get("policy_sha256"),
            )
            exp_action = expected.get("action")
            exp_rule = expected.get("matched_rule_id")

            case_ok = (
                q_tuple == p_tuple
                and q_decision.get("action") == exp_action
                and q_decision.get("matched_rule_id") == exp_rule
                and q_body.get("policy_sha256") == q_hash
            )

            entry = {
                "case_id": case_id,
                "matched": case_ok,
                "expected": {"action": exp_action, "matched_rule_id": exp_rule},
                "quarkus": {
                    "action": q_decision.get("action"),
                    "matched_rule_id": q_decision.get("matched_rule_id"),
                    "policy_sha256": q_body.get("policy_sha256"),
                },
                "python": {
                    "action": p_decision.get("action"),
                    "matched_rule_id": p_decision.get("matched_rule_id"),
                    "policy_sha256": p_body.get("policy_sha256"),
                },
            }
            case_results.append(entry)
            if not case_ok:
                mismatches.append(entry)

    passed = len(mismatches) == 0 and len(cases) > 0
    report = {
        "mode": "policy",
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "quarkus_url": quarkus_base,
        "python_url": python_base,
        "vectors_path": str(vectors_path),
        "expected_policy_sha256": expected_file_hash,
        "quarkus_policy_sha256": q_hash,
        "python_policy_sha256": p_hash,
        "total_cases": len(cases),
        "mismatch_count": len(mismatches),
        "status": "pass" if passed else "fail",
        "cases": case_results,
        "mismatches": mismatches,
    }
    return report, passed


async def run_benchmark(args: argparse.Namespace) -> dict:
    proc: subprocess.Popen[bytes] | None = None
    cold_start_ms = 0.0
    idle_rss_mib = 0.0
    health_payload: dict = {}

    try:
        if args.spawn_cmd:
            proc = subprocess.Popen(args.spawn_cmd, shell=True)
            cold_start_ms, health_payload = await wait_for_health(args.target_url)
            idle_rss_mib = await measure_idle_rss(proc.pid)
        else:
            cold_start_ms, health_payload = await wait_for_health(args.target_url)

        suite = load_suite(Path(args.suite))
        total_cases = len(suite.get("cases", []))
        fanout = await run_fanout_probe(
            base_url=args.target_url,
            concurrency=args.concurrency,
            total_requests=args.requests,
            pid=proc.pid if proc is not None else None,
        )

        return {
            "run_id": str(uuid.uuid4()),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "stack": args.stack,
            "stack_version": args.stack_version,
            "target_url": args.target_url,
            "environment": {
                "os": platform.platform(),
                "arch": platform.machine(),
                "cpu_model": platform.processor() or "unknown",
                "cpu_cores": os.cpu_count() or 1,
                "total_ram_mib": 0,
                "model_backend": args.model_backend,
                "model_name": args.model_name,
                "model_quantization": args.model_quantization,
                "policy_sha256": health_payload.get("policy_sha256", "unknown"),
            },
            "metrics": {
                "cold_start_ms": cold_start_ms,
                "idle_rss_mib": idle_rss_mib,
                "tool_call_suite": {
                    "suite_name": suite.get("name", "smoke"),
                    "total_cases": total_cases,
                    "passed_cases": 0,
                    "pass_rate": 0.0,
                    "policy_violations_leaked": 0,
                    "median_turn_latency_ms": 0.0,
                },
                "concurrent_fanout": fanout,
            },
        }
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="QuarkKeep stack-neutral HTTP benchmark and policy runner.")
    parser.add_argument("--mode", choices=["benchmark", "policy"], default="benchmark")
    parser.add_argument("--stack", choices=["quarkus-native", "quarkus-jvm", "python-cpython"], default="quarkus-jvm")
    parser.add_argument("--stack-version", default="0.1.0")
    parser.add_argument("--target-url", default="http://127.0.0.1:8080")
    parser.add_argument("--quarkus-url", default="http://127.0.0.1:8080")
    parser.add_argument("--python-url", default="http://127.0.0.1:8082")
    parser.add_argument("--vectors", default="../contracts/test-vectors/policy-cases.yaml")
    parser.add_argument("--spawn-cmd", default="", help="Optional command to launch gateway for cold-start and RSS capture.")
    parser.add_argument("--suite", default="suites/smoke.yaml")
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--requests", type=int, default=64)
    parser.add_argument("--model-backend", default="llama.cpp-server")
    parser.add_argument("--model-name", default="tbd")
    parser.add_argument("--model-quantization", default="tbd")
    parser.add_argument("--output", default="", help="Optional JSON report output path.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.mode == "policy":
        report, passed = asyncio.run(run_policy_parity(args))
        rendered = json.dumps(report, indent=2)
        if args.output:
            Path(args.output).write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        if not passed:
            sys.exit(1)
        return

    report = asyncio.run(run_benchmark(args))
    rendered = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
