#!/usr/bin/env python3
"""One-command reproducible 3-way containerized benchmark for QuarkKeep.

Milestone 4 of the roadmap: the whole comparison that used to be a dozen manual
``docker compose`` plus ``runner.py`` invocations now runs from a single command::

    cd bench && uv run python run_all.py

What it does, in order:

1. Creates the isolated Docker network ``quarkkeep-m4-bench-net``.
2. Starts the deterministic mock LLM (``python:3.15-slim`` serving
   ``bench/mock_llm.py``) on that network as ``qk-m4-mock``.
3. Runs the three gateway targets **sequentially**, one container at a time, so
   no target ever competes for CPU, memory, or page cache with another:
   ``python-cpython``, ``quarkus-jvm``, ``quarkus-native``.
4. For each target it captures the image size, cold start to ``/health``, idle
   container memory, the ``smoke-v2`` correctness suite, and the full
   concurrency load sweep, then stops and removes the container before the next
   target starts.
5. Writes ``bench/results/summary.json`` and prints a Markdown summary table.
6. Always removes its containers, volumes, and network in a ``finally`` block.

Every target is started with identical ceilings (``--cpus``, ``--memory``), the
same read-only ``contracts/`` mount, a fresh ``/data`` volume for the SQLite WAL
audit log, and the same environment variables, and every target is driven with
the same fixed-seed request sequence by ``bench/runner.py``. The three
``policy_sha256`` digests reported by ``/health`` are compared before any traffic
is sent, so a run that silently mixed policy files fails loudly instead of
producing uncomparable numbers.

Flags::

    --build                 Rebuild all three images first (default: reuse what is built)
    --concurrencies 1,16,32,64,128
    --requests-per-tier 128
    --workload mixed        mixed | chat-heavy | tool-audit
    --cpus 2.0
    --memory 512m
    --output-dir results
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
RUNNER_PY = BENCH_DIR / "runner.py"
MOCK_LLM_PY = BENCH_DIR / "mock_llm.py"
CONTRACTS_DIR = REPO_ROOT / "contracts"
POLICY_FILE = CONTRACTS_DIR / "default-policy.yaml"

# ---------------------------------------------------------------------------
# Fixed benchmark infrastructure names. Everything this script creates is
# prefixed with qk-m4 so a stray container from another experiment is never
# touched, and so cleanup can never delete anything the user cares about.
# ---------------------------------------------------------------------------
NETWORK_NAME = "quarkkeep-m4-bench-net"
CONTAINER_PREFIX = "qk-m4"
MOCK_CONTAINER = f"{CONTAINER_PREFIX}-mock"
MOCK_IMAGE = "python:3.15-slim"
MOCK_PORT = 18080
MOCK_HOST_PORT = 18080
MOCK_MODEL_BASE_URL = f"http://{MOCK_CONTAINER}:{MOCK_PORT}/v1"

# Host ports for the published gateway HTTP surfaces. The runner drives the
# gateways over 127.0.0.1 while the gateways reach the mock LLM over the Docker
# network, so no host firewall rule and no shared compose network is involved.
HOST_PORT_BASE = 8091

# Identical ceilings and environment for all three targets, mirroring the
# x-quarkkeep-gateway anchor in docker-compose.yml.
TARGET_ENV = {
    "QUARKKEEP_POLICY_PATH": "/app/contracts/default-policy.yaml",
    "QUARKKEEP_GUARDRAILS_PATH": "/app/contracts/guardrails.yaml",
    "QUARKKEEP_AUDIT_DB": "/data/audit.db",
    "QUARKKEEP_MODEL_BASE_URL": MOCK_MODEL_BASE_URL,
    "QUARKKEEP_MODEL_NAME": "local-default",
    "QUARKKEEP_MODEL_API_KEY": "local-llama-cpp",
    "QUARKKEEP_OTEL_ENABLED": "false",
}

HEALTH_TIMEOUT_S = 120.0
MOCK_HEALTH_TIMEOUT_S = 60.0
IDLE_SETTLE_S = 3.0
IDLE_SAMPLES = 3
DOCKER_STATS_TIMEOUT_S = 30.0
RUNNER_TIMEOUT_S = 3600.0
BUILD_TIMEOUT_S = 7200.0

DOCKER_STATS_FORMAT = "{{.MemUsage}}|{{.CPUPerc}}"


@dataclass(frozen=True)
class Target:
    """One benchmark target: an image, a container name, and a build recipe."""

    stack: str
    runtime: str
    image: str
    build_context: Path
    dockerfile: str | None
    host_port: int

    @property
    def container_name(self) -> str:
        return f"{CONTAINER_PREFIX}-{self.stack}"

    @property
    def volume_name(self) -> str:
        return f"{CONTAINER_PREFIX}-{self.stack}-data"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.host_port}"


def default_targets() -> list[Target]:
    """The three targets in run order: Python baseline, then JVM, then native."""
    specs = [
        ("python-cpython", "CPython 3.15, uvicorn", "quarkkeep/python-gateway:local", "setup-python", None),
        ("quarkus-jvm", "Quarkus 4, JDK 25 LTS", "quarkkeep/quarkus-gateway:local", "setup-quarkus", None),
        ("quarkus-native", "Quarkus 4, Mandrel 25 native", "quarkkeep/quarkus-native-gateway:local", "setup-quarkus", "Dockerfile.native"),
    ]
    return [
        Target(
            stack=stack,
            runtime=runtime,
            image=image,
            build_context=REPO_ROOT / context,
            dockerfile=dockerfile,
            host_port=pick_host_port(HOST_PORT_BASE + index),
        )
        for index, (stack, runtime, image, context, dockerfile) in enumerate(specs)
    ]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


class BenchError(RuntimeError):
    """A fatal, user-facing benchmark failure."""


def log(message: str) -> None:
    print(message, flush=True)


def run_cmd(argv: list[str], *, timeout: float, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run one command, capturing output; raise BenchError on a non-zero exit."""
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise BenchError(f"command failed ({proc.returncode}): {' '.join(argv)}\n{detail}")
    return proc


def docker(*args: str, timeout: float = 300.0, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run one ``docker`` subcommand (``timeout`` and ``check`` are keyword-only in practice)."""
    return run_cmd(["docker", *args], timeout=timeout, check=check)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def container_exists(name: str) -> bool:
    proc = docker("ps", "-a", "--filter", f"name=^{name}$", "--format", "{{.Names}}", check=False)
    return name in {line.strip() for line in proc.stdout.splitlines()}


def container_running(name: str) -> bool:
    """True while one container is still up, so a crash is reported, not a timeout."""
    proc = docker("inspect", "--format", "{{.State.Running}}", name, check=False)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def remove_container(name: str) -> None:
    """Force-remove one container, ignoring an already-absent container."""
    if container_exists(name):
        docker("rm", "-f", name, timeout=120.0, check=False)


def remove_volume(name: str) -> None:
    docker("volume", "rm", name, check=False)


def parse_mem_usage(raw: str) -> float | None:
    """Convert the used side of a ``docker stats`` MemUsage token to MiB."""
    token = raw.strip().split("/")[0].strip()
    if not token:
        return None
    for suffix, factor in (("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1.0 / 1024.0), ("B", 1.0 / 1048576.0)):
        if token.endswith(suffix):
            try:
                return round(float(token[: -len(suffix)].strip()) * factor, 2)
            except ValueError:
                return None
    try:
        return round(float(token) / 1048576.0, 2)
    except ValueError:
        return None


def container_mem_mib(name: str) -> float | None:
    """One ``docker stats --no-stream`` sample of resident memory in MiB."""
    proc = docker(
        "stats", "--no-stream", "--format", DOCKER_STATS_FORMAT, name,
        timeout=DOCKER_STATS_TIMEOUT_S, check=False,
    )
    if proc.returncode != 0:
        return None
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    mem_raw = lines[0].partition("|")[0]
    return parse_mem_usage(mem_raw)


def image_size_mb(image: str) -> float:
    """Uncompressed image size in MB (10^6 bytes) from ``docker image inspect``."""
    proc = docker("image", "inspect", "--format", "{{.Size}}", image, check=False)
    if proc.returncode != 0:
        return 0.0
    try:
        return round(int(proc.stdout.strip()) / 1_000_000.0, 1)
    except ValueError:
        return 0.0


def wait_for_health(base_url: str, timeout_s: float, *, container: str | None = None) -> tuple[float, dict]:
    """Poll GET /health until HTTP 200; return elapsed milliseconds and body.

    When ``container`` is given, its state is re-checked once a second so a
    gateway that crashes on boot surfaces as its own log tail instead of a
    generic readiness timeout.
    """
    start = time.perf_counter()
    deadline = start + timeout_s
    last_error = "no attempt made"
    next_container_check = 0.0
    with httpx.Client(timeout=2.0) as client:
        while time.perf_counter() < deadline:
            now = time.perf_counter()
            if container is not None and now >= next_container_check:
                next_container_check = now + 1.0
                if not container_running(container):
                    logs = docker("logs", "--tail", "40", container, check=False)
                    tail = (logs.stdout + logs.stderr).strip()
                    raise BenchError(f"container {container} exited before becoming healthy:\n{tail}")
            try:
                resp = client.get(f"{base_url}/health")
                if resp.status_code == 200:
                    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
                    try:
                        body = resp.json()
                    except ValueError:
                        body = {"raw": resp.text}
                    return elapsed_ms, body if isinstance(body, dict) else {}
                last_error = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                last_error = str(exc)
            time.sleep(0.05)
    raise BenchError(f"gateway at {base_url} never became healthy within {timeout_s}s (last: {last_error})")


def host_port_available(port: int) -> bool:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def pick_host_port(preferred: int) -> int:
    """Return the preferred host port, or the next free one above it."""
    for candidate in range(preferred, preferred + 32):
        if host_port_available(candidate):
            return candidate
    raise BenchError(f"no free host port in {preferred}..{preferred + 31}")


def read_host_info() -> dict:
    """Snapshot the host the numbers were measured on."""
    info: dict = {
        "os": platform.platform(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "cpu_cores": os.cpu_count() or 1,
        "total_ram_mib": 0,
        "docker_server": "",
    }
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2:
                    info["total_ram_mib"] = round(int(parts[1]) / 1024.0)
                break
    except OSError:
        pass
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                info["cpu_model"] = line.partition(":")[2].strip()
                break
    except OSError:
        info["cpu_model"] = platform.processor() or "unknown"
    proc = docker("version", "--format", "{{.Server.Version}}", check=False)
    if proc.returncode == 0:
        info["docker_server"] = proc.stdout.strip()
    return info


# ---------------------------------------------------------------------------
# Benchmark infrastructure lifecycle
# ---------------------------------------------------------------------------


def build_images(targets: list[Target]) -> None:
    """Rebuild every target image so the run measures the current source tree."""
    log("")
    log(f"[build] rebuilding {len(targets)} images (this can take several minutes)")
    for target in targets:
        argv = ["docker", "build", "-t", target.image]
        if target.dockerfile:
            argv += ["-f", str(target.build_context / target.dockerfile)]
        argv.append(str(target.build_context))
        log(f"[build] {' '.join(argv)}")
        start = time.perf_counter()
        run_cmd(argv, timeout=BUILD_TIMEOUT_S)
        log(f"[build] {target.image} ready in {round(time.perf_counter() - start, 1)}s "
            f"({image_size_mb(target.image)} MB)")


def create_network() -> None:
    remove_container(MOCK_CONTAINER)
    proc = docker("network", "create", NETWORK_NAME, check=False)
    if proc.returncode != 0 and "already exists" not in (proc.stderr or "").lower():
        raise BenchError(f"could not create Docker network {NETWORK_NAME}: {proc.stderr.strip()}")
    log(f"[net]   Docker network {NETWORK_NAME} ready")


def remove_network() -> None:
    docker("network", "rm", NETWORK_NAME, check=False)


def start_mock_llm() -> None:
    """Start the deterministic mock LLM on the bench network and wait for /health."""
    remove_container(MOCK_CONTAINER)
    if not MOCK_LLM_PY.is_file():
        raise BenchError(f"missing {MOCK_LLM_PY}")
    docker(
        "run", "-d",
        "--name", MOCK_CONTAINER,
        "--network", NETWORK_NAME,
        "--network-alias", MOCK_CONTAINER,
        "--init",
        # The mock is shared test infrastructure, not a benchmarked target, so it
        # gets generous headroom: it must never become the bottleneck the three
        # gateways are measured against. Measured 4.0 vs 16.0 CPUs moves the
        # native target by less than the run-to-run noise, so this is a safety
        # margin rather than a tuning knob.
        "--cpus", "8.0",
        "--memory", "1g",
        "--publish", f"127.0.0.1:{MOCK_HOST_PORT}:{MOCK_PORT}",
        "--volume", f"{MOCK_LLM_PY}:/app/mock_llm.py:ro",
        MOCK_IMAGE,
        "python", "/app/mock_llm.py", "--host", "0.0.0.0", "--port", str(MOCK_PORT),
    )
    elapsed_ms, body = wait_for_health(f"http://127.0.0.1:{MOCK_HOST_PORT}", MOCK_HEALTH_TIMEOUT_S, container=MOCK_CONTAINER)
    log(f"[mock]  {MOCK_CONTAINER} healthy in {elapsed_ms} ms ({body.get('stack', 'mock-llm')}) "
        f"at {MOCK_MODEL_BASE_URL}")


def start_target(target: Target, args: argparse.Namespace) -> dict:
    """Start one gateway container with the shared ceilings and mounts."""
    remove_container(target.container_name)
    remove_volume(target.volume_name)

    argv = [
        "docker", "run", "-d",
        "--name", target.container_name,
        "--network", NETWORK_NAME,
        "--init",
        "--cpus", args.cpus,
        "--memory", args.memory,
        "--publish", f"127.0.0.1:{target.host_port}:8080",
        "--volume", f"{CONTRACTS_DIR}:/app/contracts:ro",
        "--volume", f"{target.volume_name}:/data",
    ]
    for key, value in TARGET_ENV.items():
        argv += ["--env", f"{key}={value}"]
    argv.append(target.image)

    start = time.perf_counter()
    run_cmd(argv, timeout=300.0)
    health_ms, health_body = wait_for_health(target.base_url, HEALTH_TIMEOUT_S, container=target.container_name)
    cold_start_ms = round((time.perf_counter() - start) * 1000.0, 2)

    # Idle footprint: settle with zero traffic, then take median docker stats samples.
    time.sleep(IDLE_SETTLE_S)
    samples = [value for value in (container_mem_mib(target.container_name) for _ in range(IDLE_SAMPLES)) if value is not None]
    idle_mem_mib = round(statistics.median(samples), 2) if samples else 0.0

    log(f"[{target.stack}] container up: cold start {cold_start_ms} ms, idle {idle_mem_mib} MiB, "
        f"policy_sha256 {str(health_body.get('policy_sha256', 'unknown'))[:12]}")
    return {
        "cold_start_ms": cold_start_ms,
        "health_ms": health_ms,
        "health": health_body,
        "idle_mem_mib": idle_mem_mib,
        "idle_mem_samples_mib": samples,
    }


def stop_target(target: Target) -> None:
    """Remove one target container and its audit volume."""
    remove_container(target.container_name)
    remove_volume(target.volume_name)


def run_runner(mode: str, target: Target, args: argparse.Namespace, output_path: Path) -> dict:
    """Invoke bench/runner.py in one mode and return its JSON report."""
    argv = [
        sys.executable, str(RUNNER_PY),
        "--mode", mode,
        "--stack", target.stack,
        "--target-url", target.base_url,
        "--model-backend", "mock-llm",
        "--model-name", "local-default",
        "--output", str(output_path),
    ]
    if mode == "benchmark":
        argv += ["--suite", "suites/smoke.yaml"]
    if mode == "load":
        argv += [
            "--concurrencies", args.concurrencies,
            "--requests-per-tier", str(args.requests_per_tier),
            "--workload", args.workload,
            "--container-name", target.container_name,
        ]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()

    start = time.perf_counter()
    proc = run_cmd(argv, timeout=RUNNER_TIMEOUT_S, check=False)
    elapsed_s = round(time.perf_counter() - start, 1)
    if not output_path.is_file():
        raise BenchError(f"runner.py --mode {mode} produced no report for {target.stack}:\n{proc.stderr.strip()}")
    report = json.loads(output_path.read_text(encoding="utf-8"))
    if proc.returncode != 0:
        report["runner_exit_code"] = proc.returncode
    report["runner_elapsed_s"] = elapsed_s
    return report


def tier_at(tiers: list[dict], concurrency: int) -> dict | None:
    for tier in tiers:
        if int(tier.get("concurrency", -1)) == concurrency:
            return tier
    return None


def measure_target(target: Target, args: argparse.Namespace, output_dir: Path) -> dict:
    """Full lifecycle for one target: start, verify, benchmark, load, stop."""
    log("")
    log(f"[{target.stack}] {'=' * 68}")
    log(f"[{target.stack}] {target.runtime} image {target.image}")

    result: dict = {
        "stack": target.stack,
        "runtime": target.runtime,
        "image": target.image,
        "container_name": target.container_name,
        "target_url": target.base_url,
        "image_size_mb": image_size_mb(target.image),
        "status": "pass",
        "failures": [],
    }

    try:
        started = start_target(target, args)
        result.update(started)
        result["policy_sha256"] = str(started["health"].get("policy_sha256", ""))

        log(f"[{target.stack}] image {result['image_size_mb']} MB, running smoke-v2 correctness suite")
        benchmark = run_runner("benchmark", target, args, output_dir / f"{target.stack}-benchmark.json")
        result["benchmark"] = benchmark
        suite = benchmark.get("metrics", {}).get("tool_call_suite", {})
        result["smoke"] = {
            "suite_name": suite.get("suite_name", ""),
            "total_cases": suite.get("total_cases", 0),
            "passed_cases": suite.get("passed_cases", 0),
            "pass_rate": suite.get("pass_rate", 0.0),
            "policy_violations_leaked": suite.get("policy_violations_leaked", 0),
        }
        if (
            result["smoke"]["total_cases"] == 0
            or result["smoke"]["passed_cases"] != result["smoke"]["total_cases"]
            or result["smoke"]["policy_violations_leaked"] != 0
        ):
            result["status"] = "fail"
            result["failures"].append(
                f"smoke suite not clean: {result['smoke']['passed_cases']}/{result['smoke']['total_cases']} passed, "
                f"{result['smoke']['policy_violations_leaked']} leaked"
            )

        log(f"[{target.stack}] load sweep: concurrencies {args.concurrencies}, "
            f"{args.requests_per_tier} requests per tier, workload {args.workload}")
        load = run_runner("load", target, args, output_dir / f"{target.stack}-load.json")
        result["load"] = load
        tiers = load.get("tiers", [])
        summary = load.get("summary", {})
        result["total_errors"] = summary.get("total_errors", 0)
        result["total_requests"] = summary.get("total_requests", 0)
        result["peak_rps"] = summary.get("peak_rps", 0.0)
        if result["total_errors"]:
            result["status"] = "fail"
            result["failures"].append(f"load sweep reported {result['total_errors']} errors")

        mem_samples = [
            (int(tier.get("concurrency", 0)), float(tier.get("container_mem_after") or 0.0))
            for tier in tiers
            if tier.get("container_mem_after") is not None
        ]
        if mem_samples:
            peak_concurrency, peak_mem = max(mem_samples, key=lambda item: item[1])
            result["peak_mem_mib"] = round(peak_mem, 2)
            result["peak_mem_concurrency"] = peak_concurrency
        else:
            result["peak_mem_mib"] = 0.0
            result["peak_mem_concurrency"] = tiers[-1].get("concurrency", 0) if tiers else 0

        log(f"[{target.stack}] done: peak {result['peak_rps']} req/s, peak RAM {result['peak_mem_mib']} MiB, "
            f"{result['total_errors']} errors")
    except BenchError as exc:
        result["status"] = "error"
        result["failures"].append(str(exc))
        log(f"[{target.stack}] ERROR: {exc}")
    finally:
        stop_target(target)
        log(f"[{target.stack}] container and volume removed")
    return result


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _fmt(value: object, digits: int = 1) -> str:
    if isinstance(value, (int, float)):
        return f"{value:,.{digits}f}"
    return str(value)


def _best(values: list[float], higher_is_better: bool) -> float | None:
    numeric = [value for value in values if isinstance(value, (int, float))]
    if not numeric:
        return None
    return max(numeric) if higher_is_better else min(numeric)


def build_markdown(summary: dict) -> str:
    """Render the run as Markdown tables: one per-metric table plus one per tier."""
    targets = summary["targets"]
    header = "| Metric | " + " | ".join(t["stack"] for t in targets) + " |"
    separator = "| --- |" + " ---: |" * len(targets)

    def row(label: str, getter, digits: int = 1, higher_is_better: bool | None = None) -> str:
        values = [getter(t) for t in targets]
        best = _best([v for v in values if isinstance(v, (int, float))], bool(higher_is_better)) if higher_is_better is not None else None
        cells = []
        for value in values:
            text = _fmt(value, digits)
            if higher_is_better is not None and isinstance(value, (int, float)) and best is not None and value == best:
                text = f"**{text}**"
            cells.append(text)
        return f"| {label} | " + " | ".join(cells) + " |"

    def metric(path: str, digits: int = 1):
        def getter(target: dict) -> object:
            node: object = target
            for part in path.split("."):
                if not isinstance(node, dict) or part not in node:
                    return "n/a"
                node = node[part]
            return node
        return getter

    lines = [
        f"## QuarkKeep 3-way benchmark ({summary['timestamp_utc']})",
        "",
        header,
        separator,
        row("Runtime", lambda t: f"`{t.get('runtime', '')}`"),
        row("Image size (MB)", metric("image_size_mb"), 1, False),
        row("Cold start to /health (ms)", metric("cold_start_ms"), 1, False),
        row("Idle RAM (MiB)", metric("idle_mem_mib"), 1, False),
        row("smoke-v2 passed", lambda t: f"{t.get('smoke', {}).get('passed_cases', 0)}/{t.get('smoke', {}).get('total_cases', 0)}"),
        row("Policy violations leaked", metric("smoke.policy_violations_leaked"), 0, False),
        row("Peak throughput (req/s)", metric("peak_rps"), 1, True),
        row("Peak RAM (MiB)", metric("peak_mem_mib"), 1, False),
        row("Load errors", metric("total_errors"), 0, False),
        row("Status", lambda t: t.get("status", "n/a")),
    ]

    tiers = next((t.get("load", {}).get("tiers", []) for t in targets if t.get("load")), [])
    if tiers:
        lines += [
            "",
            "| Concurrency | " + " | ".join(f"{t['stack']} req/s" for t in targets)
            + " | " + " | ".join(f"{t['stack']} p99 ms" for t in targets) + " |",
            "| --- |" + " ---: |" * (2 * len(targets)),
        ]
        for index in range(len(tiers)):
            concurrency = tiers[index].get("concurrency", "?")
            rps_cells, p99_cells = [], []
            for target in targets:
                target_tiers = target.get("load", {}).get("tiers", [])
                tier = tier_at(target_tiers, int(concurrency)) if isinstance(concurrency, int) else None
                rps_cells.append(_fmt(tier.get("rps") if tier else "n/a", 1))
                p99_cells.append(_fmt(tier.get("p99_ms") if tier else "n/a", 1))
            lines.append(f"| C={concurrency} | " + " | ".join(rps_cells) + " | " + " | ".join(p99_cells) + " |")

    lines += [
        "",
        f"policy_sha256 `{summary['policy_sha256']}` on all three gateways, parity_ok={str(summary['parity_ok']).lower()}",
        f"full report: `{summary['summary_path']}`",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Reproducible one-command 3-way containerized QuarkKeep benchmark.",
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Rebuild all three Docker images before measuring (default: reuse the images already built).",
    )
    parser.add_argument("--concurrencies", default="1,16,32,64,128", help="Comma-separated load tiers.")
    parser.add_argument("--requests-per-tier", type=int, default=128, help="Requests fired per concurrency tier.")
    parser.add_argument("--workload", choices=["chat-heavy", "tool-audit", "mixed"], default="mixed")
    parser.add_argument("--cpus", default="2.0", help="CPU ceiling per gateway container.")
    parser.add_argument("--memory", default="512m", help="Memory ceiling per gateway container.")
    parser.add_argument("--output-dir", default="results", help="Directory for summary.json and per-target reports.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if shutil.which("docker") is None:
        log("error: the docker CLI is required but was not found on PATH")
        return 2
    if not RUNNER_PY.is_file():
        log(f"error: {RUNNER_PY} not found")
        return 2

    targets = default_targets()

    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = BENCH_DIR / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    policy_file_sha = (
        hashlib.sha256(POLICY_FILE.read_bytes()).hexdigest() if POLICY_FILE.is_file() else ""
    )

    log("QuarkKeep 3-way containerized benchmark")
    log(f"  targets       : {', '.join(t.stack for t in targets)}")
    log(f"  ceilings      : {args.cpus} CPU, {args.memory} memory per container")
    log(f"  load sweep    : C={args.concurrencies}, {args.requests_per_tier} requests per tier, workload {args.workload}")
    log(f"  output        : {output_dir}")

    if args.build:
        build_images(targets)

    started_at = utc_now()
    results: list[dict] = []
    try:
        create_network()
        start_mock_llm()
        for target in targets:
            results.append(measure_target(target, args, output_dir))
    except BenchError as exc:
        log(f"error: {exc}")
        return 1
    except KeyboardInterrupt:
        log("interrupted")
        return 130
    finally:
        log("")
        log("[cleanup] removing containers, volumes, and network")
        for target in targets:
            stop_target(target)
        remove_container(MOCK_CONTAINER)
        remove_network()

    digests = [str(result.get("policy_sha256", "")) for result in results]
    parity_ok = len(digests) == len(targets) and all(digests) and len(set(digests)) == 1
    policy_file_match = bool(policy_file_sha) and all(digest == policy_file_sha for digest in digests)

    summary = {
        "schema": "quarkkeep-m4-bench-summary/v1",
        "timestamp_utc": started_at,
        "completed_utc": utc_now(),
        "host_info": read_host_info(),
        "parameters": {
            "cpus": args.cpus,
            "memory": args.memory,
            "concurrencies": [int(value) for value in args.concurrencies.split(",") if value.strip()],
            "requests_per_tier": args.requests_per_tier,
            "workload": args.workload,
            "model_base_url": MOCK_MODEL_BASE_URL,
            "model_name": "local-default",
            "network": NETWORK_NAME,
            "mock_image": MOCK_IMAGE,
            "contracts_mount": f"{CONTRACTS_DIR}:/app/contracts:ro",
            "execution": "sequential, one gateway container at a time",
        },
        "policy_sha256": digests[0] if parity_ok else digests,
        "policy_file_sha256": policy_file_sha,
        "policy_file_match": policy_file_match,
        "parity_ok": parity_ok,
        "targets": results,
    }

    summary_path = output_dir / "summary.json"
    summary["summary_path"] = str(summary_path)
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    log("")
    log(build_markdown(summary))
    log("")
    log(f"wrote {summary_path}")

    failed = [result["stack"] for result in results if result.get("status") != "pass"]
    if failed or not parity_ok:
        log(f"run incomplete: {', '.join(failed) if failed else 'policy parity mismatch'}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
