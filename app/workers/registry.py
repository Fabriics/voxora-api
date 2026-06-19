"""
arq worker configuration and job registry.

All asynchronous jobs are defined here. This is the single source of truth
for what the worker can execute and when CRON jobs fire.

arq documentation: https://arq-docs.helpmanual.io/

To run the worker locally:
    uv run python -m app.workers.registry

CRON schedule (all times are UTC):
    reminder_dispatch        → every 5 min  (replaces Make scenario E)
    auto_cancel_no_confirm   → every 15 min (replaces Make scenario H)
    feedback_dispatch        → every 10 min (replaces Make scenario I)
    waitlist_check           → every 5 min  (replaces Make scenario K3)
    cleanup_idempotency      → daily 03:00  (replaces Make scenario Z)
    data_retention           → daily 03:30  (GDPR Art. 5(1)(e) — G2)
"""

from __future__ import annotations

from typing import Any

import arq
from arq import cron

from app.core.config import settings
from app.core.logging import configure_logging, get_logger

logger = get_logger(__name__)


# ── Job functions (imported by arq) ──────────────────────────────────────────


async def send_booking_confirmation(ctx: dict, booking_id: str) -> None:
    """Send WhatsApp/SMS booking confirmation to patient."""
    from app.workers.reminder import _send_confirmation

    await _send_confirmation(booking_id)


async def outbound_dispatch(ctx: dict) -> None:
    """L — pick up queued outbound messages and send via Meta WhatsApp Cloud API."""
    from app.workers.outbound import run_outbound_dispatch

    await run_outbound_dispatch()


async def outbound_dlq_monitor(ctx: dict) -> None:
    """L-DLQ — daily DLQ health report + archive of failed messages >30d."""
    from app.workers.outbound import run_outbound_dlq_archive, run_outbound_dlq_report

    await run_outbound_dlq_report()
    await run_outbound_dlq_archive(retention_days=30)


async def waitlist_check(ctx: dict, tenant_id: str, service_id: str, freed_slot_start: str) -> None:
    """K1 — check waitlist after a cancellation and offer slot to first patient."""
    from app.workers.waitlist import run_waitlist_check_after_cancellation

    await run_waitlist_check_after_cancellation(tenant_id, service_id, freed_slot_start)


async def waitlist_expiry(ctx: dict) -> None:
    """K3 — expire timed-out offers and old waiting entries."""
    from app.workers.waitlist import run_waitlist_expiry

    await run_waitlist_expiry()


async def send_owner_approval_request(
    ctx: dict, booking_id: str, approve_url: str, reject_url: str
) -> None:
    """Send WhatsApp approval request to owner with approve/reject links."""
    from app.workers.reminder import _send_owner_approval

    await _send_owner_approval(booking_id, approve_url, reject_url)


async def send_booking_rejection(ctx: dict, booking_id: str, reason: str = "") -> None:
    """Notify patient their booking was rejected by the owner."""
    from app.workers.reminder import _send_rejection

    await _send_rejection(booking_id, reason)


async def process_reminder_confirmation(
    ctx: dict, from_number: str, action: str, tenant_id: str
) -> None:
    """Process patient's reply to reminder ('1' = confirm, '2' = cancel).

    Fix C2: tenant_id is required for multi-tenant isolation. Callers must
    resolve the tenant before enqueueing this job.
    """
    from app.workers.reminder import _process_reply

    await _process_reply(from_number, action, tenant_id=tenant_id)


async def process_whatsapp_message(
    ctx: dict,
    from_number: str,
    to_number: str,
    body: str,
    message_sid: str,
    tenant_slug: str,
) -> None:
    """Fix C9: durable processing of an inbound WhatsApp message.

    Replaces the in-process asyncio.create_task fire-and-forget that was
    losing messages on container restart and had no concurrency cap.
    """
    from app.workers.whatsapp_processor import process_whatsapp_message as _impl

    await _impl(
        ctx,
        from_number=from_number,
        to_number=to_number,
        body=body,
        message_sid=message_sid,
        tenant_slug=tenant_slug,
    )


# ── CRON jobs ─────────────────────────────────────────────────────────────────


async def reminder_dispatch(ctx: dict) -> None:
    """Find bookings due for a reminder and send them. Replaces Make scenario E."""
    from app.workers.reminder import run_reminder_dispatch

    await run_reminder_dispatch()


async def auto_cancel_no_confirm(ctx: dict) -> None:
    """Cancel bookings where owner hasn't approved within timeout. Replaces Make scenario H."""
    from app.workers.auto_cancel import run_auto_cancel

    await run_auto_cancel()


async def feedback_dispatch(ctx: dict) -> None:
    """Send post-visit feedback requests. Replaces Make scenario I."""
    from app.workers.feedback import run_feedback_dispatch

    await run_feedback_dispatch()


async def cleanup_idempotency(ctx: dict) -> None:
    """Remove expired idempotency keys from Redis. Replaces Make scenario Z."""
    from app.workers.cleanup import run_cleanup

    await run_cleanup()


async def sync_all_calendars(ctx: dict) -> None:
    """B2 — sync Google and Microsoft calendars for all active tenants into blocked_slots."""
    from app.workers.calendar_sync import sync_all_calendars as _impl

    await _impl(ctx)


async def data_retention(ctx: dict) -> None:
    """
    G2 — GDPR data retention (Art. 5(1)(e) storage limitation).

    Policy:
    - Bookings > 2 years: patient PII anonymised (name/phone → SHA-256 hash)
    - Reservations > 7 days: deleted (temporary slot holds)
    - Waitlist entries > 1 year: deleted

    Runs daily at 03:30 UTC — 30 min after cleanup_idempotency (03:00).
    Safe to re-run: all operations are idempotent.
    """
    from app.workers.data_retention import run_data_retention

    await run_data_retention()


# ── arq WorkerSettings ────────────────────────────────────────────────────────


class WorkerSettings:
    """
    arq worker configuration.
    Reference: https://arq-docs.helpmanual.io/#arq.worker.WorkerSettings
    """

    # All job functions the worker can execute
    functions = [
        outbound_dispatch,
        outbound_dlq_monitor,
        waitlist_check,
        waitlist_expiry,
        send_owner_approval_request,
        send_booking_confirmation,
        send_booking_rejection,
        process_reminder_confirmation,
        process_whatsapp_message,  # Fix C9
        reminder_dispatch,
        auto_cancel_no_confirm,
        feedback_dispatch,
        cleanup_idempotency,
        data_retention,
        sync_all_calendars,  # B2 — Google + Microsoft calendar sync
    ]

    # CRON schedule
    cron_jobs = [
        cron(reminder_dispatch, minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}),
        cron(auto_cancel_no_confirm, minute={0, 15, 30, 45}),
        cron(feedback_dispatch, minute={0, 10, 20, 30, 40, 50}),
        cron(cleanup_idempotency, hour=3, minute=0),  # 03:00 UTC daily
        cron(data_retention, hour=3, minute=30),  # 03:30 UTC daily — GDPR G2
        cron(outbound_dlq_monitor, hour=4, minute=0),  # 04:00 UTC daily — DLQ alert + archive
        cron(waitlist_expiry, minute={0, 15, 30, 45}),
        cron(
            outbound_dispatch,
            minute={
                0,
                2,
                4,
                6,
                8,
                10,
                12,
                14,
                16,
                18,
                20,
                22,
                24,
                26,
                28,
                30,
                32,
                34,
                36,
                38,
                40,
                42,
                44,
                46,
                48,
                50,
                52,
                54,
                56,
                58,
            },
        ),  # every 2 min
        cron(
            sync_all_calendars, minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}
        ),  # every 5 min
    ]

    # Redis connection (Upstash in production, local in dev)
    redis_settings = arq.connections.RedisSettings.from_dsn(settings.redis_url)

    # Job configuration
    max_jobs = 10  # max concurrent jobs per worker instance
    job_timeout = 300  # 5 min max per job
    keep_result = 3600  # keep results 1 hour (for debugging)
    retry_jobs = True
    max_tries = 3

    async def on_startup(self, ctx: dict) -> None:  # type: ignore[override]
        configure_logging(settings.environment, settings.log_level)
        from app.db import init_db

        await init_db()
        logger.info("worker_started")

    async def on_shutdown(self, ctx: dict) -> None:  # type: ignore[override]
        from app.db import close_db

        await close_db()
        logger.info("worker_stopped")


# ── Enqueue helper ────────────────────────────────────────────────────────────


async def enqueue_job(job_name: str, **kwargs: Any) -> None:
    """
    Enqueue a job from the API process.
    Uses a short-lived Redis connection — does not share the worker's pool.

    Reference: https://arq-docs.helpmanual.io/#arq.connections.create_pool
    """
    try:
        redis_settings = arq.connections.RedisSettings.from_dsn(settings.redis_url)
        redis = await arq.create_pool(redis_settings)
        await redis.enqueue_job(job_name, **kwargs)
        await redis.aclose()
        logger.info("job_enqueued", job_name=job_name)
    except Exception as exc:
        # Never fail a voice call because job queue is unavailable
        logger.error("job_enqueue_failed", job_name=job_name, error=str(exc))


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import arq.cli

    arq.cli.cli()
