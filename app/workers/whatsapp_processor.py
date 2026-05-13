"""
WhatsApp message processor — arq job.

Fix C9 (2026-05-04): replaces the in-process `asyncio.create_task` fire-and-
forget pattern in app.routers.whatsapp with a durable arq job.

Why:
- Fire-and-forget tasks are lost when the API container restarts mid-request.
- They have no concurrency limit, so a burst of messages caused unbounded
  Anthropic API calls and DB sessions.
- arq gives us retries (max_tries=3), a centralised concurrency cap
  (max_jobs=10 per worker), and a clear separation between the webhook
  ack path and the heavy LLM/booking work.

Payload (all primitives so the job survives Redis serialisation):
- from_number: patient E.164
- to_number:   tenant display number from Meta metadata
- body:        text of the inbound message
- message_sid: Meta wamid (used as the dedupe id in logs)
- tenant_slug: resolved tenant slug — the worker reloads the full tenant
               and Meta credentials from the DB / Key Vault. Credentials
               are NEVER serialised into the queue.
"""

from __future__ import annotations

from app.core.logging import get_logger

logger = get_logger(__name__)


async def process_whatsapp_message(
    ctx: dict[str, object],
    from_number: str,
    to_number: str,
    body: str,
    message_sid: str,
    tenant_slug: str,
) -> None:
    """
    arq entrypoint. Re-resolves tenant + credentials, then delegates to the
    existing `_process_and_reply` implementation in routers/whatsapp.py.
    """
    # Imports kept inside the function so the worker process loads them lazily
    # (matches the pattern used by other arq jobs in registry.py).
    from sqlalchemy import select

    from app.db import get_session
    from app.models.tenant import Client
    from app.routers.whatsapp import _process_and_reply
    from app.services import meta_whatsapp as wa_service
    from app.services.tenant import TenantNotFoundError, get_tenant

    # Resolve tenant from slug.
    try:
        async with get_session() as db:
            client = (
                await db.execute(select(Client).where(Client.slug == tenant_slug))
            ).scalar_one_or_none()
        if client is None:
            logger.warning(
                "wa_job_tenant_not_found",
                tenant_slug=tenant_slug,
                sid=message_sid,
            )
            return
        tenant = await get_tenant(to_number=client.to_number)
    except TenantNotFoundError:
        logger.warning(
            "wa_job_tenant_inactive",
            tenant_slug=tenant_slug,
            sid=message_sid,
        )
        return
    except Exception as exc:
        logger.error(
            "wa_job_tenant_resolve_failed",
            tenant_slug=tenant_slug,
            error=repr(exc),
            sid=message_sid,
        )
        # Re-raise so arq retries (transient DB / KV issue).
        raise

    # Reload Meta credentials at job time, not from the queue payload.
    creds = await wa_service.get_tenant_wa_credentials(tenant_slug)
    if not creds:
        logger.warning(
            "wa_job_no_credentials",
            tenant_slug=tenant_slug,
            sid=message_sid,
        )
        return

    await _process_and_reply(
        from_number=from_number,
        to_number=to_number,
        body=body,
        tenant=tenant,
        message_sid=message_sid,
        wa_creds=creds,
    )
