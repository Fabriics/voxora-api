"""
Cleanup worker — replaces Make scenario Z.

Removes expired idempotency keys from Redis and
marks stale reservations as expired in PostgreSQL.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Reservation

logger = get_logger(__name__)


async def run_cleanup() -> None:
    """
    Daily cleanup job. Runs at 03:00 UTC.

    1. Mark expired reservations in PostgreSQL
    2. Redis idempotency keys expire via TTL — no manual cleanup needed
       (arq stores them with the idempotency_ttl set in settings)
    """
    now = datetime.now(timezone.utc)

    # 1. Expire stale reservations (older than 30 minutes and still 'active')
    cutoff = now - timedelta(minutes=30)

    async with get_session() as session:
        result = await session.execute(
            update(Reservation)
            .where(Reservation.status == "active")
            .where(Reservation.expires_at <= cutoff)
            .values(status="expired")
        )
        expired_count = result.rowcount

    logger.info("cleanup_reservations_expired", count=expired_count)

    # 2. Log summary
    logger.info(
        "cleanup_complete",
        expired_reservations=expired_count,
        note="Redis TTL handles idempotency key expiry automatically",
    )
