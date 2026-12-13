# Contributing

## Ground Rules

1. Contracts first. Any behavior change starts in `contracts/` (policy rules, guardrails,
   MCP tool-call envelope, OpenAPI, approvals, benchmark metrics). Both stacks must
   implement the same contract, and `policy_sha256` must stay identical across stacks.
2. Parity is the test. Every feature lands in `setup-python` and `setup-quarkus` with an
   end-to-end test on each side.
3. Reproducibility beats speed claims. Benchmark numbers come from
   `cd bench && uv run python run_all.py` only. Do not hand-edit `bench/results/`.

## Local Setup

- Python side: `cd setup-python && uv sync && uv run pytest -q` (Python 3.15).
- Quarkus side: `cd setup-quarkus && mvn test` (JDK 25, `maven.compiler.release=25`).
- Containers: `docker compose up` uses identical ceilings (2.0 CPU, 512 MiB) for all three
  targets.

## Pull Requests

- One milestone per branch, named `feat/m<N>-<slug>`.
- Both test suites green before merge. CI runs them on every push.
- Docs and charts update in the same PR when behavior or results change.