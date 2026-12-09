# syntax=docker/dockerfile:1
#
# QuarkKeep Python baseline -- CPython 3.15 managed by uv, served by uvicorn.
#
# Build context is setup-python/ (so setup-python/.dockerignore applies):
#   docker build -t quarkkeep-python setup-python
#
# The shared policy contracts are NOT baked into the image; they are mounted
# read-only at /app/contracts by docker-compose.yml (or `docker run -v`).
# See the "Running in Containers" section of README.md.

ARG PYTHON_IMAGE=python:3.15-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:latest

# ---------------------------------------------------------------------------
# Stage 1: uv toolchain. The official uv image is distroless, so only the
# static binaries are reused; nothing from this stage reaches the runtime.
# ---------------------------------------------------------------------------
FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------
# Stage 2: resolve dependencies and build the project wheel.
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS builder

# UV_LINK_MODE=copy  -> the venv holds real files, so it survives COPY between stages.
# UV_PYTHON_DOWNLOADS=never -> the venv is bound to the interpreter shipped by
#   python:3.15-slim, which is byte-identical in the runtime stage below.
# UV_PROJECT_ENVIRONMENT -> build the venv at its final /app/.venv path so the
#   shebangs and pyvenv.cfg stay valid after the copy.
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_PROGRESS=1

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app

# Manifest first so dependency resolution stays cached across source edits.
# uv.lock is gitignored but present in a working tree; the glob is a no-op on a
# fresh clone, where uv resolves straight from the pinned pyproject.toml.
COPY pyproject.toml ./
COPY uv.lock* ./

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-dev --no-install-project

COPY src ./src

# --no-editable installs a real wheel, so the runtime venv has no path
# dependencies on the builder stage.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-dev --no-editable

# ---------------------------------------------------------------------------
# Stage 3: lean runtime.
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

LABEL org.opencontainers.image.title="QuarkKeep Python Gateway" \
      org.opencontainers.image.description="Policy-gated local AI and MCP gateway baseline on CPython 3.15" \
      org.opencontainers.image.licenses="TBD"

# Identical env-var interface to the Quarkus gateway image.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src \
    PATH=/app/.venv/bin:${PATH} \
    QUARKKEEP_POLICY_PATH=/app/contracts/default-policy.yaml \
    QUARKKEEP_GUARDRAILS_PATH=/app/contracts/guardrails.yaml \
    QUARKKEEP_AUDIT_DB=/data/audit.db \
    QUARKKEEP_MODEL_BASE_URL=http://host.docker.internal:8080/v1 \
    QUARKKEEP_MODEL_NAME=local-default \
    QUARKKEEP_MODEL_API_KEY=local-llama-cpp \
    QUARKKEEP_OTEL_ENABLED=false

# Unprivileged runtime user plus a writable /data for the SQLite WAL audit log
# (WAL needs a writable directory for audit.db-wal and audit.db-shm).
RUN groupadd --gid 10001 quarkkeep \
    && useradd --uid 10001 --gid quarkkeep --home-dir /home/quarkkeep \
       --shell /usr/sbin/nologin quarkkeep \
    && mkdir -p /app /data \
    && chown -R quarkkeep:quarkkeep /app /data

WORKDIR /app

COPY --from=builder --chown=quarkkeep:quarkkeep /app/.venv /app/.venv
COPY --chown=quarkkeep:quarkkeep src ./src

USER quarkkeep

EXPOSE 8080

# Exec form, no wrapper shell: uvicorn is PID 1 and receives SIGTERM directly.
CMD ["/app/.venv/bin/uvicorn", "--factory", "quarkkeep_py.main:create_app", "--host", "0.0.0.0", "--port", "8080"]
