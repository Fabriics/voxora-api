"""
Calendar sync CRON worker.

Iterates all tenants with active calendar integrations (Google or Microsoft)
and syncs their external calendar events into blocked_slots.

Runs every 5 minutes via arq CRON (registered in registry.py).
"""

from __future__ import annotations

from app.core.logging import get_logger

logger = get_logger(__name__)


async def sync_all_calendars(ctx: dict[str, object]) -> None:
    """
    Sync all active calendar integrations across all tenants.

    For each active CalendarIntegration row:
    - Google  → services.scheduler.sync_google_calendar
    - Microsoft → services.scheduler.sync_microsoft_calendar
    """
    from sqlalchemy import select

    from app.db import get_session
    from app.models.scheduler import CalendarIntegration
    from app.services import scheduler as _scheduler

    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(CalendarIntegration).where(CalendarIntegration.is_active.is_(True))
                )
            )
            .scalars()
            .all()
        )

    total = len(rows)
    ok = 0
    errors = 0

    for row in rows:
        tenant_id = row.tenant_id
        provider = row.provider
        try:
            if provider == "google":
                synced = await _scheduler.sync_google_calendar(tenant_id)
            elif provider == "microsoft":
                synced = await _scheduler.sync_microsoft_calendar(tenant_id)
            else:
                logger.warning(
                    "calendar_sync_unknown_provider", provider=provider, tenant_id=str(tenant_id)
                )
                continue
            ok += 1
            logger.info(
                "calendar_sync_ok",
                provider=provider,
                tenant_id=str(tenant_id),
                events_synced=synced,
            )
        except Exception as exc:
            errors += 1
            logger.error(
                "calendar_sync_error",
                provider=provider,
                tenant_id=str(tenant_id),
                error=str(exc),
            )

    logger.info("calendar_sync_completed", total=total, ok=ok, errors=errors)
