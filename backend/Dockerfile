# Multi-stage build.
#
# The wheel is built in a stage that has compilers, then installed into a
# runtime image that does not. The result ships no build toolchain, which is
# both smaller and a materially smaller attack surface.

# --------------------------------------------------------------------------- #
# Stage 1: build a wheel
# --------------------------------------------------------------------------- #
FROM python:3.11-slim-bookworm AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install --no-install-recommends -y build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY pyproject.toml README.md* ./
COPY src ./src

RUN python -m pip install --upgrade pip build \
    && python -m build --wheel --outdir /wheels

# --------------------------------------------------------------------------- #
# Stage 2: runtime
# --------------------------------------------------------------------------- #
FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Structured logs by default: a container's stdout is almost always being
    # scraped by something that wants JSON.
    LEDGERMIND_LOG_FORMAT=json

RUN apt-get update \
    && apt-get install --no-install-recommends -y libpq5 curl \
    && rm -rf /var/lib/apt/lists/* \
    # A non-root user with no shell: if the process is compromised, the
    # attacker lands somewhere with nothing useful to run.
    && groupadd --system --gid 1001 ledgermind \
    && useradd --system --uid 1001 --gid ledgermind --shell /usr/sbin/nologin ledgermind

COPY --from=builder /wheels /wheels
RUN python -m pip install /wheels/*.whl && rm -rf /wheels

WORKDIR /app
COPY --chown=ledgermind:ledgermind migrations ./migrations
COPY --chown=ledgermind:ledgermind alembic.ini ./alembic.ini

USER ledgermind

EXPOSE 8000

# Liveness only -- /health deliberately touches no dependency, so a slow
# database makes the container wait rather than get killed and restarted.
# Readiness gating belongs on /ready, in the orchestrator.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl --fail --silent http://127.0.0.1:8000/health || exit 1

# Uvicorn directly, one worker per container: let the orchestrator scale by
# replica count, so each process has its own lifecycle and its own logs.
CMD ["uvicorn", "ledgermind.api.app:app_factory", "--factory", \
     "--host", "0.0.0.0", "--port", "8000", "--log-config", "/dev/null"]
