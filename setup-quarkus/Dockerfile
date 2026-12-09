# syntax=docker/dockerfile:1
#
# QuarkKeep Quarkus baseline -- Quarkus 4 fast-jar (thin jar) on JDK 25 LTS.
#
# Build context is setup-quarkus/ (so setup-quarkus/.dockerignore applies):
#   docker build -t quarkkeep-quarkus setup-quarkus
#
# The shared policy contracts are NOT baked into the image; they are mounted
# read-only at /app/contracts by docker-compose.yml (or `docker run -v`).
# See the "Running in Containers" section of README.md.

ARG MAVEN_IMAGE=maven:3.9-eclipse-temurin-25
ARG RUNTIME_IMAGE=eclipse-temurin:25-jre-noble

# ---------------------------------------------------------------------------
# Stage 1: build the Quarkus fast-jar distribution.
# ---------------------------------------------------------------------------
FROM ${MAVEN_IMAGE} AS builder

WORKDIR /build

# quarkus.otel.enabled is resolved during augmentation, not at runtime, so the
# container baseline bakes telemetry off here. The Python baseline wires no
# exporter at all, so this keeps the two stacks comparable and the logs quiet.
ARG QUARKKEEP_OTEL_ENABLED=false
ENV QUARKKEEP_OTEL_ENABLED=${QUARKKEEP_OTEL_ENABLED}

COPY pom.xml ./
COPY src ./src

# The /root/.m2 cache mount keeps rebuilds fast; it never reaches the image.
RUN --mount=type=cache,target=/root/.m2 \
    mvn package -DskipTests -B

# ---------------------------------------------------------------------------
# Stage 2: lean JRE runtime.
# ---------------------------------------------------------------------------
FROM ${RUNTIME_IMAGE} AS runtime

# Kept in sync with the builder stage so the baked-in default matches the
# advertised runtime value.
ARG QUARKKEEP_OTEL_ENABLED=false

LABEL org.opencontainers.image.title="QuarkKeep Quarkus Gateway" \
      org.opencontainers.image.description="Policy-gated local AI and MCP gateway on Quarkus 4 and JDK 25 LTS" \
      org.opencontainers.image.licenses="TBD"

# Identical env-var interface to the Python gateway image, plus the two
# Quarkus transport overrides so the HTTP surface binds inside the container.
ENV QUARKKEEP_POLICY_PATH=/app/contracts/default-policy.yaml \
    QUARKKEEP_GUARDRAILS_PATH=/app/contracts/guardrails.yaml \
    QUARKKEEP_AUDIT_DB=/data/audit.db \
    QUARKKEEP_MODEL_BASE_URL=http://host.docker.internal:8080/v1 \
    QUARKKEEP_MODEL_NAME=local-default \
    QUARKKEEP_MODEL_API_KEY=local-llama-cpp \
    QUARKKEEP_OTEL_ENABLED=${QUARKKEEP_OTEL_ENABLED} \
    QUARKUS_HTTP_HOST=0.0.0.0 \
    QUARKUS_HTTP_PORT=8080

# Unprivileged runtime user plus a writable /data for the SQLite WAL audit log
# (WAL needs a writable directory for audit.db-wal and audit.db-shm).
RUN groupadd --gid 10001 quarkkeep \
    && useradd --uid 10001 --gid quarkkeep --home-dir /home/quarkkeep \
       --shell /usr/sbin/nologin quarkkeep \
    && mkdir -p /app /data \
    && chown -R quarkkeep:quarkkeep /app /data

WORKDIR /app

# Fast-jar layout: quarkus-run.jar plus its sibling lib/ and app/ directories.
COPY --from=builder --chown=quarkkeep:quarkkeep /build/target/quarkus-app/ /app/quarkus-app/

USER quarkkeep

EXPOSE 8080

# Exec form, no wrapper shell: java is PID 1 and receives SIGTERM directly.
ENTRYPOINT ["java", "--enable-native-access=ALL-UNNAMED", "-jar", "/app/quarkus-app/quarkus-run.jar"]
