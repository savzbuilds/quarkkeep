# QuarkKeep

QuarkKeep is a policy-gated local AI and MCP gateway paired with a reproducible side-by-side comparison of Quarkus 4 on JDK 25 LTS, Quarkus native on Mandrel 25, and Python 3.15 for local GenAI orchestration. Every tool call passes through shared YAML policy rules, model routing, and output guardrails, while all three stacks run against the same HTTP benchmark suite so correctness, memory footprint, startup latency, and concurrency are measured directly.

See the full design and fairness matrix in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), the measured 3-way benchmark report in [docs/RESULTS.md](docs/RESULTS.md), and the architecture diagram below.

![QuarkKeep Architecture](docs/img/2026-12-09-quarkkeep-architecture.png)

## Measured results (2026-12-09)

All three containerized gateways were measured sequentially under identical `2.0` CPU and `512 MiB` ceilings (`128` requests per tier, fixed-seed byte-identical mixed traffic: 50% 4 KB chat with regex guardrails, 30% 2-turn tool call with SQLite WAL write, 20% 403 prompt-injection block; commits `be42cea` and `f9e3e53`). All three passed `smoke-v2` 5/5 with 0 leaked policy violations, identical `policy_sha256` `b143e556a9d2`, and 0 errors across every tier.

`quarkus-native` idles at **10.0 MiB** (4.8x leaner than Python, 13.7x leaner than JVM), boots in **18 ms** in a **281 MB** image, peaks at **857.0 req/s** at `C=64`, and holds **802.6 req/s** at `C=128` with **141.7 ms** p99 vs Python at **238.1 req/s** and **494.9 ms** p99. See full tables and reproduction commands in [docs/RESULTS.md](docs/RESULTS.md).

![QuarkKeep 3-way container footprint](docs/img/2026-12-09-quarkkeep-footprint.png)

![QuarkKeep concurrency load sweep](docs/img/2026-12-09-quarkkeep-load-sweep.png)

| Metric | `python-cpython` (Py 3.15) | `quarkus-jvm` (JDK 25) | `quarkus-native` (Mandrel 25) |
| --- | ---: | ---: | ---: |
| Container image size | 451 MB | 558 MB | **281 MB** |
| App startup time | 178 ms | 1,081 ms | **18 ms** |
| Idle RAM | 48.0 MiB | 137.2 MiB | **10.0 MiB** |
| Peak RAM at `C=128` | 53.7 MiB | 156.1 MiB | **66.2 MiB** |
| Peak throughput (`C=64`) | 380.3 req/s (drop) | 773.2 req/s | **857.0 req/s** |
| Throughput at `C=128` | 238.1 req/s (saturate) | 794.2 req/s | **802.6 req/s** |
| `p99` latency at `C=128` | 494.9 ms | 147.6 ms | **141.7 ms** |

## Repository Layout

- `contracts/`: Shared schemas first (YAML policy rules, default policy, guardrails, MCP tool-call envelope, OpenAPI 3.1 contract, and metric report schema).
- `setup-quarkus/`: Quarkus `4.0.1` gateway on JDK 25 LTS (`release=25`) with virtual threads, Jakarta REST 4.0, `quarkus-langchain4j` `2.0.0`, `quarkus-mcp-server-http` `2.1.0`, `quarkus-jdbc-sqlite4j` WAL audit log, and a Mandrel 25 native profile (`Dockerfile.native`).
- `setup-python/`: Python `3.15` (`3.15.3` via `uv`) baseline with FastAPI `0.165.2`, Pydantic v2 `2.14.4`, LangGraph `1.2.25`, `langchain-openai` `1.8.8`, `mcp` SDK `2.3.0`, and stdlib `sqlite3`.
- `bench/`: Stack-neutral HTTP benchmark runner (`--mode policy`, `--mode benchmark`, `--mode load`) plus containerized `mock_llm.py`.
- `docs/`: Architecture specification ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)), measured results ([docs/RESULTS.md](docs/RESULTS.md)), and charts under `docs/img/`.
- `tools/`: Reproducible diagram generator ([tools/make_architecture_diagram.py](tools/make_architecture_diagram.py)).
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

## Roadmap

- **Week 1**: Proxy, shared YAML policy engine, 20 cross-stack test vectors, and SQLite WAL audit log.
- **Week 2**: Input/output guardrails, bounded retry loop, and containerized 3-way concurrency benchmarks.
- **Week 3**: Local `llama.cpp` model router and `require_approval` flow.
- **Week 4**: Reproducible one-command benchmark launch and published fairness results.

## Why the name

- **Quark**: the Quarkus identity and the smallest unit of matter, reflecting minimal footprint (one native binary, 10.0 MiB idle RAM, no cloud).
- **Keep**: the inner stronghold of a castle, mirroring a hardened hold between local agents and local models where every tool call is verified against policy first.
- Chosen after a collision check on 2026-12-08 with zero matches on GitHub or PyPI.

## License

TBD.
