# Measured results (2026-12-09)

Three-way containerized comparison of `python-cpython` (Python 3.15), `quarkus-jvm` (JDK 25 LTS), and `quarkus-native` (Mandrel 25) running the shared QuarkKeep policy-gated gateway contracts and HTTP benchmark suite.

**Headline:** `quarkus-native` idles at **10.0 MiB** (4.8x leaner than Python, 13.7x leaner than JVM), boots in **18 ms** inside a **281 MB** image, peaks at **857.0 req/s** at `C=64`, and holds **802.6 req/s** at `C=128` with **141.7 ms** p99 latency vs Python at **238.1 req/s** and **494.9 ms** p99.

Reference commits: `be42cea` (Mandrel 25 `Dockerfile.native` and Jackson native reflection config) and `f9e3e53` (`quarkkeep-quarkus-native` service wired into `docker-compose.yml` and docs).

## Benchmark constraints and correctness parity

| Parameter | Setting |
| --- | --- |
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

![QuarkKeep 3-way container footprint](img/2026-12-09-quarkkeep-footprint.png)

| Metric | `python-cpython` (Py 3.15) | `quarkus-jvm` (JDK 25) | `quarkus-native` (Mandrel 25) |
| --- | ---: | ---: | ---: |
| Container image size | 451 MB | 558 MB | **281 MB** |
| App startup time | 178 ms | 1,081 ms | **18 ms** |
| Idle RAM (cgroup RSS) | 48.0 MiB | 137.2 MiB | **10.0 MiB** |
| Peak RAM at `C=128` | 53.7 MiB | 156.1 MiB | **66.2 MiB** |

`quarkus-native` cuts idle memory by 4.8x vs `python-cpython` and 13.7x vs `quarkus-jvm`, boots 9.9x faster than Python and 60.1x faster than JVM, and ships in the smallest container image (281 MB). At `C=128`, `quarkus-native` holds 66.2 MiB peak RAM while sustaining 3.4x the throughput of Python.

## Concurrency load sweep

![QuarkKeep concurrency load sweep](img/2026-12-09-quarkkeep-load-sweep.png)

| Concurrency tier | `python-cpython` (req/s) | `quarkus-jvm` (req/s) | `quarkus-native` (req/s) | Notes |
| --- | ---: | ---: | ---: | --- |
| `C=1` | 21.6 | 105.5 | **271.1** | 0 errors on all stacks |
| `C=16` | 313.2 | 327.2 | **328.1** | 0 errors on all stacks |
| `C=32` | 469.3 | **562.3** | 542.2 | Python peaks at 469.3 req/s |
| `C=64` | 380.3 | 773.2 | **857.0** | Python throughput drops; native peaks |
| `C=128` | 238.1 | 794.2 | **802.6** | Python saturates; native and JVM hold |
| `p99` at `C=128` | 494.9 ms | 147.6 ms | **141.7 ms** | Native 3.5x lower p99 than Python |

## Reproduction commands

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
