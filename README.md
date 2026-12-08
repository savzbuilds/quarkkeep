# QuarkKeep

QuarkKeep is a policy-gated local AI and MCP gateway paired with a reproducible side-by-side comparison of Quarkus 4 and Python 3.14 for local GenAI orchestration. Every tool call passes through explicit YAML policy rules, model routing, and output guardrails, while both stacks run against the same HTTP benchmark suite so trade-offs in correctness, memory footprint, startup latency, and concurrency are measured directly.

See the full design, version pins, sequence flow, and fairness matrix in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Repository Layout

- `contracts/`: Shared schemas first (YAML policy rules, default policy, MCP tool-call envelope, OpenAI-compatible OpenAPI 3.1 contract, and benchmark metric report schema).
- `setup-quarkus/`: Quarkus `4.0.1` gateway on OpenJDK Temurin `27.0.1` with virtual threads, Jakarta REST 4.0, SmallRye OpenAPI, `quarkus-langchain4j` `2.0.0`, `quarkus-mcp-server-http` `2.1.0`, Micrometer plus OpenTelemetry, `quarkus-jdbc-sqlite4j` audit logging, and a Mandrel 25 GraalVM native profile.
- `setup-python/`: Python `3.14` (`3.14.10`) baseline with FastAPI `0.165.2`, Pydantic v2 `2.14.4`, LangGraph `1.2.25`, `langchain-openai` `1.8.8`, official `mcp` SDK `2.3.0`, OpenTelemetry Python `1.46.1`, stdlib `sqlite3`, and `uv`.
- `bench/`: Stack-neutral HTTP benchmark runner measuring multi-turn tool-calling pass rate, idle RSS, cold start, and concurrent fan-out.
- `docs/`: Software architecture specification ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)).

## Architecture Summary

Both gateways implement the exact same OpenAI-compatible HTTP surface (`/health`, `/v1/models`, `/v1/chat/completions`), the same Streamable HTTP MCP surface (`/mcp`), the same YAML policy engine, and the same SQLite WAL audit schema, backed by a single local `llama.cpp` server.

Benchmark runs evaluate three targets under identical conditions: `quarkus-native`, `quarkus-jvm`, and `python-cpython`.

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
