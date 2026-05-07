# syntax=docker/dockerfile:1.7
# ─────────────────────────────────────────────────────────────────────────────
# Stage 1: builder
# Installs dependencies with uv into /app/.venv
# Reference: https://docs.astral.sh/uv/guides/integration/docker/
# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.12-slim AS builder

# Install uv (pinned version for reproducibility)
RUN pip install uv==0.5.11 --quiet

# Set workdir
WORKDIR /app

# Copy dependency files first (layer cache: only reinstall if these change)
COPY pyproject.toml uv.lock* ./

# Install production dependencies only, into a local venv
# --no-cache: don't store uv cache in image layer
# --frozen: fail if uv.lock is out of date (guarantees reproducible builds)
RUN uv sync --frozen --no-cache --no-dev

# ─────────────────────────────────────────────────────────────────────────────
# Stage 2: runtime
# Minimal image with only what's needed to run
# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

# Security: run as non-root user
RUN groupadd --gid 1001 voxora && \
    useradd --uid 1001 --gid 1001 --no-create-home voxora

# Security: update base packages to get latest security patches
RUN apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y --no-install-recommends \
        # curl for health checks in docker-compose
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy venv from builder (avoids re-installing in runtime stage)
COPY --from=builder /app/.venv /app/.venv

# Copy application code
COPY --chown=voxora:voxora app/ ./app/
COPY --chown=voxora:voxora migrations/ ./migrations/
COPY --chown=voxora:voxora alembic.ini ./

# Set PATH to use the venv
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH="/app"

# Production settings
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Non-root user
USER voxora

# Expose port (Container Apps will route to this)
EXPOSE 8000

# Health check — Container Apps uses /health for liveness probe
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Default command: API server
# Worker and scheduler override this in their Container App definitions
CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--loop", "uvloop", \
     "--http", "h11", \
     "--access-log"]
