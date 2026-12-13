# QuarkKeep

QuarkKeep is a policy-gated local AI and MCP gateway paired with a reproducible side-by-side comparison of Quarkus 4 on JDK 25 LTS, Quarkus native on Mandrel 25, and Python 3.15 for local GenAI orchestration. Every tool call passes through shared YAML policy rules, model routing, and output guardrails, while all three stacks run against the same HTTP benchmark suite so correctness, memory footprint, startup latency, and concurrency are measured directly.

See the full design and fairness matrix in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), the measured 3-way benchmark report in [docs/RESULTS.md](docs/RESULTS.md), and the architecture diagram below.

![QuarkKeep Architecture](docs/img/2026-12-09-quarkkeep-architecture.png)

## Measured results (2026-12-09)

One command produced every number below: `cd bench && uv run python run_all.py`. It starts the deterministic mock LLM, then runs the three gateway containers **sequentially** under identical `2.0` CPU and `512 MiB` ceilings (`128` requests per tier, fixed-seed byte-identical mixed traffic: 50% 4 KB chat with regex guardrails, 30% 2-turn tool call with SQLite WAL write, 20% 403 prompt-injection block). All three passed `smoke-v2` 5/5 with 0 leaked policy violations, reported the identical `policy_sha256` `b143e556a9d2`, and returned 0 errors across all 1,920 load requests.

`quarkus-native` idles at **9.2 MiB** (4.8x leaner than Python, 12.0x leaner than JVM), reaches `/health` in **325 ms** from a **281 MB** image, and peaks at **762.1 req/s** with **149.2 ms** p99 at `C=128`. `python-cpython` peaks earlier at **409.0 req/s** (`C=32`) and then falls back to **256.5 req/s** with **468.0 ms** p99, while `quarkus-jvm` keeps scaling to **736.9 req/s** at **162.4 ms** p99. Native serves 3.0x Python's throughput at `C=128` while holding 65.6 MiB peak RAM. See full tables, run-to-run spread, and reproduction commands in [docs/RESULTS.md](docs/RESULTS.md).

![QuarkKeep 3-way benchmark](docs/img/quarkkeep-3way-benchmark.png)

| Metric | `python-cpython` (Py 3.15) | `quarkus-jvm` (JDK 25) | `quarkus-native` (Mandrel 25) |
| --- | ---: | ---: | ---: |
| Container image size | 451.2 MB | 558.5 MB | **280.7 MB** |
| Cold start to `/health` | 2,570 ms | 1,094 ms | **325 ms** |
| Idle RAM | 44.1 MiB | 110.1 MiB | **9.2 MiB** |
| Peak RAM at `C=128` | **52.4 MiB** | 149.3 MiB | 65.6 MiB |
| Peak throughput | 409.0 req/s at `C=32`, then drops | 736.9 req/s | **762.1 req/s** |
| Throughput at `C=128` | 256.5 req/s (saturates) | 736.9 req/s | **762.1 req/s** |
| `p99` latency at `C=128` | 468.0 ms | 162.4 ms | **149.2 ms** |
| Load errors | 0 | 0 | 0 |

## License

Apache-2.0. See [LICENSE](LICENSE).

## Repository Layout

- `contracts/`: Shared schemas first (YAML policy rules, default policy, guardrails, MCP tool-call envelope, OpenAPI 3.1 contract, and metric report schema).
- `setup-quarkus/`: Quarkus `4.0.1` gateway on JDK 25 LTS (`release=25`) with virtual threads, Jakarta REST 4.0, `quarkus-langchain4j` `2.0.0`, `quarkus-mcp-server-http` `2.1.0`, `quarkus-jdbc-sqlite4j` WAL audit log, and a Mandrel 25 native profile (`Dockerfile.native`).
- `setup-python/`: Python `3.15` (`3.15.3` via `uv`) baseline with FastAPI `0.165.2`, Pydantic v2 `2.14.4`, LangGraph `1.2.25`, `langchain-openai` `1.8.8`, `mcp` SDK `2.3.0`, and stdlib `sqlite3`.
- `bench/`: Stack-neutral HTTP benchmark runner (`--mode policy`, `--mode benchmark`, `--mode load`), the containerized deterministic `mock_llm.py`, and [bench/run_all.py](bench/run_all.py), the one-command 3-way orchestrator.
- `docs/`: Architecture specification ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)), measured results ([docs/RESULTS.md](docs/RESULTS.md)), and charts under `docs/img/`.
- `tools/`: Reproducible visual generators ([tools/make_architecture_diagram.py](tools/make_architecture_diagram.py), [tools/make_benchmark_chart.py](tools/make_benchmark_chart.py), [tools/make_guardrail_animation.py](tools/make_guardrail_animation.py)).
- `docker-compose.yml`: All three container targets with identical environment variables, read-only `/app/contracts` mount, `/data` SQLite WAL volume, uid/gid `10001`, and `2.0` CPU / `512m` ceilings.

## Running in Containers

| Target | Build / runtime image | Host port | Compose profile |
| --- | --- | --- | --- |
| `quarkkeep-quarkus` | `maven:3.9-eclipse-temurin-25` / `eclipse-temurin:25-jre-noble` | `8081` | default |
| `quarkkeep-python` | `uv` + `python:3.15-slim` (Debian 13) | `8082` | default |
| `quarkkeep-quarkus-native` | `ubi9-quarkus-mandrel-builder-image:jdk-25` / `ubi9/ubi-minimal` | `8083` | `native` |

Shared environment variables: `QUARKKEEP_POLICY_PATH`, `QUARKKEEP_GUARDRAILS_PATH`, `QUARKKEEP_AUDIT_DB`, `QUARKKEEP_MODEL_BASE_URL` (default `http://host.docker.internal:8080/v1`), `QUARKKEEP_MODEL_NAME`, `QUARKKEEP_MODEL_API_KEY`, and `QUARKKEEP_OTEL_ENABLED` (`false` in all images for comparable overhead).

```console
# Build and start JVM and Python baselines
docker compose build
docker compose up -d
curl -s http://127.0.0.1:8081/health
curl -s http://127.0.0.1:8082/health

# Build and start the Mandrel 25 native image
docker compose --profile native build quarkkeep-quarkus-native
docker compose --profile native up -d quarkkeep-quarkus-native
curl -s http://127.0.0.1:8083/health

# Teardown (add -v to drop SQLite audit volumes)
docker compose down
```

Policy parity and `--mode load` sweep commands are documented in [docs/RESULTS.md](docs/RESULTS.md#reproduction-commands).

## One-command 3-way benchmark

[bench/run_all.py](bench/run_all.py) is the whole comparison as one reproducible command. It creates the isolated Docker network `quarkkeep-m4-bench-net`, starts the deterministic mock LLM (`python:3.15-slim` serving `bench/mock_llm.py`), then runs the three gateway targets **one at a time** so no target ever competes with another for CPU, memory, or page cache, and removes every container, volume, and network it created in a `finally` block.

```console
cd bench
uv run python run_all.py                                  # reuse the images already built
uv run python run_all.py --build                          # rebuild all three images first
uv run python run_all.py --concurrencies 1,16,32,64 --requests-per-tier 256 --workload mixed
```

Per target the run captures the image size from `docker image inspect`, the cold start to `/health`, idle memory from `docker stats --no-stream`, the `smoke-v2` correctness suite, and the full concurrency sweep, then stops and removes the container before the next target starts. Every target gets the same `--cpus 2.0` and `--memory 512m` ceilings, the same read-only `contracts/` mount, a fresh `/data` volume for the SQLite WAL audit log, and `QUARKKEEP_MODEL_BASE_URL=http://qk-m4-mock:18080/v1`. The `policy_sha256` reported by all three `/health` endpoints is compared before any traffic is sent, so a run that silently mixed policy files fails loudly instead of producing uncomparable numbers.

The full report lands in `bench/results/summary.json` next to one JSON file per target and mode, and the run prints a Markdown summary table to stdout. Render the published chart from that report:

```console
uv run --with matplotlib python3 tools/make_benchmark_chart.py
```

## Milestones

- **Milestone 1, shared contracts and policy engine**: done. YAML policy rules, guardrails, the MCP tool-call envelope, the OpenAPI 3.1 contract, cross-stack test vectors, and the SQLite WAL audit log, implemented identically in both stacks.
- **Milestone 2, guardrails and containerized benchmarks**: done. Input and output guardrail engine with a bounded retry loop, the `smoke-v2` multi-turn suite, the deterministic mock LLM, the `--mode load` concurrency sweep, and all three gateway images.
- **Milestone 3, approvals, sandbox, and router**: done. The `require_approval` human-in-the-loop flow with `/v1/approvals`, the sandboxed workspace tool executor, and the model alias router, each with end-to-end tests in both stacks.
- **Milestone 4, reproducible benchmark launch**: done. `bench/run_all.py` runs the entire 3-way comparison from one command and `tools/make_benchmark_chart.py` renders the published chart from its report.

## Why the name

- **Quark**: the Quarkus identity and the smallest unit of matter, reflecting minimal footprint (one native binary, 9.2 MiB idle RAM, no cloud).
- **Keep**: the inner stronghold of a castle, mirroring a hardened hold between local agents and local models where every tool call is verified against policy first.
- Chosen after a collision check on 2026-12-08 with zero matches on GitHub or PyPI.

## License

TBD.
