# Measured results (2026-12-09)

Three-way containerized comparison of `python-cpython` (Python 3.15), `quarkus-jvm` (JDK 25 LTS), and `quarkus-native` (Mandrel 25) running the shared QuarkKeep policy-gated gateway contracts and HTTP benchmark suite.

**Headline:** `quarkus-native` idles at **9.2 MiB** (4.8x leaner than Python, 12.0x leaner than JVM), reaches `/health` in **325 ms** from a **281 MB** image, and peaks at **762.1 req/s** at `C=128` with **149.2 ms** p99 latency vs Python at **256.5 req/s** and **468.0 ms** p99.

Every number on this page comes from one command, `cd bench && uv run python run_all.py`, which writes `bench/results/summary.json`. Reference commits: `be42cea` (Mandrel 25 `Dockerfile.native` and Jackson native reflection config) and `f9e3e53` (`quarkkeep-quarkus-native` service wired into `docker-compose.yml` and docs).

## Benchmark constraints and correctness parity

| Parameter | Setting |
| --- | --- |
| Orchestrator | `bench/run_all.py`, one command, isolated `quarkkeep-m4-bench-net` Docker network |
| Model backend | Deterministic `bench/mock_llm.py` in `python:3.15-slim` on port 18080 |
| Container ceilings | 2.0 CPU and 512 MiB memory per container |
| Execution order | Sequential runs (one gateway under test at a time) |
| Requests per tier | 128 requests per concurrency tier after warmup |
| Traffic determinism | Fixed-seed, byte-identical request sequence across all three stacks |
| Workload mix | 50% 4 KB chat with regex guardrails, 30% 2-turn tool call with SQLite WAL write, 20% 403 prompt-injection block |
| Smoke suite (`smoke-v2`) | 5/5 passed on all three stacks |
| Policy leak check | 0 leaked policy violations on all three stacks |
| Policy digest (`policy_sha256`) | Identical `b143e556a9d2` reported by `/health` on all three stacks |
| Load sweep error count | 0 errors across every concurrency tier |

## Container footprint

![QuarkKeep 3-way benchmark](img/quarkkeep-3way-benchmark.png)

| Metric | `python-cpython` (Py 3.15) | `quarkus-jvm` (JDK 25) | `quarkus-native` (Mandrel 25) |
| --- | ---: | ---: | ---: |
| Container image size | 451.2 MB | 558.5 MB | **280.7 MB** |
| Cold start to `/health` | 2,570 ms | 1,094 ms | **325 ms** |
| Idle RAM (docker stats) | 44.1 MiB | 110.1 MiB | **9.2 MiB** |
| Peak RAM at `C=128` | **52.4 MiB** | 149.3 MiB | 65.6 MiB |

`quarkus-native` cuts idle memory by 4.8x vs `python-cpython` and 12.0x vs `quarkus-jvm`, reaches readiness 7.9x faster than Python and 3.4x faster than JVM, and ships in the smallest container image (280.7 MB). At `C=128`, `quarkus-native` holds 65.6 MiB peak RAM while sustaining 3.0x the throughput of Python.

## Concurrency load sweep

| Concurrency tier | `python-cpython` (req/s) | `quarkus-jvm` (req/s) | `quarkus-native` (req/s) | Notes |
| --- | ---: | ---: | ---: | --- |
| `C=1` | 21.1 | 193.0 | **266.7** | 0 errors on all stacks |
| `C=16` | 301.9 | 313.0 | **324.7** | 0 errors on all stacks |
| `C=32` | **409.0** | 538.6 | 519.6 | Python peaks here, then falls back |
| `C=64` | 360.0 | 660.1 | **671.7** | Python throughput drops; native pulls ahead |
| `C=128` | 256.5 | 736.9 | **762.1** | Python saturates; native and JVM keep scaling |
| `p50` at `C=128` | 265.8 ms | 82.1 ms | **78.4 ms** | Native 3.4x lower median latency than Python |
| `p99` at `C=128` | 468.0 ms | 162.4 ms | **149.2 ms** | Native 3.1x lower p99 than Python |

### Run-to-run spread

Three consecutive `run_all.py` runs on this host put `quarkus-native` between 762 and 852 req/s at `C=128`, `quarkus-jvm` between 701 and 773 req/s, and `python-cpython` between 409 and 494 req/s at its `C=32` peak. The tables and the chart above are one complete run.

Stable across all three runs: `quarkus-native` idling at 9.2 to 9.3 MiB, `python-cpython` peaking at `C=32` and then falling back, and Python carrying a 3x to 4x higher `p99` at `C=128`. Not stable: the exact ranking of `quarkus-native` and `quarkus-jvm` at `C=64`, which swapped between runs, so treat the two Quarkus targets as statistically tied at that tier.

## Reproduction commands

One command runs the whole comparison: it creates the isolated Docker network, starts the mock LLM, runs the three gateway containers sequentially under identical ceilings, verifies `policy_sha256` parity across all three, and writes `bench/results/summary.json`.

```console
cd bench
uv run python run_all.py                 # add --build to rebuild all three images first
```

Render the published chart from that report:

```console
uv run --with matplotlib python3 tools/make_benchmark_chart.py
```

The manual, step-by-step equivalent is below; it drives the same `bench/runner.py` modes against containers started by `docker compose`.

Start the containerized deterministic mock LLM and target gateway on the shared Docker network:

```console
QUARKKEEP_MODEL_BASE_URL=http://mock-llm:18080/v1 \
  docker compose --profile bench --profile native up -d
```

Run sequential sweeps with identical concurrency tiers, request counts, and mixed workload:

```console
cd bench
uv run runner.py --mode load --stack python-cpython \
  --target-url http://127.0.0.1:8082 \
  --model-backend mock-llm --model-name local-default \
  --concurrencies 1,16,32,64,128 --requests-per-tier 128 --workload mixed \
  --container-name quarkkeep-quarkkeep-python-1 \
  --output results/load-python-cpython-container.json

uv run runner.py --mode load --stack quarkus-jvm \
  --target-url http://127.0.0.1:8081 \
  --model-backend mock-llm --model-name local-default \
  --concurrencies 1,16,32,64,128 --requests-per-tier 128 --workload mixed \
  --container-name quarkkeep-quarkkeep-quarkus-1 \
  --output results/load-quarkus-jvm-container.json

uv run runner.py --mode load --stack quarkus-native \
  --target-url http://127.0.0.1:8083 \
  --model-backend mock-llm --model-name local-default \
  --concurrencies 1,16,32,64,128 --requests-per-tier 128 --workload mixed \
  --container-name quarkkeep-quarkkeep-quarkus-native-1 \
  --output results/load-quarkus-native-container.json
```

Verify cross-stack policy parity (`policy_sha256` and every shared vector decision):

```console
cd bench
uv run runner.py --mode policy \
  --quarkus-url http://127.0.0.1:8081 \
  --python-url http://127.0.0.1:8082 \
  --output results/policy-parity-containers.json
```
