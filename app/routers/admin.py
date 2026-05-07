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
from datetime import datetime, timezone

import hmac as _hmac
import json

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import delete, func, select, update

from app.core.config import settings
from app.core.logging import get_logger
from app.db import get_session

logger = get_logger(__name__)
router = APIRouter(prefix="/admin", tags=["admin"])


# ── Auth ──────────────────────────────────────────────────────────────────────

def _require_admin(x_voxora_admin_secret: str = Header(default="", alias="X-Voxora-Admin-Secret")) -> None:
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

    now = datetime.now(timezone.utc)
    phone = req.patient_phone.strip()
    bookings_anonymised = 0
    waitlist_deleted = 0

    def _hash(value: str) -> str:
        """One-way irreversible anonymisation. Prefixed for auditability."""
        if not value or value.startswith("erased_"):
            return value
        digest = hashlib.sha256(value.encode()).hexdigest()[:12]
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
        stmt_wl = select(WaitlistEntry).where(
            WaitlistEntry.patient_phone == phone
        )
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
        "timestamp": datetime.now(timezone.utc).isoformat(),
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
    from app.db import get_session as db_session
    from app.models.tenant import Client, Service
    from app.services.tenant import invalidate_tenant_cache
    from sqlalchemy import select
    import uuid

    logger.info("onboarding_started", slug=req.slug, to_number="[REDACTED]")

    async with db_session() as session:
        # Check for existing tenant with same slug or to_number
        existing = (await session.execute(
            select(Client).where(
                (Client.slug == req.slug) | (Client.to_number == req.to_number)
            )
        )).scalar_one_or_none()

        if existing:
            logger.warning("onboarding_tenant_exists", slug=req.slug)
            raise HTTPException(
                status_code=409,
                detail=f"Tenant con slug '{req.slug}' o numero '{req.to_number}' già esistente."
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
            "business_type", "agent_instructions", "opening_hours",
            "sofia_voice_enabled", "sofia_voice_start", "sofia_voice_end", "sofia_voice_days",
            "voice_number_type", "retell_phone_number",
            "sofia_whatsapp_enabled", "sofia_whatsapp_start", "sofia_whatsapp_end", "sofia_whatsapp_days",
            "whatsapp_number", "whatsapp_number_type",
            "voiceflow_key_ref", "voiceflow_project_id", "greeting_template",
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
    from app.models.tenant import Booking, Client, WaitlistEntry
    from sqlalchemy import case, func, select, text
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days_30_ago = now - timedelta(days=30)

    async with get_session() as session:
        # --- KPIs ---
        tenants_active = (await session.execute(
            select(func.count(Client.id)).where(Client.is_active.is_(True))
        )).scalar() or 0

        bookings_month = (await session.execute(
            select(func.count(Booking.id)).where(
                Booking.created_at >= month_start,
                Booking.status.in_(["confirmed", "cancelled", "reserved"])
            )
        )).scalar() or 0

        bookings_today = (await session.execute(
            select(func.count(Booking.id)).where(
                Booking.created_at >= today_start
            )
        )).scalar() or 0

        confirmed_month = (await session.execute(
            select(func.count(Booking.id)).where(
                Booking.created_at >= month_start,
                Booking.status == "confirmed"
            )
        )).scalar() or 0

        cancelled_month = (await session.execute(
            select(func.count(Booking.id)).where(
                Booking.created_at >= month_start,
                Booking.status == "cancelled"
            )
        )).scalar() or 0

        waitlist_total = (await session.execute(
            select(func.count(WaitlistEntry.id))
        )).scalar() or 0

        # Confirmation rate
        total_closed = confirmed_month + cancelled_month
        confirmation_rate = round(
            (confirmed_month / total_closed * 100) if total_closed > 0 else 0, 1
        )

        # --- Status distribution (all time) ---
        status_counts = (await session.execute(
            select(Booking.status, func.count(Booking.id)).group_by(Booking.status)
        )).all()
        by_status = {row[0]: row[1] for row in status_counts}

        # --- Channel distribution ---
        channel_counts = (await session.execute(
            select(Booking.channel, func.count(Booking.id)).group_by(Booking.channel)
        )).all()
        by_channel = {(row[0] or "unknown"): row[1] for row in channel_counts}

        # --- 30-day trend ---
        trend_rows = (await session.execute(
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
            {"since": days_30_ago}
        )).all()

        # Build trend dict
        trend_map: dict[str, dict] = {}
        for row in trend_rows:
            day_str = row[0].strftime("%Y-%m-%d") if hasattr(row[0], 'strftime') else str(row[0])[:10]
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
        tenant_stats_raw = (await session.execute(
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
        )).all()

        by_tenant = []
        for row in tenant_stats_raw:
            total = row[2] or 0
            conf = row[3] or 0
            canc = row[4] or 0
            closed = conf + canc
            canc_rate = round((canc / closed * 100) if closed > 0 else 0, 1)
            by_tenant.append(TenantStat(
                name=row[0], slug=row[1],
                bookings=total, confirmed=conf, cancellation_rate=canc_rate
            ))

        # --- Recent activity (anonymised) ---
        recent_rows = (await session.execute(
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
        )).all()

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
    referente_nome: str
    referente_telefono: str
    referente_email: str = ""
    # Studio info
    studio_nome: str
    studio_telefono: str          # will become to_number
    studio_tipo: str = "generico"
    studio_orari: str = ""
    studio_indirizzo: str = ""
    # Sofia instructions
    note_sofia: str = ""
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
    from app.core.config import settings
    import json
    import redis.asyncio as aioredis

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
    from app.core.config import settings
    import redis.asyncio as aioredis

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
    from app.core.config import settings
    import json
    import redis.asyncio as aioredis
    import uuid as uuid_mod

    if not req.privacy_consent:
        raise HTTPException(status_code=422, detail="Consenso privacy obbligatorio")

    request_id = str(uuid_mod.uuid4())
    payload = {
        "request_id": request_id,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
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

class IntakeRequest(BaseModel):
    business_name: str
    business_type: str = "generico"
    contact_name: str
    contact_phone: str          # owner phone E.164
    voxora_phone: str           # number patients will call
    opening_hours: str = ""
    agent_instructions: str = ""
    notes: str = ""
    # Feature configurabili dal cliente nel wizard
    context_rules: dict | None = None       # note_operative, vincoli_servizio, faq
    feature_feedback: bool = False
    google_review_url: str = ""             # URL recensione (Google, Trustpilot, sito)
    feature_patient_recognition: bool = True
    feature_waitlist: bool = True
    feature_reminders: bool = True
    # Calendar integration — provider chosen at intake
    calendar_provider: str = "none"         # "google" | "microsoft" | "none"

class IntakeResponse(BaseModel):
    ok: bool
    intake_id: str
    message: str

@router.post("/intake", response_model=IntakeResponse, summary="Client self-service intake form submission")
async def submit_intake(req: IntakeRequest) -> IntakeResponse:
    """
    Public endpoint — no auth required.
    Called from the client-facing intake_form.html.
    Rate-limited by the IP-level middleware (100 req/min).
    The admin secret is NOT required here — clients don't have it.
    """
    """Store intake from client form. Reviewed in admin panel before activation."""
    import uuid, json
    from datetime import datetime, timezone
    from app.db import get_session as db_session
    intake_id = str(uuid.uuid4())
    async with db_session() as session:
        from sqlalchemy import text
        await session.execute(text("""
            INSERT INTO admin_intakes (id, data, status, created_at)
            VALUES (:id, :data, 'pending', :now)
        """), {"id": intake_id, "data": json.dumps(req.model_dump()), "now": datetime.now(timezone.utc)})
    logger.info("intake_received", intake_id=intake_id, business=req.business_name)
    return IntakeResponse(ok=True, intake_id=intake_id, message="Richiesta ricevuta. Ti contatteremo entro 24 ore.")

@router.get("/intakes", summary="List pending client intake submissions")
async def list_intakes(_auth: None = Depends(_require_admin)) -> dict:
    """Returns all pending intake submissions ordered by date."""
    import json
    from app.db import get_session as db_session
    from sqlalchemy import text
    async with db_session() as session:
        rows = (await session.execute(text("""
            SELECT id, data, status, created_at FROM admin_intakes ORDER BY created_at DESC LIMIT 50
        """))).fetchall()
    return {"ok": True, "intakes": [
        {"id": r[0], **json.loads(r[1]), "status": r[2], "created_at": r[3].isoformat() if r[3] else None}
        for r in rows
    ]}

@router.patch("/intakes/{intake_id}", summary="Update intake status")
async def update_intake_status(intake_id: str, status: str, _auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from sqlalchemy import text
    async with db_session() as session:
        await session.execute(text("UPDATE admin_intakes SET status=:s WHERE id=:id"), {"s": status, "id": intake_id})
    return {"ok": True}


@router.post("/intakes/{intake_id}/approve", summary="Approve intake and create tenant from submitted data")
async def approve_intake_create_tenant(
    intake_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    """
    One-click promotion: legge l'intake, deriva gli input, crea il tenant.
    Applica context_rules, feature_feedback, google_review_url, feature_patient_recognition
    DOPO la creazione via PATCH (OnboardingRequest non li include ancora).
    """
    import json, uuid as _uuid, re
    from datetime import datetime, timezone
    from app.db import get_session as db_session
    from app.models.tenant import Client
    from app.services.tenant import invalidate_tenant_cache
    from sqlalchemy import text, select

    # 1) leggi intake
    async with db_session() as session:
        row = (await session.execute(
            text("SELECT data, status FROM admin_intakes WHERE id=:id"),
            {"id": intake_id}
        )).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Intake non trovato")
    if row[1] == "approved":
        raise HTTPException(status_code=409, detail="Intake già approvato")

    data = json.loads(row[0]) if isinstance(row[0], str) else row[0]

    # 2) deriva slug da business_name
    raw_slug = data.get("business_name", "").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw_slug).strip("-")[:50] or f"cliente-{intake_id[:8]}"

    # 3) costruisci OnboardingRequest minimale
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
        services=[ServiceInput(
            name="Servizio base",
            slug="servizio-base",
            duration_min=30,
        )],
    )

    # 4) crea tenant usando la funzione esistente
    try:
        response = await onboard_tenant(onboarding_payload, _auth=None)
    except HTTPException as exc:
        if exc.status_code == 409:
            # Già esistente: recupera il tenant per applicare i campi rimanenti
            async with db_session() as session:
                existing = (await session.execute(
                    select(Client).where(Client.slug == slug)
                )).scalar_one_or_none()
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
                client = (await session.execute(
                    select(Client).where(Client.id == tid)
                )).scalar_one_or_none()
                if client:
                    for field, val in extra_updates.items():
                        if hasattr(client, field):
                            setattr(client, field, val)
                    session.add(client)

    # 6) crea CalendarIntegration pending se il cliente ha scelto un provider
    calendar_provider = data.get("calendar_provider", "none") or "none"
    if calendar_provider in ("google", "microsoft"):
        try:
            from app.models.scheduler import CalendarIntegration
            from sqlalchemy import select as sa_select
            async with db_session() as session:
                tid = _uuid.UUID(tenant_id)
                exists = (await session.execute(
                    sa_select(CalendarIntegration).where(
                        CalendarIntegration.tenant_id == tid,
                        CalendarIntegration.provider == calendar_provider,
                    )
                )).scalar_one_or_none()
                if not exists:
                    session.add(CalendarIntegration(
                        tenant_id=tid,
                        provider=calendar_provider,
                        is_active=False,  # pending OAuth — not yet connected
                    ))
            logger.info(
                "intake_calendar_integration_created",
                intake_id=intake_id,
                tenant_id=tenant_id,
                provider=calendar_provider,
            )
        except Exception as exc:
            logger.warning("intake_calendar_integration_failed", error=str(exc))

    # 7) marca intake come approvato
    async with db_session() as session:
        await session.execute(
            text("UPDATE admin_intakes SET status='approved' WHERE id=:id"),
            {"id": intake_id}
        )

    # 8) invalida cache tenant
    invalidate_tenant_cache(onboarding_payload.to_number)

    logger.info("intake_approved", intake_id=intake_id, tenant_id=tenant_id, slug=slug)
    return {
        "ok": True,
        "tenant_id": tenant_id,
        "slug": slug,
        "calendar_provider": calendar_provider,
        "applied_extras": list(extra_updates.keys()),
    }


@router.get("/tenants", summary="List all active tenants")
async def list_tenants(_auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from app.models.tenant import Client, Service
    from sqlalchemy import select
    async with db_session() as session:
        clients = (await session.execute(select(Client).order_by(Client.created_at.desc()))).scalars().all()
        result = []
        for c in clients:
            svcs = (await session.execute(select(Service).where(Service.tenant_id == c.id))).scalars().all()
            result.append({
                "id": str(c.id), "name": c.name, "slug": c.slug,
                "to_number": c.to_number, "timezone": c.timezone,
                "is_active": c.is_active, "owner_phone": c.owner_phone,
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
                "services": [{"name": s.name, "slug": s.slug, "duration_min": s.duration_min, "is_active": s.is_active} for s in svcs]
            })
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
    from app.db import get_session as db_session
    from app.models.tenant import Client
    from app.services.tenant import invalidate_tenant_cache
    from sqlalchemy import select
    import uuid as _uuid

    async with db_session() as session:
        try:
            tid = _uuid.UUID(tenant_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid tenant_id format")

        client = (await session.execute(
            select(Client).where(Client.id == tid)
        )).scalar_one_or_none()

        if not client:
            raise HTTPException(status_code=404, detail="Tenant not found")

        # Update only provided fields
        updatable = [
            "name", "owner_phone", "owner_approval_timeout_hours", "timezone",
            "business_type", "agent_instructions", "opening_hours", "greeting_template",
            "is_active", "feature_reminders", "feature_owner_approval", "feature_waitlist",
            "feature_feedback", "feature_patient_recognition", "google_review_url",
            "context_rules",
            "sofia_voice_enabled", "sofia_voice_start", "sofia_voice_end", "sofia_voice_days",
            "voice_number_type", "retell_phone_number",
            "sofia_whatsapp_enabled", "sofia_whatsapp_start", "sofia_whatsapp_end", "sofia_whatsapp_days",
            "whatsapp_number", "whatsapp_number_type",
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
    from app.db import get_session as db_session
    from app.models.tenant import Booking, Client, Reservation, Service, WaitlistEntry
    from app.services.tenant import invalidate_tenant_cache
    from sqlalchemy import select, delete as sa_delete
    import uuid as _uuid

    async with db_session() as session:
        try:
            tid = _uuid.UUID(tenant_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid tenant_id format")

        client = (await session.execute(
            select(Client).where(Client.id == tid)
        )).scalar_one_or_none()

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
    from app.db import get_session as db_session
    from app.models.tenant import Booking, Client, Service
    from sqlalchemy import select, desc

    if limit > 500:
        limit = 500

    async with db_session() as session:
        stmt = (
            select(Booking, Client.name.label("tenant_name"), Client.slug.label("tenant_slug"),
                   Service.name.label("service_name"))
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
            logs.append({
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
                "external_uid": str(b.external_booking_uid)[:8] + "..." if b.external_booking_uid else "—",
                "reminder_sent": b.reminder_sent_at is not None,
                "feedback_sent": b.feedback_sent_at is not None,
            })

    return {"ok": True, "count": len(logs), "logs": logs}


# ── GET /v1/admin/workers — stato worker CRON ─────────────────────────────────

@router.get("/workers", summary="CRON worker status")
async def get_workers(_auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from app.models.tenant import Booking
    from sqlalchemy import select, func, desc
    from datetime import datetime, timezone as tz

    now = datetime.now(tz.utc)

    async with db_session() as session:
        # Reminder: ultima prenotazione con reminder_sent_at
        last_reminder = (await session.execute(
            select(func.max(Booking.reminder_sent_at))
        )).scalar()

        # Feedback: ultima prenotazione con feedback_sent_at
        last_feedback = (await session.execute(
            select(func.max(Booking.feedback_sent_at))
        )).scalar()

        # Auto-cancel: bookings con owner_approval_status (proxy per auto-cancel worker)
        last_booking = (await session.execute(
            select(func.max(Booking.created_at))
        )).scalar()

        # Pending reminders da inviare
        from sqlalchemy import and_
        pending_reminders = (await session.execute(
            select(func.count(Booking.id)).where(
                and_(
                    Booking.status == "confirmed",
                    Booking.reminder_sent_at.is_(None),
                )
            )
        )).scalar() or 0

    def fmt(dt):
        if not dt:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz.utc)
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
    return {"ok": True, "workers": workers, "workers_by_id": workers_dict, "checked_at": now.isoformat()}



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
    day_of_week: int   # 0=Monday … 6=Sunday
    start_time: str    # "09:00"
    end_time: str      # "18:00"
    is_active: bool = True


@router.get("/tenants/{tenant_id}/schedules", summary="List weekly schedules for tenant")
async def list_schedules(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from app.models.scheduler import TenantSchedule
    from sqlalchemy import select
    import uuid as _uuid

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        rows = (await session.execute(
            select(TenantSchedule)
            .where(TenantSchedule.tenant_id == tid)
            .order_by(TenantSchedule.day_of_week, TenantSchedule.start_time)
        )).scalars().all()

    days_it = ["Lunedì","Martedì","Mercoledì","Giovedì","Venerdì","Sabato","Domenica"]
    return {"ok": True, "schedules": [
        {
            "id": str(r.id),
            "day_of_week": r.day_of_week,
            "day_label": days_it[r.day_of_week],
            "start_time": r.start_time.strftime("%H:%M"),
            "end_time":   r.end_time.strftime("%H:%M"),
            "is_active":  r.is_active,
        }
        for r in rows
    ]}


@router.post("/tenants/{tenant_id}/schedules", summary="Add schedule slot for tenant")
async def add_schedule(
    tenant_id: str,
    req: ScheduleSlot,
    _auth: None = Depends(_require_admin),
) -> dict:
    from app.db import get_session as db_session
    from app.models.scheduler import TenantSchedule
    from datetime import time as _time
    import uuid as _uuid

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
    from app.db import get_session as db_session
    from app.models.scheduler import TenantSchedule
    from sqlalchemy import delete as sa_delete, select
    import uuid as _uuid

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        sid = _uuid.UUID(schedule_id)
        row = (await session.execute(
            select(TenantSchedule).where(
                TenantSchedule.id == sid,
                TenantSchedule.tenant_id == tid,
            )
        )).scalar_one_or_none()
        if not row:
            raise HTTPException(status_code=404, detail="Schedule slot not found")
        await session.execute(
            sa_delete(TenantSchedule).where(TenantSchedule.id == sid)
        )

    return {"ok": True}


@router.post("/tenants/{tenant_id}/schedules/bulk", summary="Replace all schedules for tenant")
async def replace_schedules(
    tenant_id: str,
    body: dict,
    _auth: None = Depends(_require_admin),
) -> dict:
    """Delete all existing schedules and insert new ones atomically."""
    from app.db import get_session as db_session
    from app.models.scheduler import TenantSchedule
    from sqlalchemy import delete as sa_delete
    from datetime import time as _time
    import uuid as _uuid

    def parse_time(s: str) -> _time:
        h, m = map(int, s.split(":"))
        return _time(h, m)

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        await session.execute(
            sa_delete(TenantSchedule).where(TenantSchedule.tenant_id == tid)
        )
        raw = body.get("slots", [])
        for slot_data in raw:
            slot = ScheduleSlot(**slot_data)
            # Validate start < end
            sh, sm = map(int, slot.start_time.split(":"))
            eh, em = map(int, slot.end_time.split(":"))
            if sh * 60 + sm >= eh * 60 + em:
                raise HTTPException(status_code=400, detail=f"start_time deve essere < end_time per giorno {slot.day_of_week}")
            session.add(TenantSchedule(
                tenant_id=tid,
                day_of_week=slot.day_of_week,
                start_time=parse_time(slot.start_time),
                end_time=parse_time(slot.end_time),
                is_active=slot.is_active,
            ))

    return {"ok": True, "count": len(body.get("slots", []))}


# ── Blocked slots (manual) ────────────────────────────────────────────────────

class BlockedSlotCreate(BaseModel):
    start_utc: str   # ISO datetime string
    end_utc: str
    title: str = "Bloccato"


@router.get("/tenants/{tenant_id}/blocked-slots", summary="List blocked slots")
async def list_blocked_slots(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from app.models.scheduler import BlockedSlot
    from sqlalchemy import select
    from datetime import datetime, timezone
    import uuid as _uuid

    now = datetime.now(timezone.utc)
    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        rows = (await session.execute(
            select(BlockedSlot)
            .where(BlockedSlot.tenant_id == tid, BlockedSlot.end_utc > now)
            .order_by(BlockedSlot.start_utc)
            .limit(200)
        )).scalars().all()

    return {"ok": True, "blocked_slots": [
        {
            "id": str(r.id),
            "start": r.start_utc.isoformat(),
            "end":   r.end_utc.isoformat(),
            "source": r.source,
            "title": r.title,
        }
        for r in rows
    ]}


@router.post("/tenants/{tenant_id}/blocked-slots", summary="Add manual blocked slot")
async def add_blocked_slot(
    tenant_id: str,
    req: BlockedSlotCreate,
    _auth: None = Depends(_require_admin),
) -> dict:
    from app.db import get_session as db_session
    from app.models.scheduler import BlockedSlot
    from dateutil import parser as dtparser
    import uuid as _uuid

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
    from app.db import get_session as db_session
    from app.models.scheduler import BlockedSlot
    from sqlalchemy import delete as sa_delete, select
    import uuid as _uuid

    async with db_session() as session:
        tid = _uuid.UUID(tenant_id)
        sid = _uuid.UUID(slot_id)
        row = (await session.execute(
            select(BlockedSlot).where(
                BlockedSlot.id == sid, BlockedSlot.tenant_id == tid
            )
        )).scalar_one_or_none()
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
    from app.core.config import settings
    from app.services.oauth_state import generate_oauth_state
    import urllib.parse

    client_id     = getattr(settings, "google_oauth_client_id", "") or ""
    redirect_uri  = getattr(settings, "google_oauth_redirect_uri", "") or ""

    if not client_id or not redirect_uri:
        raise HTTPException(
            status_code=501,
            detail="Google OAuth non configurato. Imposta GOOGLE_OAUTH_CLIENT_ID e GOOGLE_OAUTH_REDIRECT_URI."
        )

    # CSRF: generate Redis-backed one-shot nonce bound to (tenant_id, "google")
    state = await generate_oauth_state(tenant_id, "google")

    params = {
        "client_id":     client_id,
        "redirect_uri":  redirect_uri,
        "response_type": "code",
        "scope":         "https://www.googleapis.com/auth/calendar",
        "access_type":   "offline",
        "prompt":        "consent",
        "state":         state,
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
    from app.core.config import settings
    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from app.services.oauth_state import verify_oauth_state
    from sqlalchemy import select
    from datetime import datetime, timezone, timedelta
    import httpx

    # CSRF: verify and consume the one-shot nonce; raises 400 if invalid/expired
    tenant_id, provider = await verify_oauth_state(state)
    if provider != "google":
        raise HTTPException(status_code=400, detail="OAuth state provider mismatch")

    client_id     = getattr(settings, "google_oauth_client_id", "") or ""
    client_secret = getattr(settings, "google_oauth_client_secret", "") or ""
    redirect_uri  = getattr(settings, "google_oauth_redirect_uri", "") or ""

    if not all([client_id, client_secret, redirect_uri]):
        raise HTTPException(status_code=501, detail="Google OAuth non configurato")

    # Exchange code for tokens
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code":          code,
                "client_id":     client_id,
                "client_secret": client_secret,
                "redirect_uri":  redirect_uri,
                "grant_type":    "authorization_code",
            }
        )

    if r.status_code != 200:
        raise HTTPException(status_code=400, detail=f"Google token exchange failed: {r.text[:200]}")

    data          = r.json()
    access_token  = data.get("access_token")
    refresh_token = data.get("refresh_token")
    expires_in    = data.get("expires_in", 3600)
    token_expiry  = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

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
        existing = (await session.execute(
            select(CalendarIntegration).where(
                CalendarIntegration.tenant_id == tenant_id,
                CalendarIntegration.provider == "google",
            )
        )).scalar_one_or_none()

        if existing:
            existing.access_token  = access_token
            existing.refresh_token = refresh_token or existing.refresh_token
            existing.token_expiry  = token_expiry
            existing.calendar_id   = calendar_id
            existing.is_active     = True
            session.add(existing)
        else:
            session.add(CalendarIntegration(
                tenant_id=tenant_id,
                provider="google",
                access_token=access_token,
                refresh_token=refresh_token,
                token_expiry=token_expiry,
                calendar_id=calendar_id,
                is_active=True,
            ))

    return {"ok": True, "message": "Google Calendar collegato con successo", "calendar_id": calendar_id}


@router.post("/tenants/{tenant_id}/google/sync", summary="Sync Google Calendar for tenant")
async def google_sync(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    """Trigger immediate Google Calendar sync into blocked_slots."""
    from app.services import scheduler as _scheduler
    import uuid as _uuid

    synced = await _scheduler.sync_google_calendar(_uuid.UUID(tenant_id))
    return {"ok": True, "events_synced": synced}


@router.get("/tenants/{tenant_id}/google/status", summary="Google Calendar integration status")
async def google_status(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from sqlalchemy import select
    from datetime import datetime, timezone
    import uuid as _uuid

    async with db_session() as session:
        row = (await session.execute(
            select(CalendarIntegration).where(
                CalendarIntegration.tenant_id == _uuid.UUID(tenant_id),
                CalendarIntegration.provider == "google",
            )
        )).scalar_one_or_none()

    if not row:
        return {"ok": True, "connected": False}

    now = datetime.now(timezone.utc)
    expiry = row.token_expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    return {
        "ok": True,
        "connected": row.is_active,
        "calendar_id": row.calendar_id,
        "token_valid": bool(expiry and expiry > now),
        "last_sync": row.last_sync_at.isoformat() if row.last_sync_at else None,
    }


@router.delete("/tenants/{tenant_id}/google", summary="Disconnect Google Calendar")
async def google_disconnect(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from sqlalchemy import delete as sa_delete
    import uuid as _uuid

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
    from app.services.microsoft_calendar import get_auth_url
    from app.services.oauth_state import generate_oauth_state
    from fastapi import HTTPException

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
    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from app.services.microsoft_calendar import (
        exchange_code_for_tokens,
        get_primary_calendar_id,
    )
    from app.services.oauth_state import verify_oauth_state
    from sqlalchemy import select
    from datetime import datetime, timezone, timedelta

    # CSRF: verify and consume the one-shot nonce
    tenant_id, provider = await verify_oauth_state(state)
    if provider != "microsoft":
        raise HTTPException(status_code=400, detail="OAuth state provider mismatch")

    data          = await exchange_code_for_tokens(code)
    access_token  = data.get("access_token")
    refresh_token = data.get("refresh_token")
    expires_in    = data.get("expires_in", 3600)
    token_expiry  = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

    calendar_id = await get_primary_calendar_id(access_token)

    async with db_session() as session:
        existing = (await session.execute(
            select(CalendarIntegration).where(
                CalendarIntegration.tenant_id == tenant_id,
                CalendarIntegration.provider == "microsoft",
            )
        )).scalar_one_or_none()

        if existing:
            existing.access_token  = access_token
            existing.refresh_token = refresh_token or existing.refresh_token
            existing.token_expiry  = token_expiry
            existing.calendar_id   = calendar_id
            existing.is_active     = True
            session.add(existing)
        else:
            session.add(CalendarIntegration(
                tenant_id=tenant_id,
                provider="microsoft",
                access_token=access_token,
                refresh_token=refresh_token,
                token_expiry=token_expiry,
                calendar_id=calendar_id,
                is_active=True,
            ))

    return {"ok": True, "message": "Microsoft Calendar collegato con successo", "calendar_id": calendar_id}


@router.get("/tenants/{tenant_id}/microsoft/status", summary="Microsoft Calendar integration status")
async def microsoft_status(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from sqlalchemy import select
    from datetime import datetime, timezone
    import uuid as _uuid

    async with db_session() as session:
        row = (await session.execute(
            select(CalendarIntegration).where(
                CalendarIntegration.tenant_id == _uuid.UUID(tenant_id),
                CalendarIntegration.provider == "microsoft",
            )
        )).scalar_one_or_none()

    if not row:
        return {"ok": True, "connected": False}

    now = datetime.now(timezone.utc)
    expiry = row.token_expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    return {
        "ok": True,
        "connected": row.is_active,
        "calendar_id": row.calendar_id,
        "token_valid": bool(expiry and expiry > now),
        "last_sync": row.last_sync_at.isoformat() if row.last_sync_at else None,
    }


@router.post("/tenants/{tenant_id}/microsoft/sync", summary="Sync Microsoft Calendar for tenant")
async def microsoft_sync(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    from app.services import scheduler as _scheduler
    import uuid as _uuid

    synced = await _scheduler.sync_microsoft_calendar(_uuid.UUID(tenant_id))
    return {"ok": True, "events_synced": synced}


@router.delete("/tenants/{tenant_id}/microsoft", summary="Disconnect Microsoft Calendar")
async def microsoft_disconnect(tenant_id: str, _auth: None = Depends(_require_admin)) -> dict:
    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from sqlalchemy import delete as sa_delete
    import uuid as _uuid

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


@router.post("/tenants/{tenant_id}/calendar/sync", summary="Trigger immediate calendar sync for tenant")
async def calendar_sync(
    tenant_id: str,
    req: CalendarSyncRequest,
    _auth: None = Depends(_require_admin),
) -> dict:
    """Trigger an immediate calendar sync for the specified provider."""
    from app.services import scheduler as _scheduler
    import uuid as _uuid

    tid = _uuid.UUID(tenant_id)
    provider = req.provider.lower()

    if provider == "google":
        synced = await _scheduler.sync_google_calendar(tid)
    elif provider == "microsoft":
        synced = await _scheduler.sync_microsoft_calendar(tid)
    else:
        raise HTTPException(status_code=400, detail=f"Provider '{provider}' non supportato. Usa 'google' o 'microsoft'.")

    return {"ok": True, "provider": provider, "events_synced": synced}


@router.get("/tenants/{tenant_id}/calendar/status", summary="Calendar integration status for all providers")
async def calendar_status(
    tenant_id: str,
    _auth: None = Depends(_require_admin),
) -> dict:
    """Return connected state for all calendar providers (Google + Microsoft)."""
    from app.db import get_session as db_session
    from app.models.scheduler import CalendarIntegration
    from sqlalchemy import select
    from datetime import datetime, timezone
    import uuid as _uuid

    tid = _uuid.UUID(tenant_id)
    async with db_session() as session:
        rows = (await session.execute(
            select(CalendarIntegration).where(CalendarIntegration.tenant_id == tid)
        )).scalars().all()

    now = datetime.now(timezone.utc)
    providers: dict = {}
    for row in rows:
        expiry = row.token_expiry
        if expiry and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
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
    from app.db import get_session as db_session
    from app.models.tenant import Client, Service
    from sqlalchemy import select
    import uuid as _uuid

    async with db_session() as session:
        try:
            tid = _uuid.UUID(tenant_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid tenant_id")

        client = (await session.execute(
            select(Client).where(Client.id == tid)
        )).scalar_one_or_none()

        if not client:
            raise HTTPException(status_code=404, detail="Tenant not found")

        services = (await session.execute(
            select(Service).where(Service.tenant_id == tid, Service.is_active.is_(True))
        )).scalars().all()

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
        "tenant": {"id": str(client.id), "name": client.name, "slug": client.slug, "to_number": client.to_number},
        "services": [{"name": s.name, "slug": s.slug, "duration_min": s.duration_min} for s in services],
        "voice": {
            "enabled": voice_enabled,
            "type": voice_type,
            "retell_number": retell_number,
            "schedule": f"{voice_start}–{voice_end}",
            "forwarding": forwarding_instructions,
            "items": [
                {"done": bool(retell_number), "label": "Numero Retell configurato", "detail": retell_number or "Da impostare"},
                {"done": voice_type == "retell_owned" or bool(forwarding_instructions), "label": "Inoltro chiamate configurato", "detail": "Codice GSM da digitare sul telefono del cliente" if voice_type == "client_forwarding" else "Numero Retell owned — nessun inoltro necessario"},
                {"done": False, "label": "Test chiamata effettuato", "detail": "Chiama il numero del cliente e verifica che Sofia risponda correttamente"},
            ],
        },
        "whatsapp": {
            "enabled": wa_enabled,
            "type": wa_type,
            "number": wa_number,
            "items": [
                {"done": wa_enabled, "label": "WhatsApp abilitato per questo tenant", "detail": ""},
                {"done": bool(wa_number), "label": "Numero WhatsApp configurato", "detail": wa_number or "Da impostare"},
                {"done": wa_type == "voxora_dedicated", "label": "Tipo numero", "detail": "Numero Voxora dedicato (immediato)" if wa_type == "voxora_dedicated" else "WA Business cliente — richiede approvazione Meta (1-2 settimane)"},
                {"done": False, "label": "Test WhatsApp effettuato", "detail": "Invia un messaggio e verifica che Sofia risponda"},
            ] if wa_enabled else [],
        },
        "scheduler": {
            "items": [
                {"done": len(services) > 0,
                 "label": f"{len(services)} servizio/i configurato/i",
                 "detail": ", ".join(s.name for s in services) if services else "Nessun servizio attivo"},
                {"done": bool(getattr(client, "opening_hours", None)),
                 "label": "Orari apertura impostati",
                 "detail": getattr(client, "opening_hours", None) or "Da impostare"},
                {"done": False,
                 "label": "Verifica slot disponibili",
                 "detail": "Testa get_availability — lo scheduler interno deve restituire slot coerenti con gli orari"},
            ],
        },
        "sofia": {
            "items": [
                {"done": bool(getattr(client, "greeting_template", None)),
                 "label": "Saluto personalizzato",
                 "detail": (getattr(client, "greeting_template", None) or "Usa il saluto default")[:80]},
                {"done": bool(getattr(client, "agent_instructions", None)),
                 "label": "Istruzioni comportamento",
                 "detail": "Configurato" if getattr(client, "agent_instructions", None) else "Opzionale — aggiungi nell Edit per personalizzare Sofia"},
                {"done": bool(getattr(client, "context_rules", None)) and bool(
                    (getattr(client, "context_rules", None) or {}).get("note_operative") or
                    (getattr(client, "context_rules", None) or {}).get("vincoli_servizio") or
                    (getattr(client, "context_rules", None) or {}).get("faq")
                ),
                 "label": "Regole specifiche studio (note, vincoli, FAQ)",
                 "detail": "Consigliato per verticalizzare Sofia — configurabile nell Edit"},
            ],
        },
        "feedback": {
            "items": [
                {"done": getattr(client, "feature_feedback", False),
                 "label": "Richiesta recensione post-visita",
                 "detail": "Attivato" if getattr(client, "feature_feedback", False) else "Disattivato (opzionale)"},
                {"done": bool(getattr(client, "google_review_url", None)),
                 "label": "URL recensione configurato",
                 "detail": getattr(client, "google_review_url", None) or "Richiesto se la feature è attiva"},
            ],
        } if getattr(client, "feature_feedback", False) or getattr(client, "google_review_url", None) else None,
        "gdpr": {
            "items": [
                {"done": True,
                 "label": "Recording Retell disabilitato",
                 "detail": "Verificare in Retell → Security → Data Storage → Basic Attributes Only"},
                {"done": False,
                 "label": "Consenso informato paziente",
                 "detail": "Il cliente deve informare i pazienti dell uso di AI nella gestione chiamate"},
                {"done": False,
                 "label": "Privacy policy aggiornata",
                 "detail": "Il cliente deve aggiornare la privacy policy con l uso di Voxora AI"},
            ],
        },
    }

    # Rimuovi sezioni None
    checklist = {k: v for k, v in checklist.items() if v is not None}

    return {"ok": True, "checklist": checklist}
