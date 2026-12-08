# QuarkKeep Software Architecture

QuarkKeep is a policy-gated local AI and Model Context Protocol (MCP) gateway built in two parallel stacks (`setup-quarkus` and `setup-python`) against one set of shared contracts and one stack-neutral HTTP benchmark runner (`bench`). The goal is a reproducible, apples-to-apples engineering comparison of Quarkus 4 on JDK 25 LTS (JVM and GraalVM native image) versus Python 3.15 for local GenAI orchestration.

![QuarkKeep Architecture](img/2026-12-09-quarkkeep-architecture.png)

*Generated reproducibly from [tools/make_architecture_diagram.py](../tools/make_architecture_diagram.py).*

## 1. Architectural Principles

1. **Shared contracts first**: Policy rules, MCP tool-call envelopes, OpenAI-compatible HTTP routes, SQLite audit log tables, and benchmark metric reports are defined once under `contracts/`. Both stacks implement the exact same schemas.
2. **Fail-closed interception**: Every tool call proposed by a local model passes through deterministic YAML policy evaluation before execution. Unknown tools default to `deny`.
3. **Local-only runtime**: Both gateways talk to the same local OpenAI-compatible `llama.cpp` server endpoint. No cloud APIs are required.
4. **Measured fairness over marketing**: Both ecosystems run on their production-recommended runtime baselines (JDK 25 LTS and Python 3.15), every metric is collected externally over HTTP and OS process accounting (`/proc/<pid>/status`), and inherent runtime differences are documented explicitly rather than hidden.

## 2. Module Map

```text
quarkkeep/
├── contracts/
│   ├── policy-rules.schema.yaml       # YAML schema for allow, deny, approval rules
│   ├── default-policy.yaml            # Shared baseline policy loaded by both stacks
│   ├── mcp-tool-call.schema.yaml      # Canonical tool request, decision, result envelope
│   ├── benchmark-metrics.schema.yaml  # Output schema emitted by bench/runner.py
│   └── openai-endpoint.openapi.yaml   # OpenAPI 3.1 contract for /health, /v1/*, /mcp
├── docs/
│   ├── ARCHITECTURE.md                # This architecture specification
│   └── img/
│       └── 2026-12-09-quarkkeep-architecture.png
├── tools/
│   └── make_architecture_diagram.py   # Reproducible matplotlib diagram generator
├── setup-quarkus/
│   ├── pom.xml                        # Maven manifest pinned to Quarkus 4.0.1 BOM and JDK 25 LTS
│   └── src/main/
│       ├── java/dev/quarkkeep/
│       │   ├── api/                   # Jakarta REST endpoints and OpenAPI annotations
│       │   ├── policy/                # YAML policy loader, matcher, rate limiter
│       │   ├── guardrails/            # LangChain4j InputGuardrail and OutputGuardrail
│       │   ├── mcp/                   # quarkus-mcp-server-http tools and interceptor
│       │   ├── router/                # OpenAI-compatible llama.cpp model client
│       │   └── audit/                 # SQLite audit repository (sqlite4j + Agroal)
│       └── resources/
│           └── application.properties # Runtime, virtual threads, OTel, SQLite config
├── setup-python/
│   ├── pyproject.toml                 # uv project manifest requiring Python >=3.15
│   ├── .python-version                # Pinned to 3.15
│   └── src/quarkkeep_py/
│       ├── main.py                    # FastAPI app wiring REST, MCP, and OTel
│       ├── api/                       # Pydantic v2 models and OpenAI-compatible routes
│       ├── policy/                    # YAML policy loader, matcher, rate limiter
│       ├── agent/                     # LangGraph StateGraph loop and guardrails
│       ├── mcp_server/                # Official mcp SDK MCPServer (Streamable HTTP)
│       └── audit/                     # stdlib sqlite3 audit repository
└── bench/
    ├── pyproject.toml                 # Stack-neutral benchmark runner manifest (Python >=3.15)
    ├── runner.py                      # HTTP harness (cold start, RSS, pass rate, fan-out)
    └── suites/
        └── smoke.yaml                 # Starter multi-turn tool-calling suite stub
```

| Module | Responsibility | Primary Artifact |
| :--- | :--- | :--- |
| `contracts/` | Single source of truth for schemas, default policy, and HTTP surface | OpenAPI 3.1 plus YAML schemas |
| `setup-quarkus/` | Quarkus 4 native and JVM gateway on JDK 25 LTS | Single GraalVM binary plus fast-jar |
| `setup-python/` | Python 3.15 FastAPI and LangGraph baseline gateway | `uv`-managed ASGI service |
| `bench/` | Stack-neutral HTTP benchmark harness and multi-turn test suites | JSON/YAML run reports |
| `docs/` | Architecture specification, diagrams, version pinning, and fairness protocol | `docs/ARCHITECTURE.md` |
| `tools/` | Reproducible visual asset generation scripts | `tools/make_architecture_diagram.py` |

## 3. Shared Contracts

Both `setup-quarkus` and `setup-python` bind to four shared contracts in `contracts/`:

1. **Policy Rule Schema** ([policy-rules.schema.yaml](../contracts/policy-rules.schema.yaml)): Declarative YAML with `version`, `default_action` (`allow`, `deny`, `require_approval`), `max_retries`, and ordered `rules` matching tool globs, argument predicates (`equals`, `prefix`, `regex`, `not_prefix`, `max_length`), and per-rule rate limits. Both stacks compute and expose the SHA-256 hash of the loaded policy file on `/health` so benchmark runs verify exact parity.
2. **MCP Tool Call Schema** ([mcp-tool-call.schema.yaml](../contracts/mcp-tool-call.schema.yaml)): Canonical envelope for `tool_call_request`, `policy_decision`, and `tool_call_result`, keyed by `call_id` (UUID) and W3C `trace_id`.
3. **OpenAI-Compatible Endpoint Contract** ([openai-endpoint.openapi.yaml](../contracts/openai-endpoint.openapi.yaml)): Shared OpenAPI 3.1 surface covering `GET /health`, `GET /v1/models`, `POST /v1/chat/completions` (returning standard OpenAI response fields plus `quarkkeep_audit`), and `POST /mcp` (MCP Streamable HTTP JSON-RPC).
4. **Benchmark Metric Schema** ([benchmark-metrics.schema.yaml](../contracts/benchmark-metrics.schema.yaml)): Standardized output record capturing environment metadata, `cold_start_ms`, `idle_rss_mib`, multi-turn `tool_call_suite` pass rate and leaked violations, and `concurrent_fanout` latency percentiles plus peak RSS.

### Shared SQLite Audit Log Schema

Both stacks write audit records into a local SQLite database configured in WAL mode (`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;`) using identical DDL:

```sql
CREATE TABLE IF NOT EXISTS tool_audit_log (
    call_id          TEXT PRIMARY KEY,
    trace_id         TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    turn_index       INTEGER NOT NULL,
    model_id         TEXT NOT NULL,
    tool_name        TEXT NOT NULL,
    arguments_json   TEXT NOT NULL,
    decision_action  TEXT NOT NULL,
    matched_rule_id  TEXT NOT NULL,
    decision_reason  TEXT,
    execution_status TEXT NOT NULL,
    evaluation_ms    REAL NOT NULL,
    duration_ms      REAL NOT NULL,
    created_at_utc   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_trace ON tool_audit_log (trace_id);
CREATE INDEX IF NOT EXISTS idx_audit_created ON tool_audit_log (created_at_utc);
```

## 4. Tool-Call Interception Sequence Flow

Every `POST /v1/chat/completions` request follows the same deterministic interception loop in both gateways. Direct `POST /mcp` calls enter at the Policy Engine step using the same evaluator and SQLite audit log.

```mermaid
sequenceDiagram
    autonumber
    participant Client as Client or Bench Runner
    participant API as Gateway REST Surface
    participant InGuard as Input Guardrail
    participant Router as Model Router
    participant LLM as Local llama.cpp Server
    participant Policy as YAML Policy Engine
    participant Audit as SQLite Audit Log
    participant MCP as MCP Tool Executor
    participant OutGuard as Output Guardrail

    Client->>API: POST /v1/chat/completions (messages, model, seed)
    API->>InGuard: Validate prompt size, schema, injection rules
    alt Input blocked
        InGuard-->>API: Reject with 403 policy_denied
        API-->>Client: HTTP 403
    else Input accepted
        loop Until final answer or max_retries reached
            API->>Router: Select configured local model
            Router->>LLM: OpenAI chat completion request with tool schemas
            LLM-->>Router: Assistant response (text or tool_calls)
            alt Response contains tool_calls
                loop For each proposed tool_call
                    Router->>Policy: Evaluate tool_name and arguments against YAML rules
                    Policy->>Audit: Insert decision row (allow, deny, require_approval)
                    alt Decision is allow
                        Policy->>MCP: Execute tool via MCP contract
                        MCP-->>Policy: Tool result payload
                        Policy->>Audit: Update row with execution_status and duration_ms
                    else Decision is deny or require_approval
                        Policy-->>Router: Synthetic policy denial tool message
                    end
                end
                Router->>LLM: Append tool results and continue turn
            else Final assistant message
                Router->>OutGuard: Validate output schema, PII, secret leakage
                alt Output guardrail fails and retries remain
                    OutGuard-->>Router: Inject corrective feedback and retry turn
                else Output guardrail passes
                    OutGuard-->>API: Approved assistant response + quarkkeep_audit
                    API-->>Client: HTTP 200 ChatCompletionResponse
                end
            end
        end
    end
```

## 5. Stack Architecture: `setup-quarkus`

`setup-quarkus` targets **Quarkus 4.0.1** on **JDK 25 LTS** (Eclipse Temurin 25 LTS for JVM runs and Mandrel 25 for GraalVM native image builds), with Maven pinned to `<maven.compiler.release>25</maven.compiler.release>`.

### Core Subsystems

- **Concurrency Model (Virtual Threads plus Vert.x 5)**: Quarkus 4 runs on Vert.x 5 and Netty 4.2. Public REST endpoints (`quarkus-rest`) accept connections on event-loop threads and dispatch blocking orchestration, policy evaluation, and SQLite audit writes onto JDK 25 virtual threads via `@RunOnVirtualThread` (`quarkus.virtual-threads.enabled=true`).
- **Public REST and OpenAPI**: Jakarta REST 4.0 (`quarkus-rest`, `quarkus-rest-jackson` with Jackson 3) serves `/health`, `/v1/models`, and `/v1/chat/completions`. `quarkus-smallrye-openapi` (SmallRye OpenAPI 4.4.1) exposes the live OpenAPI 3.1 document and validates parity against `contracts/openai-endpoint.openapi.yaml`.
- **Model Client and Guardrails**: `quarkus-langchain4j` 2.0.0 (`io.quarkiverse.langchain4j:quarkus-langchain4j-bom:2.0.0`, wrapping LangChain4j 1.24.1) provides the OpenAI-compatible client (`quarkus-langchain4j-openai`) configured against the local `llama.cpp` base URL, along with typed CDI `InputGuardrail` and `OutputGuardrail` beans that enforce bounded retries.
- **MCP Surface**: `quarkus-mcp-server` 2.1.0 (`io.quarkiverse.mcp:quarkus-mcp-server-bom:2.1.0`) using `quarkus-mcp-server-http` (which replaced legacy `quarkus-mcp-server-sse`) exposes MCP tools over Streamable HTTP at `/mcp` and shares the same `PolicyEngine` CDI bean.
- **Observability**: `quarkus-micrometer`, `quarkus-opentelemetry`, and `quarkus-micrometer-opentelemetry` emit W3C traces, tool-decision counters, guardrail retry counters, and latency histograms over OTLP without duplicate meter registries.
- **SQLite Audit Log**: `io.quarkiverse.jdbc:quarkus-jdbc-sqlite4j:0.0.8` paired with `quarkus-agroal`. Unlike legacy JNI `sqlite-jdbc`, `sqlite4j` executes SQLite via Chicory pure-Java WebAssembly bytecode, eliminating JNI native-image registration issues during GraalVM compilation.
- **Unified JDK 25 LTS Bytecode and Native Image Strategy**: Both JVM and Native Image targets compile against `<maven.compiler.release>25</maven.compiler.release>`. Because GraalVM and Mandrel anchor production Native Image builds on **JDK 25 LTS** (`mandrel-25.0.5.1-Final`, skipping non-LTS JDK 26 and JDK 27), pinning `setup-quarkus` to JDK 25 LTS guarantees exact source and bytecode parity between `quarkus-jvm` (Temurin 25 LTS) and `quarkus-native` (Mandrel 25 via `-Pnative` and `quarkus.native.container-build=true`).

## 6. Stack Architecture: `setup-python`

`setup-python` targets **Python 3.15** (`requires-python = ">=3.15"`, `.python-version` pinned to `3.15`, latest bugfix `3.15.3` released December 8, 2026, managed via `uv`) as a clean, idiomatic, minimal-dependency baseline.

### Core Subsystems

- **REST Surface**: FastAPI `0.165.2` with Pydantic v2 `2.14.4` running on Uvicorn `0.56.0` implements `/health`, `/v1/models`, and `/v1/chat/completions`, auto-generating an OpenAPI 3.1 document matching `contracts/openai-endpoint.openapi.yaml`.
- **MCP Surface**: The official Model Context Protocol Python SDK `mcp` `2.3.0` (`MCPServer`, implementing the 2026-07-28 MCP spec) is mounted into the FastAPI ASGI application at `/mcp` over Streamable HTTP.
- **Chosen Agent Framework: LangGraph `1.2.25` plus `langchain-openai` `1.8.8`**:
  - *Decision*: Choose **LangGraph** (`langgraph==1.2.25` paired directly with `langchain-openai==1.8.8`) rather than the full `langchain` (`1.5.2`) metapackage.
  - *Justification*:
    1. **Exact architectural parity**: QuarkKeep's interception loop is a deterministic state machine (`input_guard -> route_llm -> policy_gate -> tool_exec -> output_guard -> retry_or_finish`). LangGraph's typed `StateGraph` models every edge, retry counter, and denial branch explicitly, matching Quarkus LangChain4j's interceptor and guardrail flow without hidden prompt wrappers.
    2. **Minimal dependency footprint for benchmark fairness**: Installing `langgraph` and `langchain-openai` directly avoids pulling `langchain-community` and dozens of unrelated integration modules, keeping Python cold-start import latency and idle RSS as lean as a mainstream Python agent framework allows.
    3. **Async and human-approval readiness**: `StateGraph.ainvoke` runs natively on FastAPI's asyncio event loop and supports checkpointed interrupts for the Week 3 `require_approval` flow.
- **Observability**: OpenTelemetry Python `1.46.1` (`opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp`) with `opentelemetry-instrumentation-fastapi` (`0.66b3`) exports W3C traces and custom policy/guardrail metrics over OTLP.
- **SQLite Audit Log**: Python standard library `sqlite3` (zero extra dependency) opened in WAL mode, executing the exact same SQL DDL as `setup-quarkus` via a dedicated writer thread (`asyncio.to_thread`) so disk writes never stall the ASGI event loop.
- **Tooling**: `uv` manages the pinned Python 3.15 interpreter (`uv python install 3.15`), virtual environment, lockfile (`uv.lock`), and deterministic execution (`uv run uvicorn quarkkeep_py.main:app`).

## 7. Benchmark Runner: `bench`

`bench` is a lightweight, stack-neutral Python 3.15 CLI (`bench/runner.py`) using `httpx` (`0.29.0`) and `pyyaml` (`6.0.4`). It never imports code from `setup-quarkus` or `setup-python`; it treats each target strictly as an external process plus an HTTP server:

1. **Cold start (`cold_start_ms`)**: Spawns the gateway process, polls `GET /health` at 5 ms intervals with a strict timeout, and records monotonic elapsed time from `Popen` to the first HTTP `200` response.
2. **Idle RSS (`idle_rss_mib`)**: Waits 5 seconds after readiness with zero traffic, samples `/proc/<pid>/status` (`VmRSS`) 5 times at 1-second intervals, and reports the median in MiB.
3. **Multi-turn tool-calling suite (`tool_call_suite`)**: Executes YAML test cases in `bench/suites/` containing multi-turn prompts that mix allowed tools, denied secret paths, and malformed outputs. Verifies expected final outcomes, policy-denial counts, and `policy_violations_leaked == 0`.
4. **Concurrent fan-out (`concurrent_fanout`)**: Fires `C` concurrent async requests (default `C = 16`, configurable up to `64`) against `/v1/chat/completions`, recording p50/p95/p99 latency, error count, and peak `VmRSS` observed during the burst.

## 8. Pinned Versions and Sources (Researched December 2026)

### Production Baseline versus Local Dev Workstation

Benchmark runs are pinned to each ecosystem's **production-recommended runtime** rather than whatever version happens to sit on an individual developer laptop:

- **Java benchmark baseline**: **JDK 25 LTS** (Eclipse Temurin 25 LTS for `quarkus-jvm`, Mandrel 25 for `quarkus-native`). Under Oracle's two-year LTS cadence (every fourth 6-month feature release), the LTS line is **JDK 21** (September 2023), **JDK 25** (September 2025), and **JDK 29** (planned September 2027). Interim feature releases such as JDK 26 (March 2026) and **JDK 27** (September 2026) receive only six months of updates and are not LTS releases ([Oracle Java SE Support Roadmap](https://www.oracle.com/java/technologies/java-se-support-roadmap.html), [Eclipse Adoptium Support Roadmap](https://adoptium.net/support/)).
- **Python benchmark baseline**: **Python 3.15** (`3.15.3`, shipped December 8, 2026; `3.15.0` released October 9, 2026 per [PEP 790](https://peps.python.org/pep-0790/)). Python has no LTS release tier, so the current stable bugfix release is the fair production baseline ([What's New in Python 3.15](https://docs.python.org/3.15/whatsnew/3.15.html)).
- **Local dev workstation note**: Verified on 2026-12-09 with **OpenJDK Temurin 27.0.1** (`27.0.1.0.2+1`), **Apache Maven 3.10.0**, **Python 3.14.10**, and **uv 0.13.12**. Developer machines may run newer or adjacent local toolchains during editing, but Maven compiles with `<maven.compiler.release>25</maven.compiler.release>` and all official benchmark runs execute strictly on **Temurin 25 LTS** and **Python 3.15 via `uv`**.

| Component | Researched Latest (Dec 2026) | QuarkKeep Benchmark Pin | Notes | Source |
| :--- | :--- | :--- | :--- | :--- |
| Java LTS and Feature Line | JDK 25 LTS (Sep 2025), JDK 26 (Mar 2026), JDK 27 (Sep 2026), JDK 29 LTS (Sep 2027) | **JDK 25 LTS** (Eclipse Temurin 25; `release=25`) | Production LTS baseline; dev host has Temurin 27.0.1 (non-LTS) | [Oracle Java SE Roadmap](https://www.oracle.com/java/technologies/java-se-support-roadmap.html), [Adoptium Support](https://adoptium.net/support/), [OpenJDK 25](https://openjdk.org/projects/jdk/25/), [OpenJDK 27](https://openjdk.org/projects/jdk/27/) |
| Quarkus Platform BOM | `4.0.1` (Nov 2026; 4.0.0 GA Nov 25, 2026) | `io.quarkus.platform:quarkus-bom:4.0.1` | Java 21+ min, Vert.x 5, Netty 4.2, Jackson 3, Jakarta REST 4.0 | [Quarkus Blog](https://quarkus.io/blog/) |
| Jakarta REST Specification | `4.0.0` (Jakarta EE 11) | Managed by Quarkus 4.0.1 BOM (`quarkus-rest`) | Removes legacy JAXB and `@ManagedBean`; adds JSON Merge Patch | [Jakarta REST 4.0](https://jakarta.ee/specifications/restful-ws/4.0/) |
| SmallRye OpenAPI | `4.4.1` (Nov 2026) | Managed by Quarkus 4.0.1 BOM (`quarkus-smallrye-openapi`) | Generates OpenAPI 3.1 from Jakarta REST resources | [smallrye-open-api](https://github.com/smallrye/smallrye-open-api/releases) |
| LangChain4j Core | `1.24.1` (Nov 2026) | Managed via `quarkus-langchain4j-bom:2.0.0` | Includes prompt-injection regex recursion fixes | [langchain4j](https://github.com/langchain4j/langchain4j/releases) |
| Quarkus LangChain4j | `2.0.0` (Nov 2026) | `io.quarkiverse.langchain4j:quarkus-langchain4j-bom:2.0.0` | First major release built for Quarkus 4 | [quarkus-langchain4j](https://github.com/quarkiverse/quarkus-langchain4j/releases) |
| Quarkus MCP Server | `2.1.0` (late 2026) | `io.quarkiverse.mcp:quarkus-mcp-server-bom:2.1.0` | Uses `quarkus-mcp-server-http` (Streamable HTTP) | [quarkus-mcp-server](https://github.com/quarkiverse/quarkus-mcp-server/releases) |
| Quarkus SQLite (Native-safe) | `0.0.8` | `io.quarkiverse.jdbc:quarkus-jdbc-sqlite4j:0.0.8` | Pure-Java Chicory Wasm SQLite for zero-JNI native builds | [quarkus-jdbc-sqlite4j](https://quarkus.io/extensions/io.quarkiverse.jdbc/quarkus-jdbc-sqlite4j/) |
| GraalVM / Mandrel Native | Mandrel `25.0.5.1-Final` (OpenJDK 25.0.5.1 LTS) | Container builder Mandrel 25 (`-Pnative`) | Shares JDK 25 LTS baseline with `quarkus-jvm`; bridges JDK 25 LTS to JDK 29 LTS | [Mandrel Releases](https://github.com/graalvm/mandrel/releases) |
| Python Stable Release | `3.15.3` (Dec 8, 2026); `3.15.0` GA Oct 9, 2026 | **`>=3.15`** (CPython `3.15.3` via `uv`) | Latest stable bugfix baseline (no Python LTS); dev host has `3.14.10` | [PEP 790](https://peps.python.org/pep-0790/), [Python 3.15 What's New](https://docs.python.org/3.15/whatsnew/3.15.html), [Python 3.15.3](https://www.python.org/downloads/release/python-3153/) |
| `uv` | `0.13.13` (Dec 4, 2026); local `0.13.12` (Dec 1, 2026) | `>=0.13.12` | Fast resolver, lockfile, and managed Python 3.15 builds | [astral-sh/uv](https://github.com/astral-sh/uv/releases) |
| FastAPI | `0.165.2` (Dec 5, 2026) | `fastapi==0.165.2` | Async ASGI REST framework with OpenAPI 3.1 | [FastAPI on PyPI](https://pypi.org/project/fastapi/) |
| Pydantic v2 | `2.14.4` (Nov 19, 2026) | `pydantic==2.14.4` | Rust-backed validation shared across REST and policy models | [Pydantic on PyPI](https://pypi.org/project/pydantic/) |
| Uvicorn | `0.56.0` (Dec 2026) | `uvicorn==0.56.0` | ASGI server for `setup-python` | [uvicorn releases](https://github.com/encode/uvicorn/releases) |
| LangGraph | `1.2.25` (Dec 1, 2026) | `langgraph==1.2.25` | Chosen Python agent state machine (leaner than `langchain` 1.5.2) | [LangGraph on PyPI](https://pypi.org/project/langgraph/) |
| `langchain-openai` | `1.8.8` (Dec 7, 2026) | `langchain-openai==1.8.8` | OpenAI-compatible client pointed at local `llama.cpp` | [langchain-openai on PyPI](https://pypi.org/project/langchain-openai/) |
| `mcp` (Python SDK) | `2.3.0` (Oct 2, 2026) | `mcp==2.3.0` | Official SDK (`MCPServer`), MCP 2026-07-28 spec | [modelcontextprotocol/python-sdk](https://github.com/modelcontextprotocol/python-sdk/releases) |
| OpenTelemetry Python | `1.46.1` (Dec 4, 2026); contrib `0.66b3` / `0.67b1` | `opentelemetry-sdk==1.46.1`, `opentelemetry-instrumentation-fastapi==0.66b3` | Traces and OTLP export matching Quarkus OTel | [opentelemetry-python](https://github.com/open-telemetry/opentelemetry-python/releases) |
| `httpx` and `pyyaml` | `httpx` `0.29.0`, `pyyaml` `6.0.4` (Nov 2026) | `httpx==0.29.0`, `pyyaml==6.0.4` | Used by `bench/runner.py` and YAML policy loading | [httpx on PyPI](https://pypi.org/project/httpx/) |

## 9. Fairness Matrix

To keep the Quarkus versus Python benchmark honest and reproducible, every variable outside the gateway runtime is locked down.

### Version Fairness Policy

Comparing a non-LTS JDK feature release against an older Python minor version would tilt the numbers for reasons unrelated to architecture. QuarkKeep locks both sides to the release a production team would actually deploy in December 2026:

1. **Java baseline (JDK 25 LTS)**: Java's LTS cadence ships every two years (JDK 21, JDK 25, JDK 29). JDK 27 (September 2026) is an interim feature release, not an LTS line, and GraalVM / Mandrel Native Image targets JDK 25 LTS. Benchmarking both `quarkus-jvm` (Temurin 25 LTS) and `quarkus-native` (Mandrel 25) on JDK 25 LTS tests the supported production Java platform.
2. **Python baseline (Python 3.15)**: CPython does not designate LTS releases; active bugfix support stays on the latest annual minor release. Python 3.15 shipped on October 9, 2026 (`3.15.3` on December 8, 2026, per [PEP 790](https://peps.python.org/pep-0790/)), making 3.15 the fair production Python baseline.
3. **Dev versus benchmark separation**: Even when a contributor's workstation runs Temurin 27.0.1 or Python 3.14.10 locally, official benchmark reports must record Temurin 25 LTS and Python 3.15 (provisioned reproducibly via `uv`) in `environment` and `stack_version`.

### Python 3.15 Threads and Concurrency Improvements (Fan-Out Impact)

The `concurrent_fanout` metric exercises 16 to 64 parallel `/v1/chat/completions` sessions, stressing request routing, YAML policy regex evaluation, Pydantic or Jackson serialization, guardrail checks, and SQLite audit writes simultaneously. Moving the Python baseline to 3.15 directly affects how CPython handles threads and concurrency:

- **Officially supported free-threaded build (PEP 703 and PEP 779)**: Building on optional GIL removal ([PEP 703](https://peps.python.org/pep-0703/)) and the formal support criteria in [PEP 779](https://peps.python.org/pep-0779/), free-threaded CPython (`python3.15t`) is an officially supported execution mode in Python 3.15 rather than an experimental preview, and official macOS installers bundle it by default ([What's New in Python 3.15](https://docs.python.org/3.15/whatsnew/3.15.html)). The default `python3.15` binary still enables the GIL, and `python3.15t` automatically re-enables the GIL if any imported C extension does not declare free-threaded compatibility (`sys._is_gil_enabled()`).
- **Stable ABI for free-threaded builds (`abi3t`, PEP 803)**: [PEP 803](https://peps.python.org/pep-0803/) adds the `abi3t` stable ABI for Python 3.15, allowing C and Rust extension modules (such as Pydantic's `pydantic-core` and YAML parsers) to target both GIL and free-threaded builds without per-version binary churn.
- **Foreign thread-state lifecycle (PEP 788)**: [PEP 788](https://peps.python.org/pep-0788/) improves C-API thread-state handling (`PyThreadState_Ensure` / `PyThreadState_Release`) so native thread pools avoid repeated allocation overhead on free-threaded runtimes.
- **Standard-library subinterpreters (PEP 734)**: `concurrent.interpreters` and `concurrent.futures.InterpreterPoolExecutor` ([PEP 734](https://peps.python.org/pep-0734/), built on per-interpreter GILs from PEP 684) provide isolated multi-core execution inside one process alongside free-threading.
- **Startup and profiling assists**: Explicit lazy imports (PEP 810) and default frame pointers with the Tachyon statistical profiler (PEP 799) aid cold-start analysis and lock-contention profiling during fan-out tests ([Python 3.15 What's New](https://docs.python.org/3.15/whatsnew/3.15.html)).

For primary baseline parity, `setup-python` runs standard `python3.15` (GIL enabled) with Uvicorn asyncio plus `asyncio.to_thread` for blocking `sqlite3` writes. Because `python3.15t` is officially supported in 3.15, `concurrent_fanout` reports will document `sys._is_gil_enabled()` and can evaluate a free-threaded `python3.15t` run once every pinned dependency wheel declares free-threaded safety.

### Parity Controls

| Dimension | Shared Requirement | Verification Mechanism |
| :--- | :--- | :--- |
| Runtime baselines | `setup-quarkus` on Temurin 25 LTS / Mandrel 25 (`release=25`); `setup-python` on Python 3.15 (`3.15.3` via `uv`) | Recorded in `stack_version` and `environment` of every benchmark report |
| Feature parity | Identical routes (`/health`, `/v1/models`, `/v1/chat/completions`, `/mcp`), identical YAML policy semantics, identical input/output guardrails, identical bounded retry limit (`max_retries: 2`), identical SQLite WAL audit schema, OTLP tracing enabled in both | OpenAPI contract tests plus shared `bench/suites/` assertions |
| Model backend | Single local `llama.cpp` server instance serving one pinned GGUF model and quantization, `temperature=0.0`, fixed `seed`, identical `max_tokens` and context size | Recorded in `environment.model_*` of every benchmark report |
| Hardware and OS | Same Linux host, same CPU frequency governor, sequential isolated runs (only one gateway process running at a time), warm filesystem cache excluded from cold-start measurement where noted | Host specs recorded in `environment` block of every report |
| Policy ruleset | Identical YAML file loaded from `contracts/default-policy.yaml` | `policy_sha256` exposed on `/health` and verified by `bench/runner.py` |
| Cold start metric | Wall-clock ms from `subprocess.Popen` to first HTTP `200` on `GET /health` across 5 consecutive fresh launches (median reported) | Measured identically by `bench/runner.py` |
| Idle RSS metric | Median `VmRSS` (MiB) from `/proc/<pid>/status` sampled 5 seconds after readiness with zero traffic | Measured identically by `bench/runner.py` |
| Tool-call pass rate | Fraction of multi-turn suite cases achieving expected final state with `policy_violations_leaked == 0` | Scored identically by `bench/runner.py` |
| Concurrent fan-out | `C` parallel HTTP clients against `/v1/chat/completions`; report p50, p95, p99 latency, error count, and peak `VmRSS` | Measured identically by `bench/runner.py` |

### Inherent Runtime Differences (Measured, Not Hidden)

1. **AOT Native Binary versus Bytecode Interpreter**: `quarkus-native` compiles application classes, CDI wiring, and OpenAPI metadata ahead of time into a single ELF executable, trading longer build time (minutes) for millisecond cold starts and low idle RSS. `python-cpython` loads the CPython 3.15 interpreter and imports FastAPI, Pydantic, LangGraph, and OpenTelemetry dynamically at startup. To expose the JVM midpoint honestly, QuarkKeep benchmarks **three** targets under the same harness: `quarkus-native` (Mandrel 25), `quarkus-jvm` (Temurin 25 LTS fast-jar), and `python-cpython` (CPython 3.15 via `uv`).
2. **Concurrency Model**: `setup-quarkus` pairs Vert.x 5 event loops with JDK 25 virtual threads for blocking tool and SQLite I/O; `setup-python` uses a single-process Uvicorn asyncio event loop with `asyncio.to_thread` offloading for blocking `sqlite3` writes (with Python 3.15's free-threaded `python3.15t` and `concurrent.interpreters` documented above for CPU-bound fan-out follow-ups). Because LLM inference latency in `llama.cpp` dominates multi-second turns, fan-out benchmarks will separate **mock-LLM gateway overhead** (measuring pure gateway concurrency) from **live `llama.cpp` end-to-end throughput**.
3. **SQLite Engine Packaging**: `setup-quarkus` uses pure-Java Chicory Wasm (`quarkus-jdbc-sqlite4j`) to keep GraalVM native builds free of JNI friction, whereas `setup-python` uses CPython's C `libsqlite3` extension. Write latency per audit row is recorded separately in `tool_audit_log` so any storage overhead is visible rather than conflated with framework overhead.
4. **Memory Accounting**: RSS reflects both runtime heap and shared libraries (`libc`, `libpython`, `libssl`). Because `bench/runner.py` reads `VmRSS` from `/proc/<pid>/status` on the same kernel, both stacks are accounted consistently, and peak RSS during fan-out is reported alongside idle RSS.

## 10. Open Questions

1. **Free-Threaded Python 3.15 (`python3.15t`) as a Fourth Benchmark Target**: Should `bench/runner.py` add an optional `python-cpython-ft` target once `pydantic-core`, `pyyaml`, and `opentelemetry` publish `abi3t` / free-threaded wheels for Python 3.15, or also compare JDK 25 AOT cache (`-XX:AOTCache`) alongside `quarkus-jvm` and `quarkus-native`?
2. **SQLite Native-Image Trade-off**: Does `quarkus-jdbc-sqlite4j` (Chicory Wasm) meet write-latency goals under 64-way concurrent fan-out, or should we evaluate a fallback profile with JNI `sqlite-jdbc` or DuckDB/H2 if Wasm write overhead skews the comparison?
3. **Benchmark Model and Quantization Selection**: Which local GGUF model (for example, Qwen 3 or Llama 3.3 8B/14B at Q4_K_M or Q8_0) gives repeatable, high-signal multi-turn tool-calling behavior on the target workstation GPU/CPU?
4. **Human Approval Transport (Week 3)**: For `require_approval` policy outcomes, should both gateways expose an identical async approval webhook plus `/v1/approvals/{call_id}` REST endpoint, or block the HTTP request with a configurable timeout?
5. **Strict Schema Validation in CI**: Should CI run an automated JSON Schema / OpenAPI contract diff check verifying that `setup-quarkus` (`/q/openapi`) and `setup-python` (`/openapi.json`) match `contracts/openai-endpoint.openapi.yaml` on every commit?
