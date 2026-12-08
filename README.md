# QuarkKeep

QuarkKeep is a policy-gated local AI and MCP gateway paired with a reproducible side-by-side comparison of Quarkus and Python for local GenAI orchestration. Every tool call passes through explicit policy rules, model routing, and output guardrails, while both stacks run against the same benchmark suite so trade-offs in correctness, memory footprint, startup latency, and concurrency are measured directly.

## Two setups, one benchmark

Planned repository structure (TBD):

- `setup-quarkus`: Quarkus 4 native gateway with a policy gate, model router, output guardrails, and dashboard.
- `setup-python`: Python baseline orchestrator running the same agent loop, the same policy rules, and the same tool set.
- `bench`: Shared benchmark runner measuring tool-calling pass rate over multi-turn suites, idle RSS, cold start, and concurrent fan-out.

## Status: TBD

This repository currently holds the initial plan scaffold only. Upcoming decisions and work items:

- Choose the policy rule schema (TBD).
- Pick benchmark models and quantizations (TBD).
- Define the metric suite (TBD).
- Wire `quarkus-mcp-server` with `langchain4j` guardrails (TBD).
- Wire the Python baseline with the most popular frameworks (TBD).
- Decide the SQLite audit log schema (TBD).
- Decide native binary targets (`linux-amd64` and `linux-arm64`) (TBD).

## Roadmap

Placeholder milestones (TBD):

- **Week 1**: Proxy and policy engine.
- **Week 2**: Guardrails and retry loop.
- **Week 3**: Model router and human approval.
- **Week 4**: One-command launch.

## Why the name

- **Quark**: the Quarkus identity, and the smallest unit of matter. The project is about minimal footprint: one native binary, small idle RAM, no cloud.
- **Keep**: the inner stronghold of a castle, the most fortified room. The gateway is exactly that: a hardened hold between local agents and local models where every tool call is checked against policy before it passes.
- Together: a small, hardened stronghold for local AI, built on Quarkus.
- The name was chosen after a collision check on 2026-12-08: ironmcp, quarkgate, loomgate, mcpwarden, and leashgate were all taken on GitHub or PyPI. quarkkeep had zero matches.

## License

TBD.
