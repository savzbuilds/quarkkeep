# QuarkKeep

QuarkKeep is a policy-gated local AI and MCP gateway paired with a reproducible side-by-side comparison of Quarkus 4 on JDK 25 LTS and Python 3.15 for local GenAI orchestration. Every tool call passes through explicit YAML policy rules, model routing, and output guardrails, while both stacks run against the same HTTP benchmark suite so trade-offs in correctness, memory footprint, startup latency, and concurrency are measured directly.

See the full design, version pins, sequence flow, and fairness matrix in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), and the system diagram in [docs/img/2026-12-09-quarkkeep-architecture.png](docs/img/2026-12-09-quarkkeep-architecture.png).

![QuarkKeep Architecture](docs/img/2026-12-09-quarkkeep-architecture.png)

## Repository Layout

- `contracts/`: Shared schemas first (YAML policy rules, default policy, MCP tool-call envelope, OpenAI-compatible OpenAPI 3.1 contract, and benchmark metric report schema).
- `setup-quarkus/`: Quarkus `4.0.1` gateway targeting JDK 25 LTS (`release=25`) with virtual threads, Jakarta REST 4.0, SmallRye OpenAPI, `quarkus-langchain4j` `2.0.0`, `quarkus-mcp-server-http` `2.1.0`, Micrometer plus OpenTelemetry, `quarkus-jdbc-sqlite4j` audit logging, and a Mandrel 25 GraalVM native profile.
- `setup-python/`: Python `3.15` (`3.15.3` via `uv`) baseline with FastAPI `0.165.2`, Pydantic v2 `2.14.4`, LangGraph `1.2.25`, `langchain-openai` `1.8.8`, official `mcp` SDK `2.3.0`, OpenTelemetry Python `1.46.1`, and stdlib `sqlite3`.
- `bench/`: Stack-neutral HTTP benchmark runner measuring multi-turn tool-calling pass rate, idle RSS, cold start, concurrent fan-out, and reproducible concurrency sweeps (`--mode load`).
- `docs/`: Software architecture specification ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)) and architecture diagram ([docs/img/2026-12-09-quarkkeep-architecture.png](docs/img/2026-12-09-quarkkeep-architecture.png)).
- `tools/`: Reproducible diagram generator ([tools/make_architecture_diagram.py](tools/make_architecture_diagram.py)).
- `docker-compose.yml`: Both gateway containers side by side, with an identical environment-variable interface, identical volume mounts, and identical resource ceilings. Each stack also carries its own `Dockerfile` and `.dockerignore`.

## Architecture Summary

Both gateways implement the exact same OpenAI-compatible HTTP surface (`/health`, `/v1/models`, `/v1/chat/completions`), the same Streamable HTTP MCP surface (`/mcp`), the same YAML policy engine, and the same SQLite WAL audit schema, backed by a single local `llama.cpp` server.

Benchmark runs evaluate three targets on each ecosystem's production-recommended baseline: `quarkus-native` (Mandrel 25), `quarkus-jvm` (Temurin 25 LTS), and `python-cpython` (CPython 3.15 via `uv`). Local developer machines may run newer or adjacent toolchains during editing, while benchmark runs stay pinned to these baselines.

## Running in Containers

Both gateways ship as separate, production-baseline images that share one
environment-variable interface, one volume layout, and one resource ceiling, so
the two stacks are always compared under identical conditions.

| | `quarkkeep-quarkus` | `quarkkeep-python` |
| --- | --- | --- |
| Build stage | `maven:3.9-eclipse-temurin-25` | `ghcr.io/astral-sh/uv` + `python:3.15-slim` |
| Runtime image | `eclipse-temurin:25-jre-noble` | `python:3.15-slim` (Debian 13) |
| Artifact | Quarkus fast-jar (`quarkus-run.jar`) | `uv`-managed venv served by `uvicorn` |
| Host port | `8081` | `8082` |
| Contracts | `/app/contracts` (read-only bind) | `/app/contracts` (read-only bind) |
| Audit database | `/data` (`quarkkeep-quarkus-data`) | `/data` (`quarkkeep-python-data`) |
| Runtime user | `quarkkeep` (uid/gid `10001`) | `quarkkeep` (uid/gid `10001`) |
| CPU / memory ceiling | `2.0` CPUs / `512m` | `2.0` CPUs / `512m` |

Neither image bakes in the policy contracts; both read them from the
read-only `/app/contracts` mount, so a policy edit is picked up on restart
without a rebuild.

### Shared environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `QUARKKEEP_POLICY_PATH` | `/app/contracts/default-policy.yaml` | Shared policy ruleset |
| `QUARKKEEP_GUARDRAILS_PATH` | `/app/contracts/guardrails.yaml` | Shared input/output guardrails |
| `QUARKKEEP_AUDIT_DB` | `/data/audit.db` | SQLite WAL audit log |
| `QUARKKEEP_MODEL_BASE_URL` | `http://host.docker.internal:8080/v1` | OpenAI-compatible upstream |
| `QUARKKEEP_MODEL_NAME` | `local-default` | Upstream model id |
| `QUARKKEEP_MODEL_API_KEY` | `local-llama-cpp` | Upstream API key |
| `QUARKKEEP_OTEL_ENABLED` | `false` | Telemetry exporter (off: no local collector) |

The Quarkus image additionally sets `QUARKUS_HTTP_HOST=0.0.0.0` and
`QUARKUS_HTTP_PORT=8080`. Both containers map `host.docker.internal` to the
Docker host gateway, so a `llama.cpp` server or `bench/mock_llm.py` running on
the host is reachable at the default base URL.

`QUARKKEEP_OTEL_ENABLED` is baked in at build time for Quarkus, because
`quarkus.otel.enabled` is resolved during augmentation rather than at runtime.
The Python baseline wires no exporter at all, so both stacks run with telemetry
off and comparable overhead.

### Build

```console
docker compose build
```

### Run

```console
docker compose up -d
docker compose ps                                # both services reach "healthy"
curl -s http://127.0.0.1:8081/health             # quarkkeep-quarkus
curl -s http://127.0.0.1:8082/health             # quarkkeep-python
```

Point the whole stack at a different upstream model backend:

```console
QUARKKEEP_MODEL_BASE_URL=http://host.docker.internal:18080/v1 docker compose up -d
```

### Native image (`quarkus-native`, `--profile native`)

The `quarkkeep-quarkus-native` service compiles the same gateway to a single
GraalVM / Mandrel 25 native executable instead of a fast-jar, so it boots in
milliseconds and idles at a fraction of the JVM's resident memory. It lives
behind the `native` Compose profile, so a plain `docker compose up` still runs
only the two baseline gateways above.

| Property | `quarkkeep-quarkus-native` |
| --- | --- |
| Build stage | `quay.io/quarkus/ubi9-quarkus-mandrel-builder-image:jdk-25` (Mandrel 25) |
| Runtime image | `registry.access.redhat.com/ubi9/ubi-minimal` (glibc 2.34, matches the builder) |
| Artifact | Single native executable at `/app/quarkkeep-runner` |
| Host port | `8083` (override with `QUARKKEEP_QUARKUS_NATIVE_PORT`) |
| Profile | `native` |

Build and run it on its own:

```console
docker compose --profile native build quarkkeep-quarkus-native
docker compose --profile native up -d quarkkeep-quarkus-native
curl -s http://127.0.0.1:8083/health    # "stack":"quarkus-native"
```

Or build the image directly, without Compose:

```console
docker build -f setup-quarkus/Dockerfile.native \
  -t quarkkeep/quarkus-native-gateway:local setup-quarkus
```

Like the fast-jar image, it bakes `quarkus.otel.enabled=false` at build time and
reads the same read-only `/app/contracts` mount and dedicated `/data` SQLite WAL
audit volume, so policy edits and audit rows behave identically across all three
benchmark targets.

### Policy parity against both containers

```console
cd bench
uv run runner.py --mode policy \
  --quarkus-url http://127.0.0.1:8081 \
  --python-url http://127.0.0.1:8082 \
  --output results/policy-parity-containers.json
```

The runner replays the shared vectors against both containers, compares every
decision and the `policy_sha256` advertised on `/health`, and exits nonzero on
any mismatch.

### Milestone 2 benchmarks against each container

Start both gateways together with the containerized deterministic mock LLM on the same Docker network (avoids host-firewall issues on Linux):

```console
QUARKKEEP_MODEL_BASE_URL=http://mock-llm:18080/v1 \
  docker compose --profile bench up -d
```

(If ports `8081`/`8082` are already in use on your host, override them via `QUARKKEEP_QUARKUS_PORT` / `QUARKKEEP_PYTHON_PORT`. To benchmark against a live `llama.cpp` server on the host instead, run `docker compose up -d` with `QUARKKEEP_MODEL_BASE_URL=http://host.docker.internal:8080/v1`.)

Then benchmark each container independently, under the same ceilings:

```console
cd bench
uv run runner.py --mode benchmark --stack quarkus-jvm \
  --target-url http://127.0.0.1:8081 \
  --model-backend mock-llm --model-name local-default \
  --output results/m2-quarkus-jvm-container.json

uv run runner.py --mode benchmark --stack python-cpython \
  --target-url http://127.0.0.1:8082 \
  --model-backend mock-llm --model-name local-default \
  --output results/m2-python-cpython-container.json
```

`--spawn-cmd` launches a local process, so cold start and idle RSS are only
captured for host-run gateways. For containers, time the boot and read memory
from the cgroup instead:

```console
docker stats --no-stream \
  quarkkeep-quarkkeep-quarkus-1 quarkkeep-quarkkeep-python-1
```

### Load sweep across concurrency tiers

`--mode load` stress-tests one gateway across a ladder of concurrency tiers and
emits one structured record per tier, so the two containers can be compared
point for point:

```console
cd bench
uv run runner.py --mode load --stack quarkus-jvm \
  --target-url http://127.0.0.1:8081 \
  --model-backend mock-llm --model-name local-default \
  --concurrencies 1,16,32,64 --requests-per-tier 128 --workload mixed \
  --container-name quarkkeep-quarkkeep-quarkus-1 \
  --output results/load-quarkus-jvm-container.json

uv run runner.py --mode load --stack python-cpython \
  --target-url http://127.0.0.1:8082 \
  --model-backend mock-llm --model-name local-default \
  --concurrencies 1,16,32,64 --requests-per-tier 128 --workload mixed \
  --container-name quarkkeep-quarkkeep-python-1 \
  --output results/load-python-cpython-container.json
```

| Flag | Default | Purpose |
| --- | --- | --- |
| `--concurrencies` | `1,16,32,64` | Comma-separated concurrency tiers to sweep. |
| `--requests-per-tier` | `128` | Requests fired at each tier. |
| `--workload` | `mixed` | `chat-heavy`, `tool-audit`, or `mixed`. |
| `--container-name` | *(none)* | Container sampled with `docker stats --no-stream` before and after every tier. |

Each tier runs behind an eight-request warmup so a JVM's JIT and CPython's
pools are both hot, then fires `--requests-per-tier` requests through a single
shared `httpx.AsyncClient` limited to `max(concurrency, 128)` connections.
Reported per tier: `rps`, `p50_ms`, `p95_ms`, `p99_ms`, `max_ms`,
`error_count`, plus `container_mem_after` / `container_cpu_after` when a
container name is given. The runner exits nonzero if any request deviates from
the outcome its workload expects.

Workloads:

- **`chat-heavy`** — a deterministic ~4 KB clean-prose prompt per turn, so the
  input guardrail scans a full prompt body with all five patterns, the mock LLM
  answers with a ~500-character paragraph, and the output guardrail scans
  realistic output text with all six patterns.
- **`tool-audit`** — a prompt referencing `/workspace/README.md`, which drives
  the two-turn tool-call loop: `PolicyEngine` evaluation, a SQLite WAL audit
  write, and an output-guardrail scan of the final answer.
- **`mixed`** — the two above plus prompt-injection turns at 50% / 30% / 20%,
  interleaved with a fixed seed. Injection turns are rejected with HTTP 403 by
  the input guardrail, which is the expected outcome and counts as a success.

Because the request sequence is generated from fixed prompts and a fixed seed,
both gateways are driven with byte-identical traffic, and re-running a sweep
reproduces the same sequence.

### Teardown

```console
docker compose down                              # keep the audit volumes
docker compose down -v                           # also drop the SQLite audit databases
```

## Milestone 1 Status

- **Policy engine**: Shared YAML loader, `contracts/policy-rules.schema.yaml` validator, tool glob matching, argument predicates (`equals`, `prefix`, `regex`, `not_prefix`, `max_length`), per-rule rate limits, explicit-deny precedence, `default_action` fallback, fail-closed handling, and `policy_sha256` exposed on `GET /health` in both stacks.
- **Proxy endpoint**: `POST /v1/tool-calls` accepting `contracts/mcp-tool-call.schema.yaml` in both `setup-quarkus` (virtual threads) and `setup-python` (FastAPI and Pydantic v2), forwarding `allow` outcomes through an OpenAI-compatible client configured via `QUARKKEEP_MODEL_BASE_URL` (default `http://localhost:8080/v1`).
- **Audit log**: Every policy decision persisted into SQLite in WAL mode using the shared `tool_audit_log` DDL in both stacks.
- **Shared test vectors**: 20 cross-stack test vectors in [contracts/test-vectors/policy-cases.yaml](contracts/test-vectors/policy-cases.yaml) consumed by both `quarkus-junit5` and `pytest`.
- **Bench policy mode**: `bench/runner.py --mode policy` sends the shared vectors to both HTTP gateways, verifies matching decisions and `policy_sha256` hashes, and exits nonzero on any mismatch.

## Roadmap

- **Week 1**: Proxy, shared YAML policy engine, and SQLite audit log in both stacks.
- **Week 2**: Input/output guardrails, bounded retry loop, and multi-turn benchmark suite.
- **Week 3**: Local `llama.cpp` model router and `require_approval` flow.
- **Week 4**: Reproducible one-command benchmark launch and published fairness results.

## Why the name

- **Quark**: the Quarkus identity, and the smallest unit of matter. The project is about minimal footprint: one native binary, small idle RAM, no cloud.
- **Keep**: the inner stronghold of a castle, the most fortified room. The gateway is exactly that: a hardened hold between local agents and local models where every tool call is checked against policy before it passes.
- Together: a small, hardened stronghold for local AI, built on Quarkus.
- The name was chosen after a collision check on 2026-12-08: ironmcp, quarkgate, loomgate, mcpwarden, and leashgate were all taken on GitHub or PyPI. quarkkeep had zero matches.

## License

TBD.
