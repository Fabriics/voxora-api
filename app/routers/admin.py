"""
Admin router — internal management endpoints.

All endpoints require X-Voxora-Admin-Secret header.
Never exposed publicly — only accessible from trusted sources.

Endpoints:
  POST /v1/admin/erasure       — GDPR Art. 17 right to erasure
  GET  /v1/admin/health        — internal health check with DB stats
"""

from __future__ import annotations

import hashlib
import hmac as _hmac
import json
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.logging import get_logger
from app.db import get_session

logger = get_logger(__name__)
router = APIRouter(prefix="/admin", tags=["admin"])


# ── Auth ──────────────────────────────────────────────────────────────────────


def _require_admin(
    x_voxora_admin_secret: str = Header(default="", alias="X-Voxora-Admin-Secret"),
) -> None:
    """
    Verify admin secret. Uses timing-safe comparison.
    Uses voxora_admin_secret — a separate secret from the chat widget secret,
    which is embedded in frontend JS and must not grant admin access.
    """
    expected = getattr(settings, "voxora_admin_secret", "") or ""
    if not expected:
        raise HTTPException(status_code=503, detail="Admin secret not configured")
    if not _hmac.compare_digest(x_voxora_admin_secret, expected):
        raise HTTPException(status_code=401, detail="Invalid admin secret")


# ── Models ────────────────────────────────────────────────────────────────────


class ErasureRequest(BaseModel):
    """
    GDPR Art. 17 — right to erasure request.
    Identifies the data subject by phone number (primary identifier in Voxora).
    Optionally also match by name for additional verification.
    """

    patient_phone: str
    patient_name: str | None = None
    reason: str = "gdpr_erasure_request"


class ErasureResponse(BaseModel):
    ok: bool
    bookings_anonymised: int
    waitlist_deleted: int
    message: str


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.post(
    "/erasure",
    response_model=ErasureResponse,
    summary="GDPR Art. 17 — right to erasure",
    description=(
        "Anonymises all PII for a patient identified by phone number. "
        "Bookings are anonymised (not deleted) to preserve audit trail. "
        "Waitlist entries are fully deleted. "
        "Idempotent: safe to call multiple times."
    ),
)
async def erase_patient_data(
    req: ErasureRequest,
    _auth: None = Depends(_require_admin),
) -> ErasureResponse:
    """
    GDPR right to erasure — anonymises patient PII across all tenants.

    Design decisions:
    - Bookings are anonymised, not deleted: preserves slot history for
      business analytics without retaining personal data.
    - Anonymisation is irreversible: SHA-256 hash, no salt (consistent
      for deduplication), prefixed "erased_" for auditability.
    - Waitlist entries are fully deleted: no business reason to retain.
    - Cross-tenant: searches all tenants (patient may have called multiple).
    - Idempotent: already-anonymised records are skipped.

    Reference: GDPR Art. 17, Recital 65.
    """
    from app.models.tenant import Booking, WaitlistEntry

    now = datetime.now(UTC)
    phone = req.patient_phone.strip()
    bookings_anonymised = 0
    waitlist_deleted = 0

    def _hash(value: str) -> str:
        """
        One-way irreversible anonymisation — HMAC-SHA256 with server secret.

        Uses voxora_admin_secret as the HMAC key so the Italian phone number
        space (~10^10 values, ~34 bits) cannot be enumerated without knowing
        the server secret. Output is 16 hex chars (64 bits) — collision-safe
        for the expected dataset size. Prefixed "erased_" for auditability.

        Idempotent: already-anonymised values are left unchanged.
        """
        if not value or value.startswith("erased_"):
            return value
        _key = (getattr(settings, "voxora_admin_secret", "") or "").encode()
        if not _key:
            # Fallback only if secret is misconfigured: still better than bare SHA-256
            # because it uses meta_wa_app_secret as secondary key.
            _key = (getattr(settings, "meta_wa_app_secret", "") or "voxora-erasure").encode()
        digest = _hmac.new(_key, value.encode(), hashlib.sha256).hexdigest()[:16]
        return f"erased_{digest}"

    logger.info(
        "erasure_request_received",
        phone_suffix=phone[-4:] if len(phone) >= 4 else "****",
        reason=req.reason,
    )

    # ── 1. Anonymise bookings ────────────────────────────────────────────────
    # Cross-tenant query — bypass RLS by not setting app.tenant_id
    # This is intentional: erasure must work across all tenants.
    async with get_session() as session:
        # Search by phone — cross-tenant, no RLS context needed
        stmt = select(Booking).where(Booking.patient_phone == phone)
        if req.patient_name:
            stmt = stmt.where(Booking.patient_name == req.patient_name)

        result = await session.execute(stmt)
        bookings = result.scalars().all()

        for booking in bookings:
            # Skip already anonymised records (idempotent)
            if booking.patient_phone and booking.patient_phone.startswith("erased_"):
                continue
            booking.patient_name = _hash(booking.patient_name or "")
            booking.patient_phone = _hash(booking.patient_phone or "")
            booking.patient_notes = None
            booking.updated_at = now
            bookings_anonymised += 1

    # ── 2. Delete waitlist entries ───────────────────────────────────────────
    async with get_session() as session:
        stmt_wl = select(WaitlistEntry).where(WaitlistEntry.patient_phone == phone)
        if req.patient_name:
            stmt_wl = stmt_wl.where(WaitlistEntry.patient_name == req.patient_name)

        result_wl = await session.execute(stmt_wl)
        entries = result_wl.scalars().all()

        for entry in entries:
            await session.delete(entry)
            waitlist_deleted += 1

    logger.info(
        "erasure_completed",
        bookings_anonymised=bookings_anonymised,
        waitlist_deleted=waitlist_deleted,
        reason=req.reason,
    )

    return ErasureResponse(
        ok=True,
        bookings_anonymised=bookings_anonymised,
        waitlist_deleted=waitlist_deleted,
        message=(
            f"Erasure completed. "
            f"{bookings_anonymised} booking(s) anonymised, "
            f"{waitlist_deleted} waitlist entry/ies deleted."
        ),
    )


@router.get(
    "/health",
    summary="Internal health check with DB stats",
)
async def admin_health(
    _auth: None = Depends(_require_admin),
) -> dict:
    """Returns DB record counts — useful for onboarding verification."""
    from app.models.tenant import Booking, Client, Service, WaitlistEntry

    async with get_session() as session:
        tenants = (await session.execute(select(func.count(Client.id)))).scalar()
        services = (await session.execute(select(func.count(Service.id)))).scalar()
        bookings = (await session.execute(select(func.count(Booking.id)))).scalar()
        waitlist = (await session.execute(select(func.count(WaitlistEntry.id)))).scalar()

    return {
        "ok": True,
        "counts": {
            "tenants": tenants,
            "services": services,
            "bookings": bookings,
            "waitlist_entries": waitlist,
        },
        "timestamp": datetime.now(UTC).isoformat(),
    }


# ── Onboarding models ────────────────────────────────────────────────────────


class ServiceInput(BaseModel):
    name: str
    slug: str
    duration_min: int = 30
    # cal_event_type_id removed (F1 2026-05-04). Internal scheduler replaces Cal.com.
    # The DB column on `services` still exists with NOT NULL — populated with 0
    # via SQLAlchemy default until a future migration drops it.


class OnboardingRequest(BaseModel):
    """Full tenant onboarding payload — creates client and services."""

    # Client fields
    name: str
    slug: str
    to_number: str
    timezone: str = "Europe/Rome"
    business_type: str = "generico"
    owner_phone: str | None = None
    owner_approval_timeout_hours: int = 2
    agent_instructions: str = ""
    opening_hours: str = ""
    # Feature flags
    feature_reminders: bool = True
    feature_owner_approval: bool = False
    feature_waitlist: bool = False
    # Voice channel
    sofia_voice_enabled: bool = True
    sofia_voice_start: str = "00:00"
    sofia_voice_end: str = "23:59"
    sofia_voice_days: str = "everyday"
    voice_number_type: str = "client_forwarding"
    retell_phone_number: str = ""
    # WhatsApp channel
    sofia_whatsapp_enabled: bool = False
    sofia_whatsapp_start: str = "00:00"
    sofia_whatsapp_end: str = "23:59"
    sofia_whatsapp_days: str = "everyday"
    whatsapp_number: str = ""
    whatsapp_number_type: str = "voxora_dedicated"
    # Voiceflow (optional)
    voiceflow_key_ref: str = ""
    voiceflow_project_id: str = ""
    greeting_template: str = ""
    # Calendar integration provider (OAuth happens post-activation)
    calendar_provider: Literal["none", "google", "microsoft"] = "none"
    # Rich intake fields — propagated 1:1 from the public intake form so the
    # admin wizard → /onboarding path has full parity with the intake → approve path.
    notes: str = ""
    contact_name: str = ""
    google_review_url: str = ""
    feature_feedback: bool = False
    feature_patient_recognition: bool = True
    context_rules: dict | None = None
    # Services
    services: list[ServiceInput]
    # cal_api_key removed (F1 2026-05-04) — Cal.com decommissioned.


class OnboardingResponse(BaseModel):
    ok: bool
    tenant_id: str
    slug: str
    services_created: int
    message: str


# ── Onboarding endpoint ───────────────────────────────────────────────────────


@router.post(
    "/onboarding",
    response_model=OnboardingResponse,
    summary="Onboard new tenant — creates client and services",
)
async def onboard_tenant(
    req: OnboardingRequest,
    _auth: None = Depends(_require_admin),
) -> OnboardingResponse:
    """
    Full tenant onboarding in one call:
    1. Create Client record in PostgreSQL
    2. Create Service records
    3. Invalidate tenant cache

    Idempotent on slug: if tenant with same slug exists, returns existing tenant.
    """
    import uuid

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.tenant import Client, Service
    from app.services.tenant import invalidate_tenant_cache

    logger.info("onboarding_started", slug=req.slug, to_number="[REDACTED]")

    async with db_session() as session:
        # Check for existing tenant with same slug or to_number
        existing = (
            await session.execute(
                select(Client).where(
                    (Client.slug == req.slug) | (Client.to_number == req.to_number)
                )
            )
        ).scalar_one_or_none()

        if existing:
            logger.warning("onboarding_tenant_exists", slug=req.slug)
            raise HTTPException(
                status_code=409,
                detail=f"Tenant con slug '{req.slug}' o numero '{req.to_number}' già esistente.",
            )

        # 1. Create client
        client = Client(
            id=uuid.uuid4(),
            name=req.name,
            slug=req.slug,
            to_number=req.to_number,
            timezone=req.timezone,
            is_active=True,
            owner_phone=req.owner_phone,
            owner_approval_timeout_hours=req.owner_approval_timeout_hours,
            feature_reminders=req.feature_reminders,
            feature_owner_approval=req.feature_owner_approval,
            feature_waitlist=req.feature_waitlist,
        )
        # Store extra fields if columns exist
        # Set optional fields that may not exist in older DB versions (hasattr guard)
        optional_fields = [
            "business_type",
            "agent_instructions",
            "opening_hours",
            "sofia_voice_enabled",
            "sofia_voice_start",
            "sofia_voice_end",
            "sofia_voice_days",
            "voice_number_type",
            "retell_phone_number",
            "sofia_whatsapp_enabled",
            "sofia_whatsapp_start",
            "sofia_whatsapp_end",
            "sofia_whatsapp_days",
            "whatsapp_number",
            "whatsapp_number_type",
            "voiceflow_key_ref",
            "voiceflow_project_id",
            "greeting_template",
            # Rich intake-parity fields
            "feature_feedback",
            "feature_patient_recognition",
            "google_review_url",
            "context_rules",
            "notes",
            "contact_name",
        ]
        for field in optional_fields:
            val = getattr(req, field, None)
            if val is not None and val != "" and hasattr(client, field):
                setattr(client, field, val)

        session.add(client)
        await session.flush()  # get client.id

        # 2. Create services
        services_created = 0
        for svc in req.services:
            service = Service(
                id=uuid.uuid4(),
                tenant_id=client.id,
                name=svc.name,
                slug=svc.slug,
                cal_event_type_id=0,  # F1: Cal.com decommissioned, kept for DB NOT NULL constraint.
                duration_min=svc.duration_min,
                is_active=True,
            )
            session.add(service)
            services_created += 1

    # 3. Invalidate tenant cache
    invalidate_tenant_cache(req.to_number)

    # 4. Create CalendarIntegration pending row if a provider was selected.
    #    OAuth authorization is completed later from the calendars panel.
    if req.calendar_provider in ("google", "microsoft"):
        try:
            from sqlalchemy import select as sa_select

            from app.models.scheduler import CalendarIntegration

            async with db_session() as session:
                exists = (
                    await session.execute(
                        sa_select(CalendarIntegration).where(
                            CalendarIntegration.tenant_id == client.id,
                            CalendarIntegration.provider == req.calendar_provider,
                        )
                    )
                ).scalar_one_or_none()
                if not exists:
                    session.add(
                        CalendarIntegration(
                            tenant_id=client.id,
                            provider=req.calendar_provider,
                            is_active=False,  # pending OAuth
                        )
                    )
            logger.info(
                "onboarding_calendar_integration_created",
                tenant_id=str(client.id),
                provider=req.calendar_provider,
            )
        except Exception as exc:
            logger.warning("onboarding_calendar_integration_failed", error=str(exc))

    logger.info(
        "onboarding_completed",
        tenant_id=str(client.id),
        slug=req.slug,
        services=services_created,
    )

    return OnboardingResponse(
        ok=True,
        tenant_id=str(client.id),
        slug=req.slug,
        services_created=services_created,
        message=f"Tenant '{req.name}' attivato con {services_created} servizi.",
    )


"""
Additional admin endpoints — appended to admin.py.

New endpoints:
  GET  /v1/admin/dashboard             — KPI + trends (admin auth)
  GET  /v1/admin/pending-clients       — list pending onboarding requests (admin auth)
  POST /v1/admin/pending-clients/{id}/complete  — mark as handled
  POST /v1/public/onboarding-request   — client form submission (public, no auth)
"""

# ── Dashboard models ──────────────────────────────────────────────────────────


class TrendPoint(BaseModel):
    date: str
    confirmed: int
    cancelled: int
    reserved: int


class TenantStat(BaseModel):
    name: str
    slug: str
    bookings: int
    confirmed: int
    cancellation_rate: float


class DashboardResponse(BaseModel):
    kpis: dict
    trend_30d: list[TrendPoint]
    by_status: dict
    by_channel: dict = {}
    by_tenant: list[TenantStat]
    recent_activity: list[dict]
    system: dict


# ── Dashboard endpoint ────────────────────────────────────────────────────────


@router.get(
    "/dashboard",
    response_model=DashboardResponse,
    summary="Dashboard KPI and trends",
)
async def get_dashboard(
    _auth: None = Depends(_require_admin),
) -> DashboardResponse:
    """
    Returns aggregated metrics for the admin dashboard:
    - KPI cards (tenants, bookings, rates)
    - 30-day booking trend
    - Distribution by status
    - Per-tenant stats
    - Recent activity (anonymised)
    """
    from datetime import timedelta

    from sqlalchemy import case, func, select, text

    from app.models.tenant import Booking, Client, WaitlistEntry

    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days_30_ago = now - timedelta(days=30)

    async with get_session() as session:
        # --- KPIs ---
        tenants_active = (
            await session.execute(select(func.count(Client.id)).where(Client.is_active.is_(True)))
        ).scalar() or 0

        bookings_month = (
            await session.execute(
                select(func.count(Booking.id)).where(
                    Booking.created_at >= month_start,
                    Booking.status.in_(["confirmed", "cancelled", "reserved"]),
                )
            )
        ).scalar() or 0

        bookings_today = (
            await session.execute(
                select(func.count(Booking.id)).where(Booking.created_at >= today_start)
            )
        ).scalar() or 0

        confirmed_month = (
            await session.execute(
                select(func.count(Booking.id)).where(
                    Booking.created_at >= month_start, Booking.status == "confirmed"
                )
            )
        ).scalar() or 0

        cancelled_month = (
            await session.execute(
                select(func.count(Booking.id)).where(
                    Booking.created_at >= month_start, Booking.status == "cancelled"
                )
            )
        ).scalar() or 0

        waitlist_total = (await session.execute(select(func.count(WaitlistEntry.id)))).scalar() or 0

        # Confirmation rate
        total_closed = confirmed_month + cancelled_month
        confirmation_rate = round(
            (confirmed_month / total_closed * 100) if total_closed > 0 else 0, 1
        )

        # --- Status distribution (all time) ---
        status_counts = (
            await session.execute(
                select(Booking.status, func.count(Booking.id)).group_by(Booking.status)
            )
        ).all()
        by_status = {row[0]: row[1] for row in status_counts}

        # --- Channel distribution ---
        channel_counts = (
            await session.execute(
                select(Booking.channel, func.count(Booking.id)).group_by(Booking.channel)
            )
        ).all()
        by_channel = {(row[0] or "unknown"): row[1] for row in channel_counts}

        # --- 30-day trend ---
        trend_rows = (
            await session.execute(
                text("""
                SELECT
                    date_trunc('day', created_at AT TIME ZONE 'UTC') AS day,
                    status,
                    COUNT(*) as cnt
                FROM bookings
                WHERE created_at >= :since
                GROUP BY day, status
                ORDER BY day ASC
            """),
                {"since": days_30_ago},
            )
        ).all()

        # Build trend dict
        trend_map: dict[str, dict] = {}
        for row in trend_rows:
            day_str = (
                row[0].strftime("%Y-%m-%d") if hasattr(row[0], "strftime") else str(row[0])[:10]
            )
            if day_str not in trend_map:
                trend_map[day_str] = {"confirmed": 0, "cancelled": 0, "reserved": 0}
            status = row[1] if row[1] in ("confirmed", "cancelled", "reserved") else "reserved"
            trend_map[day_str][status] = trend_map[day_str].get(status, 0) + row[2]

        # Fill missing days
        trend_30d = []
        for i in range(30):
            d = (days_30_ago + timedelta(days=i)).strftime("%Y-%m-%d")
            entry = trend_map.get(d, {"confirmed": 0, "cancelled": 0, "reserved": 0})
            trend_30d.append(TrendPoint(date=d, **entry))

        # --- Per-tenant stats ---
        tenant_stats_raw = (
            await session.execute(
                select(
                    Client.name,
                    Client.slug,
                    func.count(Booking.id).label("total"),
                    func.sum(case((Booking.status == "confirmed", 1), else_=0)).label("conf"),
                    func.sum(case((Booking.status == "cancelled", 1), else_=0)).label("canc"),
                )
                .outerjoin(Booking, Booking.tenant_id == Client.id)
                .where(Client.is_active.is_(True))
                .group_by(Client.id, Client.name, Client.slug)
                .order_by(func.count(Booking.id).desc())
                .limit(10)
            )
        ).all()

        by_tenant = []
        for row in tenant_stats_raw:
            total = row[2] or 0
            conf = row[3] or 0
            canc = row[4] or 0
            closed = conf + canc
            canc_rate = round((canc / closed * 100) if closed > 0 else 0, 1)
            by_tenant.append(
                TenantStat(
                    name=row[0],
                    slug=row[1],
                    bookings=total,
                    confirmed=conf,
                    cancellation_rate=canc_rate,
                )
            )

        # --- Recent activity (anonymised) ---
        recent_rows = (
            await session.execute(
                select(
                    Booking.status,
                    Booking.start_iso_utc,
                    Booking.created_at,
                    Booking.channel,
                    Client.name.label("tenant_name"),
                )
                .join(Client, Booking.tenant_id == Client.id)
                .order_by(Booking.created_at.desc())
                .limit(20)
            )
        ).all()

        recent_activity = [
            {
                "status": r[0],
                "start": r[1].isoformat() if r[1] else None,
                "created": r[2].isoformat() if r[2] else None,
                "channel": r[3],
                "tenant": r[4],
            }
            for r in recent_rows
        ]

    return DashboardResponse(
        kpis={
            "tenants_active": tenants_active,
            "bookings_month": bookings_month,
            "bookings_today": bookings_today,
            "confirmed_month": confirmed_month,
            "cancelled_month": cancelled_month,
            "confirmation_rate": confirmation_rate,
            "waitlist_total": waitlist_total,
        },
        trend_30d=trend_30d,
        by_status=by_status,
        by_channel=by_channel,
        by_tenant=by_tenant,
        recent_activity=recent_activity,
        system={
            "api_url": "online",
            "db": "online",
        },
    )


# ── Pending clients (Redis-backed) ────────────────────────────────────────────


class PendingClientRequest(BaseModel):
    """Submitted by the public client form."""

    # Contact info
    referente_nome: str = Field(..., max_length=200)
    referente_telefono: str = Field(..., max_length=30)
    referente_email: str = Field("", max_length=254)
    # Studio info
    studio_nome: str = Field(..., max_length=200)
    studio_telefono: str = Field(..., max_length=30)  # will become to_number
    studio_tipo: str = Field("generico", max_length=50)
    studio_orari: str = Field("", max_length=500)
    studio_indirizzo: str = Field("", max_length=300)
    # Sofia instructions
    note_sofia: str = Field("", max_length=2000)
    # Privacy consent
    privacy_consent: bool = False


class PendingClientResponse(BaseModel):
    ok: bool
    request_id: str
    message: str


@router.get(
    "/pending-clients",
    summary="List pending onboarding requests (from client form)",
)
async def list_pending_clients(
    _auth: None = Depends(_require_admin),
) -> list[dict]:
    """List all pending onboarding requests submitted via the public client form."""
    import redis.asyncio as aioredis

    from app.core.config import settings

    try:
        r = aioredis.from_url(settings.redis_url)
        keys = await r.keys("onboarding:request:*")
        results = []
        for key in keys:
            raw = await r.get(key)
            if raw:
                data = json.loads(raw)
                results.append(data)
        await r.aclose()
        # Sort by submitted_at desc
        results.sort(key=lambda x: x.get("submitted_at", ""), reverse=True)
        return results
    except Exception as e:
        logger.error("pending_clients_fetch_failed", error=str(e))
        return []


@router.post(
    "/pending-clients/{request_id}/complete",
    summary="Mark pending onboarding request as handled",
)
async def complete_pending_client(
    request_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    """Mark a pending onboarding request as handled (removes from queue)."""
    import redis.asyncio as aioredis

    from app.core.config import settings

    r = aioredis.from_url(settings.redis_url)
    await r.delete(f"onboarding:request:{request_id}")
    await r.aclose()
    return {"ok": True, "request_id": request_id}


# ── Public client form endpoint ───────────────────────────────────────────────
# Note: this router is registered at /v1/public — add to main.py:
#   from app.routers import admin, public as public_router
#   app.include_router(public_router.router, prefix="/v1")

# For simplicity, we add a /public prefix route here under admin router
# with no auth requirement. Alternative: create app/routers/public.py


@router.post(
    "/public/onboarding-request",
    response_model=PendingClientResponse,
    summary="[PUBLIC] Submit onboarding request from client form",
    include_in_schema=True,
)
async def public_onboarding_request(
    req: PendingClientRequest,
) -> PendingClientResponse:
    """
    Public endpoint — no auth required.
    Receives onboarding request from the client form and stores in Redis queue.
    Admin sees it in the Pending Clients section.
    TTL: 30 days.
    """
    import uuid as uuid_mod

    import redis.asyncio as aioredis

    from app.core.config import settings

    if not req.privacy_consent:
        raise HTTPException(status_code=422, detail="Consenso privacy obbligatorio")

    request_id = str(uuid_mod.uuid4())
    payload = {
        "request_id": request_id,
        "submitted_at": datetime.now(UTC).isoformat(),
        "status": "pending",
        **req.model_dump(),
    }

    try:
        r = aioredis.from_url(settings.redis_url)
        await r.setex(
            f"onboarding:request:{request_id}",
            60 * 60 * 24 * 30,  # 30 days TTL
            json.dumps(payload),
        )
        await r.aclose()
    except Exception as e:
        logger.error("public_onboarding_redis_failed", error=str(e))
        # Don't fail — log and continue

    logger.info("public_onboarding_request_received", request_id=request_id)

    return PendingClientResponse(
        ok=True,
        request_id=request_id,
        message="Richiesta ricevuta! Ti contatteremo entro 24 ore per completare la configurazione.",
    )


# ── INTAKE (client submission) ────────────────────────────────────────────────

# ── Channel input models ──────────────────────────────────────────────────────


class VoiceChannelInput(BaseModel):
    """Voice channel configuration from the intake wizard."""

    enabled: bool = False


class WhatsAppChannelInput(BaseModel):
    """WhatsApp channel configuration from the intake wizard."""

    enabled: bool = False
    mode: Literal["byo", "owned"] | None = None

    @model_validator(mode="after")
    def _mode_required_when_enabled(self) -> WhatsAppChannelInput:
        if self.enabled and self.mode not in ("byo", "owned"):
            raise ValueError("WhatsApp mode must be 'byo' or 'owned' when WhatsApp is enabled")
        return self


class ChannelsInput(BaseModel):
    """
    Channel selection submitted from the intake wizard.
    At least one channel must be enabled; validated downstream.
    """

    voice: VoiceChannelInput = Field(default_factory=VoiceChannelInput)
    whatsapp: WhatsAppChannelInput = Field(default_factory=WhatsAppChannelInput)


class IntakeRequest(BaseModel):
    business_name: str = Field(..., max_length=200)
    business_type: str = Field("generico", max_length=50)
    contact_name: str = Field(..., max_length=200)
    contact_phone: str = Field(..., max_length=30)  # owner phone E.164
    voxora_phone: str = Field(..., max_length=30)  # number patients will call
    opening_hours: str = Field("", max_length=500)
    agent_instructions: str = Field("", max_length=5000)
    notes: str = Field("", max_length=2000)
    # Feature configurabili dal cliente nel wizard
    context_rules: dict | None = None  # note_operative, vincoli_servizio, faq
    feature_feedback: bool = False
    google_review_url: str = Field("", max_length=500)  # URL recensione
    feature_patient_recognition: bool = True
    feature_waitlist: bool = True
    feature_reminders: bool = True
    # Calendar integration — provider chosen at intake
    calendar_provider: Literal["none", "google", "microsoft"] = "none"
    # Channel selection — typed model enforces valid values at the boundary
    channels: ChannelsInput | None = None
    # Services configured by the client during intake (name + duration).
    # If empty, the approve step falls back to a single "Servizio base".
    services: list[ServiceInput] | None = None


class IntakeResponse(BaseModel):
    ok: bool
    intake_id: str
    message: str


@router.post(
    "/intake", response_model=IntakeResponse, summary="Client self-service intake form submission"
)
async def submit_intake(req: IntakeRequest) -> IntakeResponse:
    """
    Public endpoint — no auth required.
    Called from the client-facing intake_form.html.
    Rate-limited by the IP-level middleware (100 req/min).
    The admin secret is NOT required here — clients don't have it.
    """
    """Store intake from client form. Reviewed in admin panel before activation."""
    import uuid
    from datetime import datetime

    from app.db import get_session as db_session

    intake_id = str(uuid.uuid4())
    async with db_session() as session:
        from sqlalchemy import text

        await session.execute(
            text("""
            INSERT INTO admin_intakes (id, data, status, created_at)
            VALUES (:id, :data, 'pending', :now)
        """),
            {"id": intake_id, "data": json.dumps(req.model_dump()), "now": datetime.now(UTC)},
        )
    logger.info("intake_received", intake_id=intake_id, business=req.business_name)
    return IntakeResponse(
        ok=True, intake_id=intake_id, message="Richiesta ricevuta. Ti contatteremo entro 24 ore."
    )


@router.get("/intakes", summary="List pending client intake submissions")
async def list_intakes(_auth: None = Depends(_require_admin)) -> dict:
    """Returns all pending intake submissions ordered by date."""
    from sqlalchemy import text

    from app.db import get_session as db_session

    async with db_session() as session:
        rows = (
            await session.execute(
                text("""
            SELECT id, data, status, created_at FROM admin_intakes ORDER BY created_at DESC LIMIT 50
        """)
            )
        ).fetchall()
    return {
        "ok": True,
        "intakes": [
            {
                "id": r[0],
                **json.loads(r[1]),
                "status": r[2],
                "created_at": r[3].isoformat() if r[3] else None,
            }
            for r in rows
        ],
    }


@router.patch("/intakes/{intake_id}", summary="Update intake status")
async def update_intake_status(
    intake_id: str, status: str, _auth: None = Depends(_require_admin)
) -> dict:
    from sqlalchemy import text

    from app.db import get_session as db_session

    async with db_session() as session:
        await session.execute(
            text("UPDATE admin_intakes SET status=:s WHERE id=:id"), {"s": status, "id": intake_id}
        )
    return {"ok": True}


@router.post(
    "/intakes/{intake_id}/approve", summary="Approve intake and create tenant from submitted data"
)
async def approve_intake_create_tenant(
    intake_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    """
    One-click promotion: legge l'intake, deriva gli input, crea il tenant.
    Applica context_rules, feature_feedback, google_review_url, feature_patient_recognition
    DOPO la creazione via PATCH (OnboardingRequest non li include ancora).
    """
    import re
    import uuid as _uuid

    from sqlalchemy import select, text

    from app.db import get_session as db_session
    from app.models.tenant import Client
    from app.services.tenant import invalidate_tenant_cache

    # 1) leggi intake
    async with db_session() as session:
        row = (
            await session.execute(
                text("SELECT data, status FROM admin_intakes WHERE id=:id"), {"id": intake_id}
            )
        ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Intake non trovato")
    if row[1] == "approved":
        raise HTTPException(status_code=409, detail="Intake già approvato")

    data = json.loads(row[0]) if isinstance(row[0], str) else row[0]

    # 2) deriva slug da business_name
    raw_slug = data.get("business_name", "").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw_slug).strip("-")[:50] or f"cliente-{intake_id[:8]}"

    # 3) costruisci OnboardingRequest minimale
    # Servizi: usa quelli del wizard se presenti, altrimenti fallback "Servizio base"
    raw_services = data.get("services") or []
    if raw_services:
        services_for_onboarding = []
        for s in raw_services:
            try:
                name = (s.get("name") or "").strip()
                if not name:
                    continue
                slug = (s.get("slug") or "").strip()
                if not slug:
                    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50] or "servizio"
                services_for_onboarding.append(
                    ServiceInput(
                        name=name,
                        slug=slug,
                        duration_min=int(s.get("duration_min") or 30),
                    )
                )
            except (AttributeError, ValueError, TypeError):
                continue
        if not services_for_onboarding:
            services_for_onboarding = [
                ServiceInput(name="Servizio base", slug="servizio-base", duration_min=30)
            ]
    else:
        services_for_onboarding = [
            ServiceInput(name="Servizio base", slug="servizio-base", duration_min=30)
        ]

    onboarding_payload = OnboardingRequest(
        name=data.get("business_name", "").strip(),
        slug=slug,
        to_number=data.get("voxora_phone", "").strip(),
        timezone="Europe/Rome",
        business_type=data.get("business_type", "generico"),
        owner_phone=data.get("contact_phone", "").strip(),
        agent_instructions=data.get("agent_instructions", ""),
        opening_hours=data.get("opening_hours", ""),
        feature_reminders=bool(data.get("feature_reminders", True)),
        feature_waitlist=bool(data.get("feature_waitlist", True)),
        feature_owner_approval=False,
        calendar_provider=data.get("calendar_provider", "none") or "none",
        services=services_for_onboarding,
    )

    # 4) crea tenant usando la funzione esistente
    try:
        response = await onboard_tenant(onboarding_payload, _auth=None)
    except HTTPException as exc:
        if exc.status_code == 409:
            # Già esistente: recupera il tenant per applicare i campi rimanenti
            async with db_session() as session:
                existing = (
                    await session.execute(select(Client).where(Client.slug == slug))
                ).scalar_one_or_none()
            if not existing:
                raise
            tenant_id = str(existing.id)
        else:
            raise
    else:
        tenant_id = response.tenant_id

    # 5) applica i campi aggiuntivi (context_rules, feedback, patient recognition)
    extra_updates = {}
    if data.get("context_rules"):
        extra_updates["context_rules"] = data["context_rules"]
    if data.get("feature_feedback") is not None:
        extra_updates["feature_feedback"] = bool(data["feature_feedback"])
    if data.get("google_review_url"):
        extra_updates["google_review_url"] = data["google_review_url"]
    if data.get("feature_patient_recognition") is not None:
        extra_updates["feature_patient_recognition"] = bool(data["feature_patient_recognition"])

    if extra_updates:
        async with db_session() as session:
            try:
                tid = _uuid.UUID(tenant_id)
            except ValueError:
                tid = None
            if tid:
                client = (
                    await session.execute(select(Client).where(Client.id == tid))
                ).scalar_one_or_none()
                if client:
                    for field, val in extra_updates.items():
                        if hasattr(client, field):
                            setattr(client, field, val)
                    session.add(client)

    # 6) crea CalendarIntegration pending se il cliente ha scelto un provider
    calendar_provider = data.get("calendar_provider", "none") or "none"
    if calendar_provider in ("google", "microsoft"):
        try:
            from sqlalchemy import select as sa_select

            from app.models.scheduler import CalendarIntegration

            async with db_session() as session:
                tid = _uuid.UUID(tenant_id)
                exists = (
                    await session.execute(
                        sa_select(CalendarIntegration).where(
                            CalendarIntegration.tenant_id == tid,
                            CalendarIntegration.provider == calendar_provider,
                        )
                    )
                ).scalar_one_or_none()
                if not exists:
                    session.add(
                        CalendarIntegration(
                            tenant_id=tid,
                            provider=calendar_provider,
                            is_active=False,  # pending OAuth — not yet connected
                        )
                    )
            logger.info(
                "intake_calendar_integration_created",
                intake_id=intake_id,
                tenant_id=tenant_id,
                provider=calendar_provider,
            )
        except Exception as exc:
            logger.warning("intake_calendar_integration_failed", error=str(exc))

    # 7) gestisci canali WhatsApp da intake
    # Re-validate channels through Pydantic at approval time — even if the stored
    # JSON was validated at submit time, this ensures integrity regardless of how
    # the intake reached the DB (e.g., manual insert, migration, future import).
    _raw_channels = data.get("channels") or {}
    try:
        channels_obj = ChannelsInput(**_raw_channels) if _raw_channels else ChannelsInput()
    except Exception:
        channels_obj = ChannelsInput()  # malformed stored data → treat as no channels

    wa_enabled = channels_obj.whatsapp.enabled
    wa_mode = channels_obj.whatsapp.mode  # Literal["byo", "owned"] | None — already validated

    tasks_created: list[str] = []
    if wa_enabled and wa_mode in ("byo", "owned"):
        # Mappa selezione wizard → colonne backend
        db_wa_mode = "coexistence" if wa_mode == "byo" else "owned_by_voxora"
        db_wa_owned_by = "client" if wa_mode == "byo" else "voxora"

        try:
            from app.models.tenant import AdminTask
            from app.models.tenant import Client as _Client

            async with db_session() as session:
                tid = _uuid.UUID(tenant_id)
                client_obj = (
                    await session.execute(select(_Client).where(_Client.id == tid))
                ).scalar_one_or_none()
                if client_obj:
                    # Salva la modalità WhatsApp scelta; whatsapp_enabled resta False
                    # finché il phone_number_id non viene registrato via POST /connect
                    client_obj.whatsapp_mode = db_wa_mode
                    client_obj.whatsapp_owned_by = db_wa_owned_by
                    session.add(client_obj)

                # Crea task operativo per il team admin
                if wa_mode == "byo":
                    task = AdminTask(
                        tenant_id=tid,
                        task_type="wa_send_signup",
                        title=f"Invia link Embedded Signup — {data.get('business_name','')}",
                        description=(
                            f"Il cliente ha scelto WhatsApp BYO (numero esistente).\n"
                            f"Contatto: {data.get('contact_name','')} "
                            f"({data.get('contact_phone','')}).\n"
                            f"Inviare il link Meta Embedded Signup e guidare il cliente "
                            f"nel collegamento del numero WhatsApp Business."
                        ),
                    )
                else:  # owned
                    task = AdminTask(
                        tenant_id=tid,
                        task_type="wa_acquire_number",
                        title=f"Acquisto numero WA dedicato — {data.get('business_name','')}",
                        description=(
                            f"Il cliente ha scelto WhatsApp Voxora-owned (numero dedicato).\n"
                            f"Contatto: {data.get('contact_name','')} "
                            f"({data.get('contact_phone','')}).\n"
                            f"1. Acquistare numero italiano su MessageNet.\n"
                            f"2. Registrare il numero su Meta Cloud API (WABA).\n"
                            f"3. Salvare phone_number_id via POST /whatsapp/connect."
                        ),
                    )
                session.add(task)
                tasks_created.append(task.task_type)

            logger.info(
                "intake_whatsapp_channel_configured",
                intake_id=intake_id,
                tenant_id=tenant_id,
                wa_mode=db_wa_mode,
                task_type=tasks_created,
            )
        except Exception as exc:
            logger.warning("intake_whatsapp_channel_failed", error=str(exc))

    # 8) marca intake come approvato
    async with db_session() as session:
        await session.execute(
            text("UPDATE admin_intakes SET status='approved' WHERE id=:id"), {"id": intake_id}
        )

    # 9) invalida cache tenant
    invalidate_tenant_cache(onboarding_payload.to_number)

    logger.info("intake_approved", intake_id=intake_id, tenant_id=tenant_id, slug=slug)
    return {
        "ok": True,
        "tenant_id": tenant_id,
        "slug": slug,
        "calendar_provider": calendar_provider,
        "applied_extras": list(extra_updates.keys()),
        "wa_tasks_created": tasks_created,
    }


# ══════════════════════════════════════════════════════════════════════════════
#  ADMIN TASKS
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/tasks", summary="List admin operational tasks")
async def list_admin_tasks(
    status: str | None = None,
    tenant_id: str | None = None,
    limit: int = 100,
    _auth: None = Depends(_require_admin),
) -> dict:
    """
    Returns admin tasks ordered by creation time (newest first).
    Optional filters: status, tenant_id.
    """
    import uuid as _uuid_mod

    from sqlalchemy import select as _sel

    from app.models.tenant import AdminTask

    stmt = _sel(AdminTask).order_by(AdminTask.created_at.desc()).limit(limit)
    if status:
        stmt = stmt.where(AdminTask.status == status)
    if tenant_id:
        try:
            tid = _uuid_mod.UUID(tenant_id)
            stmt = stmt.where(AdminTask.tenant_id == tid)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid tenant_id format")

    async with get_session() as session:
        tasks = (await session.execute(stmt)).scalars().all()

    return {
        "ok": True,
        "tasks": [
            {
                "id": str(t.id),
                "tenant_id": str(t.tenant_id),
                "task_type": t.task_type,
                "status": t.status,
                "title": t.title,
                "description": t.description,
                "assigned_to": t.assigned_to,
                "created_at": t.created_at.isoformat(),
                "completed_at": t.completed_at.isoformat() if t.completed_at else None,
            }
            for t in tasks
        ],
        "total": len(tasks),
    }


class _TaskUpdate(BaseModel):
    status: str
    assigned_to: str | None = None

    @property
    def valid_statuses(self):
        return ("pending", "in_progress", "done", "cancelled")


@router.patch("/tasks/{task_id}", summary="Update admin task status")
async def update_admin_task(
    task_id: str,
    body: _TaskUpdate,
    _auth: None = Depends(_require_admin),
) -> dict:
    """
    Update task status (and optionally assigned_to).
    Sets completed_at automatically when status=done|cancelled.
    """
    import uuid as _uuid_mod

    from sqlalchemy import select as _sel

    from app.models.tenant import AdminTask

    valid = ("pending", "in_progress", "done", "cancelled")
    if body.status not in valid:
        raise HTTPException(status_code=422, detail=f"status must be one of: {', '.join(valid)}")

    try:
        tid = _uuid_mod.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid task_id format")

    async with get_session() as session:
        task = (
            await session.execute(_sel(AdminTask).where(AdminTask.id == tid))
        ).scalar_one_or_none()

        if not task:
            raise HTTPException(status_code=404, detail="Task non trovato")

        task.status = body.status
        if body.assigned_to is not None:
            task.assigned_to = body.assigned_to
        if body.status in ("done", "cancelled") and task.completed_at is None:
            task.completed_at = datetime.now(UTC)
        elif body.status in ("pending", "in_progress"):
            task.completed_at = None  # reopen
        session.add(task)
        await session.commit()

    logger.info("admin_task_updated", task_id=task_id, status=body.status)
    return {
        "ok": True,
        "task_id": task_id,
        "status": body.status,
        "completed_at": task.completed_at.isoformat() if task.completed_at else None,
    }


@router.get("/tenants", summary="List all active tenants")
async def list_tenants(_auth: None = Depends(_require_admin)) -> dict:
    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.tenant import Client, Service

    async with db_session() as session:
        clients = (
            (await session.execute(select(Client).order_by(Client.created_at.desc())))
            .scalars()
            .all()
        )
        result = []
        for c in clients:
            svcs = (
                (await session.execute(select(Service).where(Service.tenant_id == c.id)))
                .scalars()
                .all()
            )
            result.append(
                {
                    "id": str(c.id),
                    "name": c.name,
                    "slug": c.slug,
                    "to_number": c.to_number,
                    "timezone": c.timezone,
                    "is_active": c.is_active,
                    "owner_phone": c.owner_phone,
                    "business_type": getattr(c, "business_type", None),
                    "agent_instructions": getattr(c, "agent_instructions", None),
                    "opening_hours": getattr(c, "opening_hours", None),
                    "greeting_template": getattr(c, "greeting_template", None),
                    "owner_approval_timeout_hours": getattr(c, "owner_approval_timeout_hours", 2),
                    "feature_reminders": c.feature_reminders,
                    "feature_owner_approval": c.feature_owner_approval,
                    "feature_waitlist": c.feature_waitlist,
                    "feature_feedback": getattr(c, "feature_feedback", False),
                    "feature_patient_recognition": getattr(c, "feature_patient_recognition", True),
                    "google_review_url": getattr(c, "google_review_url", None),
                    "context_rules": getattr(c, "context_rules", None),
                    "sofia_voice_enabled": getattr(c, "sofia_voice_enabled", True),
                    "sofia_voice_start": getattr(c, "sofia_voice_start", None),
                    "sofia_voice_end": getattr(c, "sofia_voice_end", None),
                    "sofia_voice_days": getattr(c, "sofia_voice_days", None),
                    "voice_number_type": getattr(c, "voice_number_type", None),
                    "retell_phone_number": getattr(c, "retell_phone_number", None),
                    "sofia_whatsapp_enabled": getattr(c, "sofia_whatsapp_enabled", False),
                    "sofia_whatsapp_start": getattr(c, "sofia_whatsapp_start", None),
                    "sofia_whatsapp_end": getattr(c, "sofia_whatsapp_end", None),
                    "sofia_whatsapp_days": getattr(c, "sofia_whatsapp_days", None),
                    "whatsapp_number": getattr(c, "whatsapp_number", None),
                    "whatsapp_number_type": getattr(c, "whatsapp_number_type", None),
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                    "services": [
                        {
                            "name": s.name,
                            "slug": s.slug,
                            "duration_min": s.duration_min,
                            "is_active": s.is_active,
                        }
                        for s in svcs
                    ],
                }
            )
    return {"ok": True, "tenants": result}


# ── PATCH /v1/admin/tenants/{tenant_id} — aggiorna tenant esistente ───────────


class TenantUpdateRequest(BaseModel):
    name: str | None = None
    owner_phone: str | None = None
    owner_approval_timeout_hours: int | None = None
    timezone: str | None = None
    business_type: str | None = None
    agent_instructions: str | None = None
    opening_hours: str | None = None
    greeting_template: str | None = None
    is_active: bool | None = None
    feature_reminders: bool | None = None
    feature_owner_approval: bool | None = None
    feature_waitlist: bool | None = None
    feature_feedback: bool | None = None
    feature_patient_recognition: bool | None = None
    google_review_url: str | None = None
    context_rules: dict | None = None
    sofia_voice_enabled: bool | None = None
    sofia_voice_start: str | None = None
    sofia_voice_end: str | None = None
    sofia_voice_days: str | None = None
    voice_number_type: str | None = None
    retell_phone_number: str | None = None
    sofia_whatsapp_enabled: bool | None = None
    sofia_whatsapp_start: str | None = None
    sofia_whatsapp_end: str | None = None
    sofia_whatsapp_days: str | None = None
    whatsapp_number: str | None = None
    whatsapp_number_type: str | None = None


@router.patch("/tenants/{tenant_id}", summary="Update existing tenant fields")
async def update_tenant(
    tenant_id: str,
    req: TenantUpdateRequest,
    _auth: None = Depends(_require_admin),
) -> dict:
    import uuid as _uuid

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.tenant import Client
    from app.services.tenant import invalidate_tenant_cache

    async with db_session() as session:
        try:
            tid = _uuid.UUID(tenant_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid tenant_id format")

        client = (
            await session.execute(select(Client).where(Client.id == tid))
        ).scalar_one_or_none()

        if not client:
            raise HTTPException(status_code=404, detail="Tenant not found")

        # Update only provided fields
        updatable = [
            "name",
            "owner_phone",
            "owner_approval_timeout_hours",
            "timezone",
            "business_type",
            "agent_instructions",
            "opening_hours",
            "greeting_template",
            "is_active",
            "feature_reminders",
            "feature_owner_approval",
            "feature_waitlist",
            "feature_feedback",
            "feature_patient_recognition",
            "google_review_url",
            "context_rules",
            "sofia_voice_enabled",
            "sofia_voice_start",
            "sofia_voice_end",
            "sofia_voice_days",
            "voice_number_type",
            "retell_phone_number",
            "sofia_whatsapp_enabled",
            "sofia_whatsapp_start",
            "sofia_whatsapp_end",
            "sofia_whatsapp_days",
            "whatsapp_number",
            "whatsapp_number_type",
        ]
        updated = []
        for field in updatable:
            val = getattr(req, field, None)
            if val is not None and hasattr(client, field):
                setattr(client, field, val)
                updated.append(field)

        to_number = client.to_number
        session.add(client)  # explicitly mark as dirty — ensures flush/commit

    invalidate_tenant_cache(to_number)
    logger.info("tenant_updated", tenant_id=tenant_id, fields=updated)
    return {"ok": True, "tenant_id": tenant_id, "updated_fields": updated}


# ── DELETE /v1/admin/tenants/{tenant_id} ─────────────────────────────────────


@router.delete("/tenants/{tenant_id}", summary="Delete tenant and all related data")
async def delete_tenant(
    tenant_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    """
    Permanently deletes a tenant and all associated data:
    services, bookings, reservations, waitlist entries.
    This operation cannot be undone.
    """
    import uuid as _uuid

    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.tenant import Booking, Client, Reservation, Service, WaitlistEntry
    from app.services.tenant import invalidate_tenant_cache

    async with db_session() as session:
        try:
            tid = _uuid.UUID(tenant_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid tenant_id format")

        client = (
            await session.execute(select(Client).where(Client.id == tid))
        ).scalar_one_or_none()

        if not client:
            raise HTTPException(status_code=404, detail="Tenant not found")

        to_number = client.to_number
        name = client.name

        # Delete in order (FK constraints)
        await session.execute(sa_delete(WaitlistEntry).where(WaitlistEntry.tenant_id == tid))
        await session.execute(sa_delete(Reservation).where(Reservation.tenant_id == tid))
        await session.execute(sa_delete(Booking).where(Booking.tenant_id == tid))
        await session.execute(sa_delete(Service).where(Service.tenant_id == tid))
        await session.execute(sa_delete(Client).where(Client.id == tid))

    invalidate_tenant_cache(to_number)
    logger.info("tenant_deleted", tenant_id=tenant_id, name=name)
    return {"ok": True, "deleted": name}


# ── GET /v1/admin/logs — log interazioni recenti ──────────────────────────────


@router.get("/logs", summary="Recent interaction logs (bookings + sessions)")
async def get_logs(
    tenant_slug: str | None = None,
    channel: str | None = None,
    status: str | None = None,
    limit: int = 100,
    _auth: None = Depends(_require_admin),
) -> dict:
    from sqlalchemy import desc, select

    from app.db import get_session as db_session
    from app.models.tenant import Booking, Client, Service

    if limit > 500:
        limit = 500

    async with db_session() as session:
        stmt = (
            select(
                Booking,
                Client.name.label("tenant_name"),
                Client.slug.label("tenant_slug"),
                Service.name.label("service_name"),
            )
            .join(Client, Booking.tenant_id == Client.id)
            .outerjoin(Service, Booking.service_id == Service.id)
            .order_by(desc(Booking.created_at))
            .limit(limit)
        )
        if tenant_slug:
            stmt = stmt.where(Client.slug == tenant_slug)
        if channel:
            stmt = stmt.where(Booking.channel == channel)
        if status:
            stmt = stmt.where(Booking.status == status)

        rows = (await session.execute(stmt)).all()

        logs = []
        for row in rows:
            b = row[0]
            logs.append(
                {
                    "id": str(b.id),
                    "tenant": row[1],
                    "tenant_name": row[1],
                    "tenant_slug": row[2],
                    "service": row[3] or "—",
                    "status": b.status,
                    "channel": b.channel or "—",
                    "patient_name": b.patient_name or "—",
                    "start": b.start_iso_utc.isoformat() if b.start_iso_utc else None,
                    "created": b.created_at.isoformat() if b.created_at else None,
                    "created_at": b.created_at.isoformat() if b.created_at else None,
                    "session_id": b.session_id or "—",
                    "external_uid": str(b.external_booking_uid)[:8] + "..."
                    if b.external_booking_uid
                    else "—",
                    "reminder_sent": b.reminder_sent_at is not None,
                    "feedback_sent": b.feedback_sent_at is not None,
                }
            )

    return {"ok": True, "count": len(logs), "logs": logs}


# ── GET /v1/admin/workers — stato worker CRON ─────────────────────────────────


@router.get("/workers", summary="CRON worker status")
async def get_workers(_auth: None = Depends(_require_admin)) -> dict:
    from datetime import datetime

    from sqlalchemy import func, select

    from app.db import get_session as db_session
    from app.models.tenant import Booking

    now = datetime.now(UTC)

    async with db_session() as session:
        # Reminder: ultima prenotazione con reminder_sent_at
        last_reminder = (await session.execute(select(func.max(Booking.reminder_sent_at)))).scalar()

        # Feedback: ultima prenotazione con feedback_sent_at
        last_feedback = (await session.execute(select(func.max(Booking.feedback_sent_at)))).scalar()

        # Auto-cancel: bookings con owner_approval_status (proxy per auto-cancel worker)
        last_booking = (await session.execute(select(func.max(Booking.created_at)))).scalar()

        # Pending reminders da inviare
        from sqlalchemy import and_

        pending_reminders = (
            await session.execute(
                select(func.count(Booking.id)).where(
                    and_(
                        Booking.status == "confirmed",
                        Booking.reminder_sent_at.is_(None),
                    )
                )
            )
        ).scalar() or 0

    def fmt(dt):
        if not dt:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = now - dt
        mins = int(delta.total_seconds() / 60)
        if mins < 60:
            return f"{mins}m fa"
        elif mins < 1440:
            return f"{mins//60}h fa"
        else:
            return f"{mins//1440}d fa"

    workers = [
        {
            "name": "reminder_dispatch",
            "label": "Reminder WhatsApp",
            "schedule": "ogni 5 min",
            "last_run": fmt(last_reminder),
            "last_run_iso": last_reminder.isoformat() if last_reminder else None,
            "status": "active" if last_reminder else "never",
            "pending": pending_reminders,
        },
        {
            "name": "feedback_dispatch",
            "label": "Feedback Dispatch",
            "schedule": "ogni 10 min",
            "last_run": fmt(last_feedback),
            "last_run_iso": last_feedback.isoformat() if last_feedback else None,
            "status": "active" if last_feedback else "never",
            "pending": 0,
        },
        {
            "name": "auto_cancel",
            "label": "Auto Cancel",
            "schedule": "ogni 15 min",
            "last_run": fmt(last_booking),
            "last_run_iso": last_booking.isoformat() if last_booking else None,
            "status": "active" if last_booking else "never",
            "pending": 0,
        },
        {
            "name": "data_retention",
            "label": "Data Retention (GDPR)",
            "schedule": "03:30 UTC",
            "last_run": None,
            "last_run_iso": None,
            "status": "scheduled",
            "pending": 0,
        },
        {
            "name": "cleanup_idempotency",
            "label": "Cleanup Idempotency",
            "schedule": "03:00 UTC",
            "last_run": None,
            "last_run_iso": None,
            "status": "scheduled",
            "pending": 0,
        },
    ]

    # Converti lista in dict keyed by worker name per compatibilità panel v3
    workers_dict = {w["name"]: w for w in workers}
    return {
        "ok": True,
        "workers": workers,
        "workers_by_id": workers_dict,
        "checked_at": now.isoformat(),
    }


# ══════════════════════════════════════════════════════════════════════════════
#  CAL.COM PROXY (REMOVED 2026-05-04, F1)
#  ~200 lines of /tenants/{id}/cal/* endpoints (test, event-types, schedules)
#  removed when Cal.com was decommissioned. The internal scheduler below
#  fully replaces them. If the admin UI still has buttons targeting these
#  paths they will now 404 — those buttons need to be removed from the UI.
# ══════════════════════════════════════════════════════════════════════════════


# ══════════════════════════════════════════════════════════════════════════════
#  SCHEDULE MANAGEMENT — internal scheduler (replaces Cal.com)
# ══════════════════════════════════════════════════════════════════════════════


class ScheduleSlot(BaseModel):
    day_of_week: int  # 0=Monday … 6=Sunday
    start_time: str  # "09:00"
    end_time: str  # "18:00"
    is_active: bool = True


@router.get("/tenants/{tenant_id}/schedules", summary="List weekly schedules for tenant")
async def list_schedules(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    import uuid as _uuid

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.scheduler import TenantSchedule

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        rows = (
            (
                await session.execute(
                    select(TenantSchedule)
                    .where(TenantSchedule.tenant_id == tid)
                    .order_by(TenantSchedule.day_of_week, TenantSchedule.start_time)
                )
            )
            .scalars()
            .all()
        )

    days_it = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
    return {
        "ok": True,
        "schedules": [
            {
                "id": str(r.id),
                "day_of_week": r.day_of_week,
                "day_label": days_it[r.day_of_week],
                "start_time": r.start_time.strftime("%H:%M"),
                "end_time": r.end_time.strftime("%H:%M"),
                "is_active": r.is_active,
            }
            for r in rows
        ],
    }


@router.post("/tenants/{tenant_id}/schedules", summary="Add schedule slot for tenant")
async def add_schedule(
    tenant_id: str,
    req: ScheduleSlot,
    _auth: None = Depends(_require_admin),
) -> dict:
    import uuid as _uuid
    from datetime import time as _time

    from app.db import get_session as db_session
    from app.models.scheduler import TenantSchedule

    if not 0 <= req.day_of_week <= 6:
        raise HTTPException(status_code=400, detail="day_of_week must be 0-6")

    def parse_time(s: str) -> _time:
        h, m = map(int, s.split(":"))
        return _time(h, m)

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        row = TenantSchedule(
            tenant_id=tid,
            day_of_week=req.day_of_week,
            start_time=parse_time(req.start_time),
            end_time=parse_time(req.end_time),
            is_active=req.is_active,
        )
        session.add(row)
        await session.flush()
        rid = str(row.id)

    return {"ok": True, "id": rid}


@router.delete("/tenants/{tenant_id}/schedules/{schedule_id}", summary="Delete schedule slot")
async def delete_schedule(
    tenant_id: str,
    schedule_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    import uuid as _uuid

    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.scheduler import TenantSchedule

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        sid = _uuid.UUID(schedule_id)
        row = (
            await session.execute(
                select(TenantSchedule).where(
                    TenantSchedule.id == sid,
                    TenantSchedule.tenant_id == tid,
                )
            )
        ).scalar_one_or_none()
        if not row:
            raise HTTPException(status_code=404, detail="Schedule slot not found")
        await session.execute(sa_delete(TenantSchedule).where(TenantSchedule.id == sid))

    return {"ok": True}


@router.post("/tenants/{tenant_id}/schedules/bulk", summary="Replace all schedules for tenant")
async def replace_schedules(
    tenant_id: str,
    body: dict,
    _auth: None = Depends(_require_admin),
) -> dict:
    """Delete all existing schedules and insert new ones atomically."""
    import uuid as _uuid
    from datetime import time as _time

    from sqlalchemy import delete as sa_delete

    from app.db import get_session as db_session
    from app.models.scheduler import TenantSchedule

    def parse_time(s: str) -> _time:
        h, m = map(int, s.split(":"))
        return _time(h, m)

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        await session.execute(sa_delete(TenantSchedule).where(TenantSchedule.tenant_id == tid))
        raw = body.get("slots", [])
        for slot_data in raw:
            slot = ScheduleSlot(**slot_data)
            # Validate start < end
            sh, sm = map(int, slot.start_time.split(":"))
            eh, em = map(int, slot.end_time.split(":"))
            if sh * 60 + sm >= eh * 60 + em:
                raise HTTPException(
                    status_code=400,
                    detail=f"start_time deve essere < end_time per giorno {slot.day_of_week}",
                )
            session.add(
                TenantSchedule(
                    tenant_id=tid,
                    day_of_week=slot.day_of_week,
                    start_time=parse_time(slot.start_time),
                    end_time=parse_time(slot.end_time),
                    is_active=slot.is_active,
                )
            )

    return {"ok": True, "count": len(body.get("slots", []))}


# ── Blocked slots (manual) ────────────────────────────────────────────────────


class BlockedSlotCreate(BaseModel):
    start_utc: str  # ISO datetime string
    end_utc: str
    title: str = "Bloccato"


@router.get("/tenants/{tenant_id}/blocked-slots", summary="List blocked slots")
async def list_blocked_slots(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    import uuid as _uuid
    from datetime import datetime

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.scheduler import BlockedSlot

    now = datetime.now(UTC)
    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        rows = (
            (
                await session.execute(
                    select(BlockedSlot)
                    .where(BlockedSlot.tenant_id == tid, BlockedSlot.end_utc > now)
                    .order_by(BlockedSlot.start_utc)
                    .limit(200)
                )
            )
            .scalars()
            .all()
        )

    return {
        "ok": True,
        "blocked_slots": [
            {
                "id": str(r.id),
                "start": r.start_utc.isoformat(),
                "end": r.end_utc.isoformat(),
                "source": r.source,
                "title": r.title,
            }
            for r in rows
        ],
    }


@router.post("/tenants/{tenant_id}/blocked-slots", summary="Add manual blocked slot")
async def add_blocked_slot(
    tenant_id: str,
    req: BlockedSlotCreate,
    _auth: None = Depends(_require_admin),
) -> dict:
    import uuid as _uuid

    from dateutil import parser as dtparser

    from app.db import get_session as db_session
    from app.models.scheduler import BlockedSlot

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        row = BlockedSlot(
            tenant_id=tid,
            start_utc=dtparser.parse(req.start_utc),
            end_utc=dtparser.parse(req.end_utc),
            source="manual",
            title=req.title,
        )
        session.add(row)
        await session.flush()
        return {"ok": True, "id": str(row.id)}


@router.delete("/tenants/{tenant_id}/blocked-slots/{slot_id}", summary="Delete blocked slot")
async def delete_blocked_slot(
    tenant_id: str,
    slot_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    import uuid as _uuid

    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.scheduler import BlockedSlot

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        sid = _uuid.UUID(slot_id)
        row = (
            await session.execute(
                select(BlockedSlot).where(BlockedSlot.id == sid, BlockedSlot.tenant_id == tid)
            )
        ).scalar_one_or_none()
        if not row:
            raise HTTPException(status_code=404, detail="Slot not found")
        await session.execute(sa_delete(BlockedSlot).where(BlockedSlot.id == sid))

    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
#  GOOGLE CALENDAR OAUTH (Phase 2)
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/tenants/{tenant_id}/google/auth-url", summary="Get Google OAuth URL for tenant")
async def google_auth_url(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    """Generate Google OAuth2 authorization URL for calendar access."""
    import urllib.parse

    from app.core.config import settings
    from app.services.oauth_state import generate_oauth_state

    client_id = getattr(settings, "google_oauth_client_id", "") or ""
    redirect_uri = getattr(settings, "google_oauth_redirect_uri", "") or ""

    if not client_id or not redirect_uri:
        raise HTTPException(
            status_code=501,
            detail="Google OAuth non configurato. Imposta GOOGLE_OAUTH_CLIENT_ID e GOOGLE_OAUTH_REDIRECT_URI.",
        )

    # CSRF: generate Redis-backed one-shot nonce bound to (tenant_id, "google")
    state = await generate_oauth_state(tenant_id, "google")

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "https://www.googleapis.com/auth/calendar",
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    return {"ok": True, "auth_url": url}


@router.get("/google-callback", summary="Google OAuth callback (no auth required)")
# NOTE: This endpoint is mounted at /v1/admin/google-callback
# Set GOOGLE_OAUTH_REDIRECT_URI=https://your-api/v1/admin/google-callback
async def google_oauth_callback(code: str, state: str) -> dict:
    """
    Handle Google OAuth callback.
    state = one-shot CSRF nonce (verify via Redis before token exchange).
    Exchange code for tokens and store in calendar_integrations.
    """
    from datetime import datetime, timedelta

    import httpx
    from sqlalchemy import select

    from app.core.config import settings
    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from app.services.oauth_state import verify_oauth_state

    # CSRF: verify and consume the one-shot nonce; raises 400 if invalid/expired
    tenant_id, provider = await verify_oauth_state(state)
    if provider != "google":
        raise HTTPException(status_code=400, detail="OAuth state provider mismatch")

    client_id = getattr(settings, "google_oauth_client_id", "") or ""
    client_secret = getattr(settings, "google_oauth_client_secret", "") or ""
    redirect_uri = getattr(settings, "google_oauth_redirect_uri", "") or ""

    if not all([client_id, client_secret, redirect_uri]):
        raise HTTPException(status_code=501, detail="Google OAuth non configurato")

    # Exchange code for tokens
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )

    if r.status_code != 200:
        raise HTTPException(status_code=400, detail=f"Google token exchange failed: {r.text[:200]}")

    data = r.json()
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    expires_in = data.get("expires_in", 3600)
    token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in)

    # Fetch primary calendar ID
    calendar_id = "primary"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            cr = await client.get(
                "https://www.googleapis.com/calendar/v3/users/me/calendarList/primary",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if cr.status_code == 200:
                calendar_id = cr.json().get("id", "primary")
    except Exception:
        pass

    # Upsert CalendarIntegration
    async with db_session() as session:
        existing = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == tenant_id,
                    CalendarIntegration.provider == "google",
                )
            )
        ).scalar_one_or_none()

        if existing:
            existing.access_token = access_token
            existing.refresh_token = refresh_token or existing.refresh_token
            existing.token_expiry = token_expiry
            existing.calendar_id = calendar_id
            existing.is_active = True
            session.add(existing)
        else:
            session.add(
                CalendarIntegration(
                    tenant_id=tenant_id,
                    provider="google",
                    access_token=access_token,
                    refresh_token=refresh_token,
                    token_expiry=token_expiry,
                    calendar_id=calendar_id,
                    is_active=True,
                )
            )

    return {
        "ok": True,
        "message": "Google Calendar collegato con successo",
        "calendar_id": calendar_id,
    }


@router.post("/tenants/{tenant_id}/google/sync", summary="Sync Google Calendar for tenant")
async def google_sync(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    """Trigger immediate Google Calendar sync into blocked_slots."""
    import uuid as _uuid

    from app.services import scheduler as _scheduler

    synced = await _scheduler.sync_google_calendar(_uuid.UUID(tenant_id))
    return {"ok": True, "events_synced": synced}


@router.get("/tenants/{tenant_id}/google/status", summary="Google Calendar integration status")
async def google_status(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    import uuid as _uuid
    from datetime import datetime

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration

    async with db_session() as session:
        row = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == _uuid.UUID(tenant_id),
                    CalendarIntegration.provider == "google",
                )
            )
        ).scalar_one_or_none()

    if not row:
        return {"ok": True, "connected": False}

    now = datetime.now(UTC)
    expiry = row.token_expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)

    return {
        "ok": True,
        "connected": row.is_active,
        "calendar_id": row.calendar_id,
        "token_valid": bool(expiry and expiry > now),
        "last_sync": row.last_sync_at.isoformat() if row.last_sync_at else None,
    }


@router.delete("/tenants/{tenant_id}/google", summary="Disconnect Google Calendar")
async def google_disconnect(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    import uuid as _uuid

    from sqlalchemy import delete as sa_delete

    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration

    async with db_session() as session:
        await session.execute(
            sa_delete(CalendarIntegration).where(
                CalendarIntegration.tenant_id == _uuid.UUID(tenant_id),
                CalendarIntegration.provider == "google",
            )
        )
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
#  MICROSOFT CALENDAR OAUTH (Phase 3)
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/tenants/{tenant_id}/microsoft/auth-url", summary="Get Microsoft OAuth URL for tenant")
async def microsoft_auth_url(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    """Generate Microsoft OAuth2 authorization URL for calendar access."""
    from fastapi import HTTPException

    from app.services.microsoft_calendar import get_auth_url
    from app.services.oauth_state import generate_oauth_state

    try:
        state = await generate_oauth_state(tenant_id, "microsoft")
        url = get_auth_url(state)
    except ValueError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc

    return {"ok": True, "auth_url": url}


@router.get("/microsoft-callback", summary="Microsoft OAuth callback (no auth required)")
# NOTE: Mounted at /v1/admin/microsoft-callback
# Set MICROSOFT_OAUTH_REDIRECT_URI=https://your-api/v1/admin/microsoft-callback
async def microsoft_oauth_callback(code: str, state: str) -> dict:
    """
    Handle Microsoft OAuth callback.
    state = one-shot CSRF nonce — verified via Redis before token exchange.
    """
    from datetime import datetime, timedelta

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from app.services.microsoft_calendar import (
        exchange_code_for_tokens,
        get_primary_calendar_id,
    )
    from app.services.oauth_state import verify_oauth_state

    # CSRF: verify and consume the one-shot nonce
    tenant_id, provider = await verify_oauth_state(state)
    if provider != "microsoft":
        raise HTTPException(status_code=400, detail="OAuth state provider mismatch")

    data = await exchange_code_for_tokens(code)
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    expires_in = data.get("expires_in", 3600)
    token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in)

    calendar_id = await get_primary_calendar_id(access_token)

    async with db_session() as session:
        existing = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == tenant_id,
                    CalendarIntegration.provider == "microsoft",
                )
            )
        ).scalar_one_or_none()

        if existing:
            existing.access_token = access_token
            existing.refresh_token = refresh_token or existing.refresh_token
            existing.token_expiry = token_expiry
            existing.calendar_id = calendar_id
            existing.is_active = True
            session.add(existing)
        else:
            session.add(
                CalendarIntegration(
                    tenant_id=tenant_id,
                    provider="microsoft",
                    access_token=access_token,
                    refresh_token=refresh_token,
                    token_expiry=token_expiry,
                    calendar_id=calendar_id,
                    is_active=True,
                )
            )

    return {
        "ok": True,
        "message": "Microsoft Calendar collegato con successo",
        "calendar_id": calendar_id,
    }


@router.get(
    "/tenants/{tenant_id}/microsoft/status", summary="Microsoft Calendar integration status"
)
async def microsoft_status(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    import uuid as _uuid
    from datetime import datetime

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration

    async with db_session() as session:
        row = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == _uuid.UUID(tenant_id),
                    CalendarIntegration.provider == "microsoft",
                )
            )
        ).scalar_one_or_none()

    if not row:
        return {"ok": True, "connected": False}

    now = datetime.now(UTC)
    expiry = row.token_expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)

    return {
        "ok": True,
        "connected": row.is_active,
        "calendar_id": row.calendar_id,
        "token_valid": bool(expiry and expiry > now),
        "last_sync": row.last_sync_at.isoformat() if row.last_sync_at else None,
    }


@router.post("/tenants/{tenant_id}/microsoft/sync", summary="Sync Microsoft Calendar for tenant")
async def microsoft_sync(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    import uuid as _uuid

    from app.services import scheduler as _scheduler

    synced = await _scheduler.sync_microsoft_calendar(_uuid.UUID(tenant_id))
    return {"ok": True, "events_synced": synced}


@router.delete("/tenants/{tenant_id}/microsoft", summary="Disconnect Microsoft Calendar")
async def microsoft_disconnect(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    import uuid as _uuid

    from sqlalchemy import delete as sa_delete

    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration

    async with db_session() as session:
        await session.execute(
            sa_delete(CalendarIntegration).where(
                CalendarIntegration.tenant_id == _uuid.UUID(tenant_id),
                CalendarIntegration.provider == "microsoft",
            )
        )
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
#  CALENDAR — generic sync + status (provider-agnostic)
# ══════════════════════════════════════════════════════════════════════════════


class CalendarSyncRequest(BaseModel):
    provider: str  # "google" | "microsoft"


@router.post(
    "/tenants/{tenant_id}/calendar/sync", summary="Trigger immediate calendar sync for tenant"
)
async def calendar_sync(
    tenant_id: str,
    req: CalendarSyncRequest,
    _auth: None = Depends(_require_admin),
) -> dict:
    """Trigger an immediate calendar sync for the specified provider."""
    import uuid as _uuid

    from app.services import scheduler as _scheduler

    tid = _uuid.UUID(tenant_id)
    provider = req.provider.lower()

    if provider == "google":
        synced = await _scheduler.sync_google_calendar(tid)
    elif provider == "microsoft":
        synced = await _scheduler.sync_microsoft_calendar(tid)
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Provider '{provider}' non supportato. Usa 'google' o 'microsoft'.",
        )

    return {"ok": True, "provider": provider, "events_synced": synced}


@router.get(
    "/tenants/{tenant_id}/calendar/status", summary="Calendar integration status for all providers"
)
async def calendar_status(
    tenant_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    """Return connected state for all calendar providers (Google + Microsoft)."""
    import uuid as _uuid
    from datetime import datetime

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration

    tid = _uuid.UUID(tenant_id)
    async with db_session() as session:
        rows = (
            (
                await session.execute(
                    select(CalendarIntegration).where(CalendarIntegration.tenant_id == tid)
                )
            )
            .scalars()
            .all()
        )

    now = datetime.now(UTC)
    providers: dict = {}
    for row in rows:
        expiry = row.token_expiry
        if expiry and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        providers[row.provider] = {
            "connected": row.is_active,
            "calendar_id": row.calendar_id,
            "token_valid": bool(expiry and expiry > now),
            "last_sync": row.last_sync_at.isoformat() if row.last_sync_at else None,
        }

    return {"ok": True, "tenant_id": tenant_id, "providers": providers}


# ── GET /v1/admin/tenants/{tenant_id}/checklist ──────────────────────────────


@router.get("/tenants/{tenant_id}/checklist", summary="Post-activation checklist for tenant")
async def get_tenant_checklist(
    tenant_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    import uuid as _uuid

    from sqlalchemy import select

    from app.db import get_session as db_session
    from app.models.tenant import Client, Service

    async with db_session() as session:
        try:
            tid = _uuid.UUID(tenant_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid tenant_id")

        client = (
            await session.execute(select(Client).where(Client.id == tid))
        ).scalar_one_or_none()

        if not client:
            raise HTTPException(status_code=404, detail="Tenant not found")

        services = (
            (
                await session.execute(
                    select(Service).where(Service.tenant_id == tid, Service.is_active.is_(True))
                )
            )
            .scalars()
            .all()
        )

    voice_type = getattr(client, "voice_number_type", "client_forwarding") or "client_forwarding"
    retell_number = getattr(client, "retell_phone_number", "") or ""
    wa_enabled = getattr(client, "sofia_whatsapp_enabled", False)
    wa_type = getattr(client, "whatsapp_number_type", "voxora_dedicated") or "voxora_dedicated"
    wa_number = getattr(client, "whatsapp_number", "") or ""
    voice_enabled = getattr(client, "sofia_voice_enabled", True)
    voice_start = getattr(client, "sofia_voice_start", "00:00") or "00:00"
    voice_end = getattr(client, "sofia_voice_end", "23:59") or "23:59"

    # Build voice forwarding instructions
    if voice_type == "client_forwarding" and retell_number:
        forwarding_instructions = {
            "gsm_codes": {
                "no_answer": f"**61*{retell_number}*11*20#",
                "busy": f"**67*{retell_number}#",
                "not_reachable": f"**62*{retell_number}#",
                "all": f"**21*{retell_number}#",
                "deactivate": "##002#",
            },
            "portal": f"Operatore business: Impostare inoltro condizionale verso {retell_number}",
            "note": f"Sofia attiva dalle {voice_start} alle {voice_end}",
        }
    else:
        forwarding_instructions = None

    checklist = {
        "tenant": {
            "id": str(client.id),
            "name": client.name,
            "slug": client.slug,
            "to_number": client.to_number,
        },
        "services": [
            {"name": s.name, "slug": s.slug, "duration_min": s.duration_min} for s in services
        ],
        "voice": {
            "enabled": voice_enabled,
            "type": voice_type,
            "retell_number": retell_number,
            "schedule": f"{voice_start}–{voice_end}",
            "forwarding": forwarding_instructions,
            "items": [
                {
                    "done": bool(retell_number),
                    "label": "Numero Retell configurato",
                    "detail": retell_number or "Da impostare",
                },
                {
                    "done": voice_type == "retell_owned" or bool(forwarding_instructions),
                    "label": "Inoltro chiamate configurato",
                    "detail": "Codice GSM da digitare sul telefono del cliente"
                    if voice_type == "client_forwarding"
                    else "Numero Retell owned — nessun inoltro necessario",
                },
                {
                    "done": False,
                    "label": "Test chiamata effettuato",
                    "detail": "Chiama il numero del cliente e verifica che Sofia risponda correttamente",
                },
            ],
        },
        "whatsapp": {
            "enabled": wa_enabled,
            "type": wa_type,
            "number": wa_number,
            "items": [
                {"done": wa_enabled, "label": "WhatsApp abilitato per questo tenant", "detail": ""},
                {
                    "done": bool(wa_number),
                    "label": "Numero WhatsApp configurato",
                    "detail": wa_number or "Da impostare",
                },
                {
                    "done": wa_type == "voxora_dedicated",
                    "label": "Tipo numero",
                    "detail": "Numero Voxora dedicato (immediato)"
                    if wa_type == "voxora_dedicated"
                    else "WA Business cliente — richiede approvazione Meta (1-2 settimane)",
                },
                {
                    "done": False,
                    "label": "Test WhatsApp effettuato",
                    "detail": "Invia un messaggio e verifica che Sofia risponda",
                },
            ]
            if wa_enabled
            else [],
        },
        "scheduler": {
            "items": [
                {
                    "done": len(services) > 0,
                    "label": f"{len(services)} servizio/i configurato/i",
                    "detail": ", ".join(s.name for s in services)
                    if services
                    else "Nessun servizio attivo",
                },
                {
                    "done": bool(getattr(client, "opening_hours", None)),
                    "label": "Orari apertura impostati",
                    "detail": getattr(client, "opening_hours", None) or "Da impostare",
                },
                {
                    "done": False,
                    "label": "Verifica slot disponibili",
                    "detail": "Testa get_availability — lo scheduler interno deve restituire slot coerenti con gli orari",
                },
            ],
        },
        "sofia": {
            "items": [
                {
                    "done": bool(getattr(client, "greeting_template", None)),
                    "label": "Saluto personalizzato",
                    "detail": (
                        getattr(client, "greeting_template", None) or "Usa il saluto default"
                    )[:80],
                },
                {
                    "done": bool(getattr(client, "agent_instructions", None)),
                    "label": "Istruzioni comportamento",
                    "detail": "Configurato"
                    if getattr(client, "agent_instructions", None)
                    else "Opzionale — aggiungi nell Edit per personalizzare Sofia",
                },
                {
                    "done": bool(getattr(client, "context_rules", None))
                    and bool(
                        (getattr(client, "context_rules", None) or {}).get("note_operative")
                        or (getattr(client, "context_rules", None) or {}).get("vincoli_servizio")
                        or (getattr(client, "context_rules", None) or {}).get("faq")
                    ),
                    "label": "Regole specifiche studio (note, vincoli, FAQ)",
                    "detail": "Consigliato per verticalizzare Sofia — configurabile nell Edit",
                },
            ],
        },
        "feedback": {
            "items": [
                {
                    "done": getattr(client, "feature_feedback", False),
                    "label": "Richiesta recensione post-visita",
                    "detail": "Attivato"
                    if getattr(client, "feature_feedback", False)
                    else "Disattivato (opzionale)",
                },
                {
                    "done": bool(getattr(client, "google_review_url", None)),
                    "label": "URL recensione configurato",
                    "detail": getattr(client, "google_review_url", None)
                    or "Richiesto se la feature è attiva",
                },
            ],
        }
        if getattr(client, "feature_feedback", False) or getattr(client, "google_review_url", None)
        else None,
        "gdpr": {
            "items": [
                {
                    "done": True,
                    "label": "Recording Retell disabilitato",
                    "detail": "Verificare in Retell → Security → Data Storage → Basic Attributes Only",
                },
                {
                    "done": False,
                    "label": "Consenso informato paziente",
                    "detail": "Il cliente deve informare i pazienti dell uso di AI nella gestione chiamate",
                },
                {
                    "done": False,
                    "label": "Privacy policy aggiornata",
                    "detail": "Il cliente deve aggiornare la privacy policy con l uso di Voxora AI",
                },
            ],
        },
    }

    # Rimuovi sezioni None
    checklist = {k: v for k, v in checklist.items() if v is not None}

    return {"ok": True, "checklist": checklist}


# ══════════════════════════════════════════════════════════════════════════════
#  WHATSAPP MULTI-MODE — admin endpoints
# ══════════════════════════════════════════════════════════════════════════════


class _WhatsAppSofiaUpdate(BaseModel):
    active: bool | None = None
    active_hours: dict | None = None
    off_message: str | None = None

    @staticmethod
    def _validate_active_hours(raw: dict) -> dict:
        """Validate active_hours via WhatsAppActiveHours schema and return normalised dict."""
        from pydantic import ValidationError

        from app.schemas.whatsapp_schedule import WhatsAppActiveHours

        try:
            parsed = WhatsAppActiveHours.model_validate(raw)
            return parsed.to_jsonb()
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"active_hours validation failed: {exc.errors(include_url=False)}",
            )


class _WhatsAppSnoozeRequest(BaseModel):
    duration_minutes: int  # 1–10080 (1 week max)


class _WhatsAppConnectRequest(BaseModel):
    mode: str  # 'coexistence' | 'owned_by_voxora'
    phone_number_id: str
    display_name: str | None = None


def _wa_current_status(client: object) -> dict:
    """Compute current_status string from Client fields."""
    import types

    from app.services.sofia_schedule import is_sofia_active_now

    # Build a minimal TenantWithServices-compatible object
    stub = types.SimpleNamespace(
        timezone=getattr(client, "timezone", "Europe/Rome"),
        sofia_whatsapp_active=getattr(client, "sofia_whatsapp_active", True),
        sofia_whatsapp_active_hours=getattr(client, "sofia_whatsapp_active_hours", None),
        sofia_whatsapp_snooze_until=getattr(client, "sofia_whatsapp_snooze_until", None),
        sofia_whatsapp_off_message=getattr(client, "sofia_whatsapp_off_message", None),
    )
    is_active, reason = is_sofia_active_now(stub, channel="whatsapp")

    status_map = {
        "manually_off": "off_manual",
        "snoozed": "off_snooze",
        "always_on": "active",
        "in_schedule": "active",
        "out_of_schedule": "off_schedule",
    }
    return {
        "active": is_active,
        "current_status": "active" if is_active else status_map.get(reason, "off_manual"),
        "current_status_reason": reason,
    }


async def _load_client_for_wa(tenant_id: str):
    """Load Client row by UUID, raise 404 if missing."""
    import uuid as _uuid_mod

    from app.models.tenant import Client

    try:
        tid = _uuid_mod.UUID(tenant_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid tenant_id format")

    async with get_session() as session:
        stmt = select(Client).where(Client.id == tid)
        result = await session.execute(stmt)
        client = result.scalar_one_or_none()

    if client is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return client


# ── GET status ────────────────────────────────────────────────────────────────


@router.get(
    "/tenants/{tenant_id}/whatsapp/status",
    summary="WhatsApp configuration and Sofia live status for tenant",
)
async def whatsapp_status(
    tenant_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    client = await _load_client_for_wa(tenant_id)
    snooze: datetime | None = getattr(client, "sofia_whatsapp_snooze_until", None)

    computed = _wa_current_status(client)
    return {
        "ok": True,
        "enabled": getattr(client, "whatsapp_enabled", False),
        "mode": getattr(client, "whatsapp_mode", None),
        "owned_by": getattr(client, "whatsapp_owned_by", None),
        "phone_number_id": getattr(client, "meta_phone_number_id", None),
        "display_name": getattr(client, "whatsapp_display_name", None),
        "sofia_active": getattr(client, "sofia_whatsapp_active", True),
        "sofia_active_hours": getattr(client, "sofia_whatsapp_active_hours", None),
        "sofia_off_message": getattr(client, "sofia_whatsapp_off_message", None),
        "sofia_snoozed_until": snooze.isoformat() if snooze else None,
        **computed,
    }


# ── PATCH sofia toggle ────────────────────────────────────────────────────────


@router.patch(
    "/tenants/{tenant_id}/whatsapp/sofia",
    summary="Update Sofia WhatsApp toggle, schedule, and off-message",
)
async def whatsapp_sofia_update(
    tenant_id: str,
    req: _WhatsAppSofiaUpdate,
    _auth: None = Depends(_require_admin),
) -> dict:
    from app.models.tenant import Client
    from app.routers.whatsapp import _invalidate_wa_phone_cache
    from app.services.tenant import invalidate_tenant_cache

    client = await _load_client_for_wa(tenant_id)

    updates: dict = {}
    if req.active is not None:
        updates["sofia_whatsapp_active"] = req.active
    if req.active_hours is not None or "active_hours" in (req.model_fields_set or set()):
        validated_hours = (
            _WhatsAppSofiaUpdate._validate_active_hours(req.active_hours)
            if req.active_hours is not None
            else None
        )
        updates["sofia_whatsapp_active_hours"] = validated_hours
    if req.off_message is not None:
        updates["sofia_whatsapp_off_message"] = req.off_message

    if not updates:
        raise HTTPException(status_code=422, detail="No fields to update")

    async with get_session() as session:
        await session.execute(update(Client).where(Client.id == client.id).values(**updates))
        await session.commit()

    invalidate_tenant_cache(client.to_number)
    phone_id = getattr(client, "meta_phone_number_id", None)
    if phone_id:
        _invalidate_wa_phone_cache(phone_id)

    # Reload and return updated status
    client = await _load_client_for_wa(tenant_id)
    return {"ok": True, **_wa_current_status(client)}


# ── POST snooze ───────────────────────────────────────────────────────────────


@router.post(
    "/tenants/{tenant_id}/whatsapp/snooze",
    summary="Snooze Sofia for N minutes (max 1 week)",
)
async def whatsapp_snooze(
    tenant_id: str,
    req: _WhatsAppSnoozeRequest,
    _auth: None = Depends(_require_admin),
) -> dict:
    from datetime import timedelta

    from app.models.tenant import Client
    from app.routers.whatsapp import _invalidate_wa_phone_cache
    from app.services.tenant import invalidate_tenant_cache

    if not (1 <= req.duration_minutes <= 10080):
        raise HTTPException(status_code=422, detail="duration_minutes must be 1–10080")

    client = await _load_client_for_wa(tenant_id)
    snooze_until = datetime.now(UTC) + timedelta(minutes=req.duration_minutes)

    async with get_session() as session:
        await session.execute(
            update(Client)
            .where(Client.id == client.id)
            .values(sofia_whatsapp_snooze_until=snooze_until)
        )
        await session.commit()

    invalidate_tenant_cache(client.to_number)
    phone_id = getattr(client, "meta_phone_number_id", None)
    if phone_id:
        _invalidate_wa_phone_cache(phone_id)

    return {
        "ok": True,
        "snoozed_until": snooze_until.isoformat(),
        "current_status": "off_snooze",
    }


# ── DELETE snooze ─────────────────────────────────────────────────────────────


@router.delete(
    "/tenants/{tenant_id}/whatsapp/snooze",
    summary="Cancel active snooze — Sofia resumes normal schedule",
)
async def whatsapp_snooze_cancel(
    tenant_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    from app.models.tenant import Client
    from app.routers.whatsapp import _invalidate_wa_phone_cache
    from app.services.tenant import invalidate_tenant_cache

    client = await _load_client_for_wa(tenant_id)

    async with get_session() as session:
        await session.execute(
            update(Client).where(Client.id == client.id).values(sofia_whatsapp_snooze_until=None)
        )
        await session.commit()

    invalidate_tenant_cache(client.to_number)
    phone_id = getattr(client, "meta_phone_number_id", None)
    if phone_id:
        _invalidate_wa_phone_cache(phone_id)

    client = await _load_client_for_wa(tenant_id)
    return {"ok": True, **_wa_current_status(client)}


# ── POST connect ──────────────────────────────────────────────────────────────


@router.post(
    "/tenants/{tenant_id}/whatsapp/connect",
    summary="Register WhatsApp phone_number_id for tenant (called after Meta onboarding)",
)
async def whatsapp_connect(
    tenant_id: str,
    req: _WhatsAppConnectRequest,
    _auth: None = Depends(_require_admin),
) -> dict:
    from app.models.tenant import Client
    from app.routers.whatsapp import _invalidate_wa_phone_cache
    from app.services.tenant import invalidate_tenant_cache

    if req.mode not in ("coexistence", "owned_by_voxora"):
        raise HTTPException(
            status_code=422,
            detail="mode must be 'coexistence' or 'owned_by_voxora'",
        )

    client = await _load_client_for_wa(tenant_id)

    # Check uniqueness of phone_number_id across all other tenants
    async with get_session() as session:
        conflict_stmt = (
            select(Client)
            .where(Client.meta_phone_number_id == req.phone_number_id)
            .where(Client.id != client.id)
        )
        conflict = (await session.execute(conflict_stmt)).scalar_one_or_none()

    if conflict is not None:
        raise HTTPException(
            status_code=409,
            detail=f"phone_number_id '{req.phone_number_id}' is already registered to another tenant",
        )

    owned_by = "client" if req.mode == "coexistence" else "voxora"

    async with get_session() as session:
        await session.execute(
            update(Client)
            .where(Client.id == client.id)
            .values(
                meta_phone_number_id=req.phone_number_id,
                whatsapp_enabled=True,
                whatsapp_mode=req.mode,
                whatsapp_owned_by=owned_by,
                whatsapp_display_name=req.display_name,
            )
        )
        await session.commit()

    invalidate_tenant_cache(client.to_number)
    _invalidate_wa_phone_cache(req.phone_number_id)
    old_phone_id = getattr(client, "meta_phone_number_id", None)
    if old_phone_id and old_phone_id != req.phone_number_id:
        _invalidate_wa_phone_cache(old_phone_id)

    logger.info(
        "whatsapp_connected",
        tenant_id=tenant_id,
        mode=req.mode,
        phone_number_id=req.phone_number_id,
    )
    return {
        "ok": True,
        "enabled": True,
        "mode": req.mode,
        "owned_by": owned_by,
        "phone_number_id": req.phone_number_id,
        "display_name": req.display_name,
    }


# ── POST disconnect ───────────────────────────────────────────────────────────


@router.post(
    "/tenants/{tenant_id}/whatsapp/disconnect",
    summary="Soft-disconnect WhatsApp (disables without removing phone_number_id)",
)
async def whatsapp_disconnect(
    tenant_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    from app.models.tenant import Client
    from app.routers.whatsapp import _invalidate_wa_phone_cache
    from app.services.tenant import invalidate_tenant_cache

    client = await _load_client_for_wa(tenant_id)

    async with get_session() as session:
        await session.execute(
            update(Client).where(Client.id == client.id).values(whatsapp_enabled=False)
        )
        await session.commit()

    invalidate_tenant_cache(client.to_number)
    phone_id = getattr(client, "meta_phone_number_id", None)
    if phone_id:
        _invalidate_wa_phone_cache(phone_id)

    logger.info("whatsapp_disconnected", tenant_id=tenant_id)
    return {
        "ok": True,
        "enabled": False,
        "phone_number_id": phone_id,
        "message": "WhatsApp disabled. phone_number_id preserved for reconnection.",
    }


# ══════════════════════════════════════════════════════════════════════════════
#  WHATSAPP CONVERSATION HISTORY
# ══════════════════════════════════════════════════════════════════════════════


@router.get(
    "/tenants/{tenant_id}/whatsapp/conversations",
    summary="List WhatsApp conversations grouped by patient phone",
)
async def whatsapp_conversations(
    tenant_id: str,
    limit: int = 50,
    cursor: str | None = None,  # opaque ISO timestamp cursor for pagination
    patient_phone: str | None = None,
    _auth: None = Depends(_require_admin),
) -> dict:
    """
    Returns conversations grouped by patient phone number.
    Each entry shows: patient_phone, message_count, last_message snippet,
    last_updated timestamp.
    Paginated via cursor (ISO timestamp of the oldest message in current page).
    """
    import uuid as _uuid_mod

    from sqlalchemy import func as _func

    from app.models.tenant import WhatsAppMessage

    try:
        tid = _uuid_mod.UUID(tenant_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid tenant_id format")

    async with get_session() as session:
        # Base filter
        base_q = select(WhatsAppMessage).where(WhatsAppMessage.tenant_id == tid)

        if patient_phone:
            base_q = base_q.where(
                (WhatsAppMessage.from_number == patient_phone)
                | (WhatsAppMessage.to_number == patient_phone)
            )

        if cursor:
            try:
                from datetime import datetime as _dt

                cursor_dt = _dt.fromisoformat(cursor)
                base_q = base_q.where(WhatsAppMessage.created_at < cursor_dt)
            except ValueError:
                raise HTTPException(status_code=422, detail="Invalid cursor format")

        # Group by patient phone (from_number for inbound, to_number for outbound)
        # Simplified: use from_number for inbound direction as the patient identifier
        from sqlalchemy import case

        patient_phone_expr = case(
            (WhatsAppMessage.direction == "inbound", WhatsAppMessage.from_number),
            else_=WhatsAppMessage.to_number,
        ).label("patient_phone")

        grouped_stmt = (
            select(
                patient_phone_expr,
                _func.count(WhatsAppMessage.id).label("message_count"),
                _func.max(WhatsAppMessage.created_at).label("last_updated"),
            )
            .where(WhatsAppMessage.tenant_id == tid)
            .group_by(patient_phone_expr)
            .order_by(_func.max(WhatsAppMessage.created_at).desc())
            .limit(limit)
        )

        if patient_phone:
            grouped_stmt = grouped_stmt.where(
                (WhatsAppMessage.from_number == patient_phone)
                | (WhatsAppMessage.to_number == patient_phone)
            )

        result = await session.execute(grouped_stmt)
        rows = result.all()

        # For each conversation, fetch the last message body
        conversations = []
        for row in rows:
            last_msg_stmt = (
                select(WhatsAppMessage.body, WhatsAppMessage.direction, WhatsAppMessage.sent_by)
                .where(WhatsAppMessage.tenant_id == tid)
                .where(
                    (WhatsAppMessage.from_number == row.patient_phone)
                    | (WhatsAppMessage.to_number == row.patient_phone)
                )
                .order_by(WhatsAppMessage.created_at.desc())
                .limit(1)
            )
            last_msg = (await session.execute(last_msg_stmt)).first()

            conversations.append(
                {
                    "patient_phone": row.patient_phone,
                    "message_count": row.message_count,
                    "last_updated": row.last_updated.isoformat() if row.last_updated else None,
                    "last_message": last_msg.body[:120] if last_msg else None,
                    "last_message_direction": last_msg.direction if last_msg else None,
                    "last_message_sent_by": last_msg.sent_by if last_msg else None,
                }
            )

        next_cursor = None
        if len(rows) == limit and rows:
            next_cursor = rows[-1].last_updated.isoformat()

    return {
        "ok": True,
        "conversations": conversations,
        "next_cursor": next_cursor,
        "total": len(conversations),
    }


@router.get(
    "/tenants/{tenant_id}/whatsapp/conversations/{patient_phone}",
    summary="Full message history with a specific patient",
)
async def whatsapp_conversation_detail(
    tenant_id: str,
    patient_phone: str,
    limit: int = 100,
    _auth: None = Depends(_require_admin),
) -> dict:
    """
    Returns all messages exchanged with a specific patient phone number,
    in chronological order (oldest first).
    """
    import uuid as _uuid_mod

    from app.models.tenant import WhatsAppMessage

    try:
        tid = _uuid_mod.UUID(tenant_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid tenant_id format")

    async with get_session() as session:
        stmt = (
            select(WhatsAppMessage)
            .where(WhatsAppMessage.tenant_id == tid)
            .where(
                (WhatsAppMessage.from_number == patient_phone)
                | (WhatsAppMessage.to_number == patient_phone)
            )
            .order_by(WhatsAppMessage.created_at.asc())
            .limit(limit)
        )
        result = await session.execute(stmt)
        messages = result.scalars().all()

    return {
        "ok": True,
        "patient_phone": patient_phone,
        "messages": [
            {
                "id": str(msg.id),
                "direction": msg.direction,
                "from_number": msg.from_number,
                "to_number": msg.to_number,
                "body": msg.body,
                "sent_by": msg.sent_by,
                "meta_message_id": msg.meta_message_id,
                "created_at": msg.created_at.isoformat(),
            }
            for msg in messages
        ],
        "total": len(messages),
    }
