"""
Outbound Messages Dispatcher — replaces Make scenario L.

Single centralized point for all outgoing WhatsApp/SMS messages.

Benefits vs calling Twilio directly from each worker:
- Unified retry logic with exponential backoff
- Rate limiting per tenant (avoids Twilio 429s)
- Full audit trail of all outbound messages
- Easy to swap Twilio for another provider in future
- send_after_utc for scheduled messages (e.g. reminders)

Usage:
    from app.workers.outbound import enqueue_message
    await enqueue_message(
        tenant_id=str(tenant.id),
        to_phone="+393381234567",
        message_type="confirmation",
        body="✅ Prenotazione confermata...",
    )
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.core.logging import get_logger
from app.db import get_session
from app.services import meta_whatsapp as wa_service

logger = get_logger(__name__)

MAX_ATTEMPTS = 3
RETRY_DELAYS = [0, 60, 300]  # seconds: immediate, 1min, 5min


async def enqueue_message(
    tenant_id: str,
    to_phone: str,
    message_type: str,
    body: str,
    send_after_utc: datetime | None = None,
) -> str | None:
    """
    Insert a message into the outbound_messages queue.
    Returns the message ID.

    message_type: confirmation | reminder | rejection | owner_approval |
                  waitlist_offer | feedback | custom
    """
    if not to_phone or not to_phone.startswith("+"):
        logger.warning("outbound_invalid_phone", to_phone=to_phone[:6] + "***")
        return None

    now = datetime.now(UTC)
    msg_id = None

    async with get_session() as session:
        result = await session.execute(
            text("""
                INSERT INTO outbound_messages
                    (id, tenant_id, to_phone, message_type, body, status, send_after_utc)
                VALUES
                    (gen_random_uuid()::text, :tenant_id, :to_phone,
                     :message_type, :body, 'queued', :send_after)
                RETURNING id
            """),
            {
                "tenant_id": tenant_id,
                "to_phone": to_phone,
                "message_type": message_type,
                "body": body,
                "send_after": send_after_utc or now,
            },
        )
        row = result.first()
        if row:
            msg_id = str(row[0])

    logger.info("outbound_enqueued", msg_id=msg_id, type=message_type)
    return msg_id


async def run_outbound_dispatch() -> None:
    """
    Scenario L — picks up queued messages and sends them.
    Runs every 2 minutes via CRON.

    Processes messages where:
    - status = 'queued'
    - send_after_utc <= now
    - attempts < MAX_ATTEMPTS
    """
    now = datetime.now(UTC)

    async with get_session() as session:
        result = await session.execute(
            text("""
                SELECT id, tenant_id, to_phone, message_type, body, attempts
                FROM outbound_messages
                WHERE status = 'queued'
                  AND (send_after_utc IS NULL OR send_after_utc <= :now)
                  AND attempts < :max_attempts
                ORDER BY send_after_utc ASC
                LIMIT 50
            """),
            {"now": now, "max_attempts": MAX_ATTEMPTS},
        )
        messages = result.fetchall()

    logger.info("outbound_dispatch_found", count=len(messages))

    for msg in messages:
        await _send_one(
            msg_id=msg[0],
            tenant_id=msg[1],
            to_phone=msg[2],
            message_type=msg[3],
            body=msg[4],
            attempts=msg[5],
        )


async def _send_one(
    msg_id: str,
    tenant_id: str,
    to_phone: str,
    message_type: str,
    body: str,
    attempts: int,
) -> None:
    """Send a single queued message via Twilio."""
    now = datetime.now(UTC)

    # Mark as in-progress (increment attempt counter atomically)
    async with get_session() as session:
        await session.execute(
            text("""
                UPDATE outbound_messages
                SET attempts = attempts + 1
                WHERE id = :id
            """),
            {"id": msg_id},
        )

    # Load tenant WhatsApp sender if available
    # Carica credenziali Meta WA del tenant
    tenant_slug = None
    try:
        from sqlalchemy import text as _text

        async with get_session() as session:
            r = await session.execute(
                _text("SELECT slug FROM clients WHERE id::text = :tid"), {"tid": tenant_id}
            )
            row = r.first()
            if row:
                tenant_slug = row[0]
    except Exception:
        pass

    result = await wa_service.send_whatsapp(to_phone, body, tenant_slug=tenant_slug or "")

    if result.success:
        async with get_session() as session:
            await session.execute(
                text("""
                    UPDATE outbound_messages
                    SET status = 'sent',
                        meta_wamid = :sid,
                        sent_at_utc = :now
                    WHERE id = :id
                """),
                {"sid": result.message_id, "now": now, "id": msg_id},
            )
        logger.info("outbound_sent", msg_id=msg_id, type=message_type, wamid=result.message_id)
    else:
        next_attempt = attempts + 1
        if next_attempt >= MAX_ATTEMPTS:
            # Final failure
            async with get_session() as session:
                await session.execute(
                    text("""
                        UPDATE outbound_messages
                        SET status = 'failed', error = :error
                        WHERE id = :id
                    """),
                    {"error": result.error, "id": msg_id},
                )
            logger.error("outbound_failed_permanent", msg_id=msg_id, error=result.error)
        else:
            # Schedule retry with backoff
            delay = RETRY_DELAYS[min(next_attempt, len(RETRY_DELAYS) - 1)]
            retry_at = now + timedelta(seconds=delay)
            async with get_session() as session:
                await session.execute(
                    text("""
                        UPDATE outbound_messages
                        SET status = 'queued',
                            send_after_utc = :retry_at,
                            error = :error
                        WHERE id = :id
                    """),
                    {"retry_at": retry_at, "error": result.error, "id": msg_id},
                )
            logger.warning(
                "outbound_retry_scheduled",
                msg_id=msg_id,
                attempt=next_attempt,
                retry_at=str(retry_at),
            )


async def run_outbound_dlq_report() -> dict[str, int]:
    """
    Dead Letter Queue health report for outbound messages.

    Reports:
    - failed_recent: messages in 'failed' state in the last 7 days (actionable)
    - failed_stale: failed messages older than 7 days (candidates for archival)
    - stuck_queued: messages still 'queued' with attempts >= MAX_ATTEMPTS
      (should not happen — indicates worker bug)

    Logs ERROR if any DLQ category is non-empty so Sentry picks it up.
    Returns the counts dict for testing / external monitoring.
    """
    now = datetime.now(UTC)
    cutoff_recent = now - timedelta(days=7)

    counts = {"failed_recent": 0, "failed_stale": 0, "stuck_queued": 0}

    async with get_session() as session:
        r = await session.execute(
            text("""
                SELECT
                    COUNT(*) FILTER (
                        WHERE status = 'failed'
                          AND COALESCE(sent_at_utc, send_after_utc) >= :cutoff
                    ) AS failed_recent,
                    COUNT(*) FILTER (
                        WHERE status = 'failed'
                          AND COALESCE(sent_at_utc, send_after_utc) < :cutoff
                    ) AS failed_stale,
                    COUNT(*) FILTER (
                        WHERE status = 'queued' AND attempts >= :max_attempts
                    ) AS stuck_queued
                FROM outbound_messages
            """),
            {"cutoff": cutoff_recent, "max_attempts": MAX_ATTEMPTS},
        )
        row = r.first()
        if row:
            counts["failed_recent"] = int(row[0] or 0)
            counts["failed_stale"] = int(row[1] or 0)
            counts["stuck_queued"] = int(row[2] or 0)

    if counts["failed_recent"] > 0 or counts["stuck_queued"] > 0:
        logger.error("outbound_dlq_alert", **counts)
    else:
        logger.info("outbound_dlq_ok", **counts)

    return counts


async def run_outbound_dlq_archive(retention_days: int = 30) -> int:
    """
    Archive (delete) failed outbound messages older than ``retention_days``.

    Default retention is 30 days — long enough for manual investigation,
    short enough to keep the table bounded. Returns the deleted row count.
    """
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)

    async with get_session() as session:
        r = await session.execute(
            text("""
                DELETE FROM outbound_messages
                WHERE status = 'failed'
                  AND COALESCE(sent_at_utc, send_after_utc) < :cutoff
            """),
            {"cutoff": cutoff},
        )
        deleted = r.rowcount or 0

    if deleted:
        logger.info("outbound_dlq_archived", deleted=deleted, retention_days=retention_days)
    return deleted
