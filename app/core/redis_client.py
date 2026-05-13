"""
Redis client — shared async connection for rate limiting and idempotency.

Uses a single persistent connection pool shared across the application.
Initialized at startup, closed at shutdown.

The same Redis instance used by arq workers is reused here — no extra cost.

Reference: https://redis-py.readthedocs.io/en/stable/connections.html#async-client
"""

from __future__ import annotations

import redis.asyncio as aioredis

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_redis: aioredis.Redis | None = None


async def init_redis() -> None:
    """Initialize Redis connection pool. Called once at startup."""
    global _redis
    _redis = aioredis.from_url(  # type: ignore[no-untyped-call]
        settings.redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
        retry_on_timeout=True,
        health_check_interval=30,
    )
    # Verify connection
    assert _redis is not None
    await _redis.ping()
    logger.info("redis_connected", url=settings.redis_url.split("@")[-1])


async def close_redis() -> None:
    """Close Redis connection. Called at shutdown."""
    global _redis
    if _redis:
        await _redis.aclose()
        _redis = None
        logger.info("redis_closed")


def get_redis() -> aioredis.Redis:
    """Return the shared Redis client. Must be called after init_redis()."""
    if _redis is None:
        raise RuntimeError("Redis not initialized — call init_redis() at startup")
    return _redis


async def rate_limit_check(
    key: str,
    max_requests: int,
    window_seconds: int,
) -> tuple[bool, int]:
    """
    Sliding window rate limit check using Redis INCR + EXPIRE.

    Returns (allowed: bool, current_count: int).
    If Redis is unavailable, allows the request (fail-open) to avoid
    blocking legitimate traffic during Redis outages.

    Args:
        key: Redis key (e.g. "rl:to_number:+393383085837")
        max_requests: Maximum requests allowed in the window
        window_seconds: Window size in seconds

    Reference: https://redis.io/commands/incr/ (atomic counter pattern)
    """
    try:
        r = get_redis()
        pipe = r.pipeline()
        pipe.incr(key)
        pipe.expire(key, window_seconds)
        results = await pipe.execute()
        count = results[0]
        allowed = count <= max_requests
        return allowed, count
    except Exception as exc:
        # Fail-open: if Redis is down, allow the request
        logger.warning("rate_limit_redis_error", error=str(exc), key=key)
        return True, 0
