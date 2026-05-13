"""
Tenant resolver service.

Resolves tenant (Client) from to_number with two-layer caching:
1. In-process dict (0.01ms) — L1 cache, 60s TTL
2. PostgreSQL query (1–3ms) — source of truth

This ensures tenant config is available on every tool call
without adding DB latency to the critical voice path.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select

from app.core.config import settings
from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Client, Service

logger = get_logger(__name__)


class TenantNotFoundError(Exception):
    """Raised when no active tenant matches the given to_number."""


@dataclass
class TenantWithServices:
    """Resolved tenant with eagerly-loaded services."""
    # ── Campi obbligatori (nessun default) ───────────────────────────────────
    id: uuid.UUID
    name: str
    slug: str
    to_number: str
    timezone: str
    owner_phone: str | None
    feature_waitlist: bool
    feature_owner_approval: bool
    feature_reminders: bool
    owner_approval_timeout_hours: int
    # ── Campi opzionali (con default) ────────────────────────────────────────
    business_type: str = "generico"
    agent_instructions: str | None = None
    context_rules: dict | None = None
    feature_patient_recognition: bool = True
    opening_hours: str | None = None
    greeting_template: str | None = None
    sip_trunk_uri: str | None = None
    voice_number_type: str | None = None
    retell_phone_number: str | None = None
    meta_phone_number_id: str | None = None
    meta_waba_id: str | None = None
    whatsapp_number: str | None = None
    whatsapp_number_type: str | None = None
    sofia_voice_enabled: bool = True
    sofia_voice_start: str | None = None
    sofia_voice_end: str | None = None
    sofia_voice_days: str | None = None
    sofia_whatsapp_enabled: bool = False
    sofia_whatsapp_start: str | None = None
    sofia_whatsapp_end: str | None = None
    sofia_whatsapp_days: str | None = None
    # WhatsApp multi-mode (migration 016)
    whatsapp_enabled: bool = False
    whatsapp_mode: str | None = None
    whatsapp_owned_by: str | None = None
    whatsapp_display_name: str | None = None
    sofia_whatsapp_active: bool = True
    sofia_whatsapp_active_hours: dict | None = None
    sofia_whatsapp_off_message: str | None = None
    sofia_whatsapp_snooze_until: datetime | None = None
    services: list[Service] = field(default_factory=list)
    _cached_at: float = field(default_factory=time.monotonic, repr=False)

    @property
    def is_cache_valid(self) -> bool:
        return (time.monotonic() - self._cached_at) < settings.tenant_cache_ttl_seconds


# ── In-process L1 cache ───────────────────────────────────────────────────────
# Keyed by to_number (E.164). Never persisted — lives only for the process lifetime.
# 60-second TTL prevents stale config after tenant updates.
_cache: dict[str, TenantWithServices] = {}


async def get_tenant(to_number: str) -> TenantWithServices:
    """
    Resolve tenant from to_number.

    Returns cached result if available and not expired.
    Raises TenantNotFoundError if no active tenant matches.
    """
    # L1: in-process cache
    if to_number in _cache and _cache[to_number].is_cache_valid:
        return _cache[to_number]

    # L2: database query
    tenant = await _load_from_db(to_number)

    # Store in L1 cache
    _cache[to_number] = tenant
    return tenant


async def _load_from_db(to_number: str) -> TenantWithServices:
    """
    Load tenant and services from PostgreSQL.
    Note: RLS is not activated here — tenant lookup is a cross-tenant operation
    used only for identifying the tenant, not for accessing tenant data.
    """
    # Use admin session (no tenant_id SET LOCAL) for tenant resolution
    async with get_session() as session:
        stmt = (
            select(Client)
            .where(Client.to_number == to_number)
            .where(Client.is_active.is_(True))
        )
        result = await session.execute(stmt)
        client = result.scalar_one_or_none()

    if client is None:
        logger.warning("tenant_lookup_failed", reason="not_found_or_inactive")
        raise TenantNotFoundError(f"No active tenant for to_number")

    # Load services separately (avoids joinedload complexity)
    async with get_session(tenant_id=client.id) as session:
        stmt = (
            select(Service)
            .where(Service.tenant_id == client.id)
            .where(Service.is_active.is_(True))
        )
        result = await session.execute(stmt)
        services = list(result.scalars().all())

    logger.info("tenant_loaded_from_db", tenant_id=str(client.id), service_count=len(services))

    return TenantWithServices(
        id=client.id,
        name=client.name,
        slug=client.slug,
        to_number=client.to_number,
        timezone=client.timezone,
        owner_phone=client.owner_phone,
        feature_waitlist=client.feature_waitlist,
        feature_owner_approval=client.feature_owner_approval,
        feature_reminders=client.feature_reminders,
        owner_approval_timeout_hours=client.owner_approval_timeout_hours,
        business_type=client.business_type,
        agent_instructions=client.agent_instructions,
        context_rules=getattr(client, "context_rules", None),
        feature_patient_recognition=getattr(client, "feature_patient_recognition", True),
        opening_hours=client.opening_hours,
        greeting_template=client.greeting_template,
        sip_trunk_uri=getattr(client, "sip_trunk_uri", None),
        voice_number_type=getattr(client, "voice_number_type", None),
        retell_phone_number=getattr(client, "retell_phone_number", None),
        meta_phone_number_id=getattr(client, "meta_phone_number_id", None),
        meta_waba_id=getattr(client, "meta_waba_id", None),
        whatsapp_number=getattr(client, "whatsapp_number", None),
        whatsapp_number_type=getattr(client, "whatsapp_number_type", None),
        sofia_voice_enabled=getattr(client, "sofia_voice_enabled", True),
        sofia_voice_start=getattr(client, "sofia_voice_start", None),
        sofia_voice_end=getattr(client, "sofia_voice_end", None),
        sofia_voice_days=getattr(client, "sofia_voice_days", None),
        sofia_whatsapp_enabled=getattr(client, "sofia_whatsapp_enabled", False),
        sofia_whatsapp_start=getattr(client, "sofia_whatsapp_start", None),
        sofia_whatsapp_end=getattr(client, "sofia_whatsapp_end", None),
        sofia_whatsapp_days=getattr(client, "sofia_whatsapp_days", None),
        whatsapp_enabled=getattr(client, "whatsapp_enabled", False),
        whatsapp_mode=getattr(client, "whatsapp_mode", None),
        whatsapp_owned_by=getattr(client, "whatsapp_owned_by", None),
        whatsapp_display_name=getattr(client, "whatsapp_display_name", None),
        sofia_whatsapp_active=getattr(client, "sofia_whatsapp_active", True),
        sofia_whatsapp_active_hours=getattr(client, "sofia_whatsapp_active_hours", None),
        sofia_whatsapp_off_message=getattr(client, "sofia_whatsapp_off_message", None),
        sofia_whatsapp_snooze_until=getattr(client, "sofia_whatsapp_snooze_until", None),
        services=services,
    )


def invalidate_tenant_cache(to_number: str | None = None) -> None:
    """
    Invalidate tenant cache.
    Pass to_number to invalidate a specific tenant, or None to clear all.
    Called by the admin API after tenant configuration changes.
    """
    if to_number:
        _cache.pop(to_number, None)
        logger.info("tenant_cache_invalidated", scope="single")
    else:
        _cache.clear()
        logger.info("tenant_cache_invalidated", scope="all")
