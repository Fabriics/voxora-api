"""
Health and readiness endpoints.

/health  — liveness probe: is the process alive?
/ready   — readiness probe: is the process ready to serve traffic?
           Checks DB and Redis connectivity before returning 200.

Used by Azure Container Apps for:
- Liveness probe: restart container if /health returns non-200
- Readiness probe: stop sending traffic if /ready returns non-200

Reference:
- ACA health probes: https://learn.microsoft.com/en-us/azure/container-apps/health-probes

History:
- Fix C8 (2026-05-04): /ready now checks Redis as well as DB. Previously a
  silent Redis outage left rate-limiting failing-open with no operational
  signal.
"""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.logging import get_logger
from app.core.redis_client import get_redis
from app.db import get_session

logger = get_logger(__name__)
router = APIRouter(tags=["health"])

# Application start time for uptime calculation
_start_time = time.time()

# Redis ping timeout — kept short so a slow probe doesn't block ACA's
# readiness window. Upstash regional latency is normally <50ms.
_REDIS_PING_TIMEOUT_SEC = 1.0


@router.get("/health", include_in_schema=False)
async def health() -> JSONResponse:
    """
    Liveness probe. Returns 200 if the process is running.
    Does NOT check external dependencies — that's readiness's job.
    """
    return JSONResponse({"status": "ok", "uptime_seconds": round(time.time() - _start_time)})


@router.get("/ready", include_in_schema=False)
async def ready() -> JSONResponse:
    """
    Readiness probe. Returns 200 only if DB AND Redis are reachable.
    Container Apps will stop routing traffic if this fails.
    """
    checks: dict[str, str] = {}

    # Check database
    try:
        async with get_session() as session:
            await session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:
        logger.error("readiness_db_check_failed", error=str(exc))
        checks["database"] = "error"

    # Check Redis (Fix C8). Bounded by _REDIS_PING_TIMEOUT_SEC to avoid
    # turning a slow Redis into a slow probe.
    try:
        r = get_redis()
        await asyncio.wait_for(r.ping(), timeout=_REDIS_PING_TIMEOUT_SEC)
        checks["redis"] = "ok"
    except asyncio.TimeoutError:
        logger.error("readiness_redis_timeout", timeout_sec=_REDIS_PING_TIMEOUT_SEC)
        checks["redis"] = "timeout"
    except Exception as exc:
        logger.error("readiness_redis_check_failed", error=str(exc))
        checks["redis"] = "error"

    all_ok = all(v == "ok" for v in checks.values())
    status_code = 200 if all_ok else 503

    return JSONResponse(
        content={"status": "ready" if all_ok else "not_ready", "checks": checks},
        status_code=status_code,
    )
