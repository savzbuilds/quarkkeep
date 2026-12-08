#!/usr/bin/env python3
"""Stack-neutral HTTP benchmark runner stub for QuarkKeep.

Measures cold start, idle RSS, multi-turn tool-calling suite pass rate, and
concurrent fan-out against any gateway implementing contracts/openai-endpoint.openapi.yaml.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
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
    parser = argparse.ArgumentParser(description="QuarkKeep stack-neutral HTTP benchmark runner.")
    parser.add_argument("--stack", choices=["quarkus-native", "quarkus-jvm", "python-cpython"], required=True)
    parser.add_argument("--stack-version", default="0.1.0")
    parser.add_argument("--target-url", default="http://127.0.0.1:8080")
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
    report = asyncio.run(run_benchmark(args))
    rendered = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
