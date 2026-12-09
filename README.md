# QuarkKeep

QuarkKeep is a policy-gated local AI and MCP gateway paired with a reproducible side-by-side comparison of Quarkus 4 on JDK 25 LTS and Python 3.15 for local GenAI orchestration. Every tool call passes through explicit YAML policy rules, model routing, and output guardrails, while both stacks run against the same HTTP benchmark suite so trade-offs in correctness, memory footprint, startup latency, and concurrency are measured directly.

See the full design, version pins, sequence flow, and fairness matrix in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), and the system diagram in [docs/img/2026-12-09-quarkkeep-architecture.png](docs/img/2026-12-09-quarkkeep-architecture.png).

![QuarkKeep Architecture](docs/img/2026-12-09-quarkkeep-architecture.png)

## Repository Layout

- `contracts/`: Shared schemas first (YAML policy rules, default policy, MCP tool-call envelope, OpenAI-compatible OpenAPI 3.1 contract, and benchmark metric report schema).
- `setup-quarkus/`: Quarkus `4.0.1` gateway targeting JDK 25 LTS (`release=25`) with virtual threads, Jakarta REST 4.0, SmallRye OpenAPI, `quarkus-langchain4j` `2.0.0`, `quarkus-mcp-server-http` `2.1.0`, Micrometer plus OpenTelemetry, `quarkus-jdbc-sqlite4j` audit logging, and a Mandrel 25 GraalVM native profile.
- `setup-python/`: Python `3.15` (`3.15.3` via `uv`) baseline with FastAPI `0.165.2`, Pydantic v2 `2.14.4`, LangGraph `1.2.25`, `langchain-openai` `1.8.8`, official `mcp` SDK `2.3.0`, OpenTelemetry Python `1.46.1`, and stdlib `sqlite3`.
- `bench/`: Stack-neutral HTTP benchmark runner measuring multi-turn tool-calling pass rate, idle RSS, cold start, and concurrent fan-out.
- `docs/`: Software architecture specification ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)) and architecture diagram ([docs/img/2026-12-09-quarkkeep-architecture.png](docs/img/2026-12-09-quarkkeep-architecture.png)).
- `tools/`: Reproducible diagram generator ([tools/make_architecture_diagram.py](tools/make_architecture_diagram.py)).

## Architecture Summary

Both gateways implement the exact same OpenAI-compatible HTTP surface (`/health`, `/v1/models`, `/v1/chat/completions`), the same Streamable HTTP MCP surface (`/mcp`), the same YAML policy engine, and the same SQLite WAL audit schema, backed by a single local `llama.cpp` server.

Benchmark runs evaluate three targets on each ecosystem's production-recommended baseline: `quarkus-native` (Mandrel 25), `quarkus-jvm` (Temurin 25 LTS), and `python-cpython` (CPython 3.15 via `uv`). Local developer machines may run newer or adjacent toolchains during editing, while benchmark runs stay pinned to these baselines.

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
