"""
Internal scheduler service — replaces Cal.com entirely.

Generates available time slots from:
  1. tenant_schedules (weekly recurring availability)
  2. Minus: existing confirmed/reserved bookings (DB)
  3. Minus: blocked_slots (manual + Google Calendar + Microsoft Calendar events)

Phase 1: pure DB scheduling
Phase 2: Google Calendar sync (adds events to blocked_slots)
Phase 3: Microsoft Calendar sync (adds events to blocked_slots)
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytz
from sqlalchemy import and_, select

from app.core.logging import get_logger
from app.db import get_session

logger = get_logger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────
MAX_DAYS_AHEAD = 60  # never look more than 60 days into the future
MAX_SLOTS_PER_RESPONSE = 5  # Sofia reads at most 5 slots aloud
RESERVATION_TTL_MIN = 15  # reservation expires after 15 minutes


# ── Main public API ───────────────────────────────────────────────────────────


async def get_available_slots(
    tenant_id: uuid.UUID,
    service_id: uuid.UUID,
    service_duration_min: int,
    slot_interval_min: int | None,
    timezone_str: str,
    date_from: date,
    date_to: date,
    max_slots: int = MAX_SLOTS_PER_RESPONSE,
) -> list[dict[str, str]]:
    """
    Return available slots as list of {start, end} ISO UTC strings.

    Args:
        tenant_id: tenant UUID
        service_id: service UUID (for booking conflict check)
        service_duration_min: how long each appointment lasts
        slot_interval_min: grid interval (e.g. 30min slots for 45min visit)
        timezone_str: IANA timezone for the tenant
        date_from: first day to check (inclusive)
        date_to: last day to check (inclusive)
        max_slots: cap on number of results

    Returns:
        List of dicts: [{"start": "2026-04-14T09:00:00+02:00", "end": "..."}, ...]
    """
    interval = slot_interval_min or service_duration_min
    tz = pytz.timezone(timezone_str or "Europe/Rome")

    # Cap lookahead
    today = datetime.now(tz).date()
    if date_to > today + timedelta(days=MAX_DAYS_AHEAD):
        date_to = today + timedelta(days=MAX_DAYS_AHEAD)
    if date_from < today:
        date_from = today

    from app.models.scheduler import BlockedSlot, TenantSchedule
    from app.models.tenant import Booking

    range_start_utc = datetime.combine(date_from, time.min).replace(tzinfo=UTC)
    range_end_utc = datetime.combine(date_to, time.max).replace(tzinfo=UTC)

    async with get_session(tenant_id=tenant_id) as session:
        # Run all 3 queries in the same session (same transaction, optimal)
        sched_q = session.execute(
            select(TenantSchedule).where(
                TenantSchedule.tenant_id == tenant_id,
                TenantSchedule.is_active.is_(True),
            )
        )
        booking_q = session.execute(
            select(Booking.start_iso_utc, Booking.end_iso_utc).where(
                and_(
                    Booking.tenant_id == tenant_id,
                    Booking.status.in_(["confirmed", "reserved", "pending_approval"]),
                    Booking.start_iso_utc < range_end_utc,
                    Booking.end_iso_utc > range_start_utc,
                )
            )
        )
        # Consider active Reservations (temporary holds, 15 min TTL)
        from datetime import datetime as _dt

        now_utc = _dt.now(UTC)
        from app.models.tenant import Reservation as _Resv

        reservation_q = session.execute(
            select(_Resv.start_iso_utc, _Resv.end_iso_utc).where(
                and_(
                    _Resv.tenant_id == tenant_id,
                    _Resv.status == "active",
                    _Resv.expires_at > now_utc,
                    _Resv.start_iso_utc < range_end_utc,
                    _Resv.end_iso_utc > range_start_utc,
                )
            )
        )
        block_q = session.execute(
            select(BlockedSlot.start_utc, BlockedSlot.end_utc).where(
                and_(
                    BlockedSlot.tenant_id == tenant_id,
                    BlockedSlot.start_utc < range_end_utc,
                    BlockedSlot.end_utc > range_start_utc,
                )
            )
        )
        # Await all three (SQLAlchemy async sessions are sequential within a session,
        # but we avoid redundant session open/close overhead)
        import asyncio as _asyncio

        sched_result, booking_result, block_result, reservation_result = await _asyncio.gather(
            sched_q, booking_q, block_q, reservation_q
        )
        sched_rows = sched_result.scalars().all()
        busy_bookings = list(booking_result.all()) + list(reservation_result.all())
        busy_blocks = block_result.all()

        if not sched_rows:
            logger.info("no_schedules_configured", tenant_id=str(tenant_id))
            return []

    # Merge all busy intervals
    busy = [(r.start_iso_utc, r.end_iso_utc) for r in busy_bookings] + [
        (r.start_utc, r.end_utc) for r in busy_blocks
    ]

    # Build schedule lookup: day_of_week → list of (start_time, end_time)
    sched_by_day: dict[int, list[tuple[time, time]]] = {}
    for s in sched_rows:
        sched_by_day.setdefault(s.day_of_week, []).append((s.start_time, s.end_time))

    # Generate slots day by day
    results: list[dict[str, str]] = []
    current_date = date_from

    while current_date <= date_to and len(results) < max_slots:
        dow = current_date.weekday()  # 0=Monday
        day_windows = sched_by_day.get(dow, [])

        for win_start, win_end in day_windows:
            slot_start_local = tz.localize(datetime.combine(current_date, win_start))
            win_end_local = tz.localize(datetime.combine(current_date, win_end))

            # Don't return slots in the past
            now_local = datetime.now(tz)
            if slot_start_local < now_local:
                # Advance to next slot after now
                elapsed = (now_local - slot_start_local).total_seconds() / 60
                steps = int(elapsed // interval) + 1
                slot_start_local = slot_start_local + timedelta(minutes=interval * steps)

            while slot_start_local + timedelta(minutes=service_duration_min) <= win_end_local:
                slot_end_local = slot_start_local + timedelta(minutes=service_duration_min)

                # Convert to UTC for conflict check
                slot_start_utc = slot_start_local.astimezone(pytz.utc)
                slot_end_utc = slot_end_local.astimezone(pytz.utc)

                # Check conflicts
                conflict = any(
                    slot_start_utc < b_end and slot_end_utc > b_start
                    for b_start, b_end in busy
                    if b_start and b_end
                )

                if not conflict:
                    results.append(
                        {
                            "start": slot_start_local.isoformat(),
                            "end": slot_end_local.isoformat(),
                        }
                    )
                    if len(results) >= max_slots:
                        break

                slot_start_local += timedelta(minutes=interval)

        current_date += timedelta(days=1)

    return results


async def check_slot_in_schedule(
    tenant_id: uuid.UUID,
    slot_start: datetime,
    slot_end: datetime,
    timezone_str: str,
) -> bool:
    """Return True if slot_start–slot_end falls within configured schedule windows."""
    from app.models.scheduler import TenantSchedule

    tz = pytz.timezone(timezone_str or "Europe/Rome")
    local_start = slot_start.astimezone(tz)
    local_end = slot_end.astimezone(tz)
    dow = local_start.weekday()  # 0=Monday

    async with get_session(tenant_id=tenant_id) as session:
        sched_rows = (
            (
                await session.execute(
                    select(TenantSchedule).where(
                        TenantSchedule.tenant_id == tenant_id,
                        TenantSchedule.day_of_week == dow,
                        TenantSchedule.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )

    if not sched_rows:
        return False  # no schedule = no availability

    slot_start_t = local_start.time().replace(second=0, microsecond=0)
    slot_end_t = local_end.time().replace(second=0, microsecond=0)

    for s in sched_rows:
        if s.start_time <= slot_start_t and slot_end_t <= s.end_time:
            return True

    return False


async def check_slot_available(
    tenant_id: uuid.UUID,
    slot_start: datetime,
    slot_end: datetime,
    exclude_session_id: str | None = None,
) -> bool:
    """
    Return True if the slot is free.
    Checks bookings, blocked slots AND active reservations (15 min holds).
    `exclude_session_id` permette a una stessa sessione di non competere con se stessa.
    """
    from datetime import datetime as _dt

    async with get_session(tenant_id=tenant_id) as session:
        from app.models.scheduler import BlockedSlot
        from app.models.tenant import Booking, Reservation

        booking_conflict = (
            await session.execute(
                select(Booking.id)
                .where(
                    and_(
                        Booking.tenant_id == tenant_id,
                        Booking.status.in_(["confirmed", "reserved", "pending_approval"]),
                        Booking.start_iso_utc < slot_end,
                        Booking.end_iso_utc > slot_start,
                    )
                )
                .limit(1)
            )
        ).scalar_one_or_none()

        if booking_conflict:
            return False

        # Active reservations (15 min temporary holds)
        now_utc = _dt.now(UTC)
        resv_stmt = select(Reservation.id).where(
            and_(
                Reservation.tenant_id == tenant_id,
                Reservation.status == "active",
                Reservation.expires_at > now_utc,
                Reservation.start_iso_utc < slot_end,
                Reservation.end_iso_utc > slot_start,
            )
        )
        if exclude_session_id:
            resv_stmt = resv_stmt.where(Reservation.session_id != exclude_session_id)
        reservation_conflict = (await session.execute(resv_stmt.limit(1))).scalar_one_or_none()

        if reservation_conflict:
            return False

        block_conflict = (
            await session.execute(
                select(BlockedSlot.id)
                .where(
                    and_(
                        BlockedSlot.tenant_id == tenant_id,
                        BlockedSlot.start_utc < slot_end,
                        BlockedSlot.end_utc > slot_start,
                    )
                )
                .limit(1)
            )
        ).scalar_one_or_none()

        return block_conflict is None


# ── Google Calendar sync (Phase 2) ────────────────────────────────────────────


async def sync_google_calendar(tenant_id: uuid.UUID) -> int:
    """
    Pull events from Google Calendar and upsert them into blocked_slots.
    Returns number of events synced.

    Requires calendar_integrations row with provider='google' and valid tokens.
    """
    import httpx

    from app.models.scheduler import BlockedSlot, CalendarIntegration

    async with get_session(tenant_id=tenant_id) as session:
        integration = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == tenant_id,
                    CalendarIntegration.provider == "google",
                    CalendarIntegration.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()

        if not integration:
            logger.info("no_google_integration", tenant_id=str(tenant_id))
            return 0

        token = await _get_valid_google_token(integration, session)
        if not token:
            logger.warning("google_token_refresh_failed", tenant_id=str(tenant_id))
            return 0

        calendar_id = integration.calendar_id or "primary"

    # Fetch events from Google Calendar API
    now_utc = datetime.now(UTC)
    time_min = now_utc.isoformat()
    time_max = (now_utc + timedelta(days=MAX_DAYS_AHEAD)).isoformat()

    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.get(
            f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events",
            headers={"Authorization": f"Bearer {token}"},
            params={
                "timeMin": time_min,
                "timeMax": time_max,
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": 250,
            },
        )

    if r.status_code != 200:
        logger.error("google_calendar_fetch_failed", status=r.status_code, body=r.text[:200])
        return 0

    events = r.json().get("items", [])
    synced = 0

    async with get_session(tenant_id=tenant_id) as session:
        for evt in events:
            # Skip all-day events (no time component)
            start_raw = evt.get("start", {})
            end_raw = evt.get("end", {})
            if "date" in start_raw and "dateTime" not in start_raw:
                continue

            try:
                from dateutil import parser as dtparser

                start_utc = (
                    dtparser.parse(start_raw["dateTime"]).astimezone(pytz.utc).replace(tzinfo=UTC)
                )
                end_utc = (
                    dtparser.parse(end_raw["dateTime"]).astimezone(pytz.utc).replace(tzinfo=UTC)
                )
            except Exception:
                continue

            ext_id = evt.get("id", "")
            title = evt.get("summary", "Occupato")

            # Upsert: delete old record for this external_id, insert fresh
            from sqlalchemy import delete as sa_delete

            await session.execute(
                sa_delete(BlockedSlot).where(
                    BlockedSlot.tenant_id == tenant_id,
                    BlockedSlot.external_id == ext_id,
                    BlockedSlot.source == "google",
                )
            )
            session.add(
                BlockedSlot(
                    tenant_id=tenant_id,
                    start_utc=start_utc,
                    end_utc=end_utc,
                    source="google",
                    external_id=ext_id,
                    title=title,
                )
            )
            synced += 1

        # Update last_sync_at
        from sqlalchemy import update as sa_update

        await session.execute(
            sa_update(CalendarIntegration)
            .where(CalendarIntegration.id == integration.id)
            .values(last_sync_at=now_utc)
        )

    # Purge old Google events that no longer exist (removed from calendar)
    async with get_session(tenant_id=tenant_id) as session:
        from sqlalchemy import delete as sa_delete

        # Remove all old google blocks in the future that weren't refreshed this sync
        synced_ids = {evt.get("id") for evt in events if evt.get("id")}
        if synced_ids:
            from app.models.scheduler import BlockedSlot

            old_blocks = (
                (
                    await session.execute(
                        select(BlockedSlot).where(
                            BlockedSlot.tenant_id == tenant_id,
                            BlockedSlot.source == "google",
                            BlockedSlot.end_utc > now_utc,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for b in old_blocks:
                if b.external_id and b.external_id not in synced_ids:
                    await session.execute(sa_delete(BlockedSlot).where(BlockedSlot.id == b.id))

    logger.info("google_calendar_synced", tenant_id=str(tenant_id), events=synced)
    return synced


async def write_booking_to_google_calendar(
    tenant_id: uuid.UUID,
    booking_id: uuid.UUID,
) -> bool:
    """
    Write a confirmed booking as an event on Google Calendar.
    Returns True on success.
    """
    import httpx

    from app.models.scheduler import CalendarIntegration
    from app.models.tenant import Booking

    async with get_session(tenant_id=tenant_id) as session:
        integration = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == tenant_id,
                    CalendarIntegration.provider == "google",
                    CalendarIntegration.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()

        if not integration:
            return False

        booking = (
            await session.execute(select(Booking).where(Booking.id == booking_id))
        ).scalar_one_or_none()

        if not booking:
            return False

        token = await _get_valid_google_token(integration, session)
        if not token:
            return False

        calendar_id = integration.calendar_id or "primary"

    # Build Google Calendar event
    event_body = {
        "summary": f"Prenotazione: {booking.patient_name}",
        "description": booking.patient_notes or "",
        "start": {"dateTime": booking.start_iso_utc.isoformat(), "timeZone": "UTC"},
        "end": {"dateTime": booking.end_iso_utc.isoformat(), "timeZone": "UTC"},
        "reminders": {"useDefault": True},
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=event_body,
        )

    if r.status_code not in (200, 201):
        logger.error("google_write_failed", status=r.status_code, body=r.text[:200])
        return False

    # Store Google event ID in booking for future cancellation
    google_event_id = r.json().get("id")
    if google_event_id:
        async with get_session(tenant_id=tenant_id) as session:
            from sqlalchemy import update as sa_update

            await session.execute(
                sa_update(Booking)
                .where(Booking.id == booking_id)
                .values(external_booking_uid=google_event_id)
            )

    return True


async def delete_booking_from_google_calendar(
    tenant_id: uuid.UUID,
    google_event_id: str,
) -> bool:
    """Delete a booking event from Google Calendar."""
    import httpx

    from app.models.scheduler import CalendarIntegration

    async with get_session(tenant_id=tenant_id) as session:
        integration = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == tenant_id,
                    CalendarIntegration.provider == "google",
                    CalendarIntegration.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()

        if not integration:
            return False

        token = await _get_valid_google_token(integration, session)
        if not token:
            return False

        calendar_id = integration.calendar_id or "primary"

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.delete(
            f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{google_event_id}",
            headers={"Authorization": f"Bearer {token}"},
        )

    return r.status_code in (200, 204, 410)  # 410 = already deleted


# ── Token management ──────────────────────────────────────────────────────────


async def _get_valid_google_token(integration: Any, session: Any = None) -> str | None:
    """Return valid access token, refreshing if needed."""
    import httpx

    from app.core.config import settings
    from app.models.scheduler import CalendarIntegration

    now = datetime.now(UTC)

    # Token still valid (with 5 min buffer)
    if integration.token_expiry and integration.access_token:
        expiry = integration.token_expiry
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if expiry > now + timedelta(minutes=5):
            return integration.access_token

    # Refresh token
    if not integration.refresh_token:
        return None

    client_id = getattr(settings, "google_oauth_client_id", "") or ""
    client_secret = getattr(settings, "google_oauth_client_secret", "") or ""

    if not client_id or not client_secret:
        logger.warning("google_oauth_not_configured")
        return None

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": integration.refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )

    if r.status_code != 200:
        logger.error("google_token_refresh_error", status=r.status_code)
        return None

    data = r.json()
    new_token = data.get("access_token")
    expires_in = data.get("expires_in", 3600)
    new_expiry = now + timedelta(seconds=expires_in)

    # Persist refreshed token
    from sqlalchemy import update as sa_update

    if session is not None:
        await session.execute(
            sa_update(CalendarIntegration)
            .where(CalendarIntegration.id == integration.id)
            .values(access_token=new_token, token_expiry=new_expiry)
        )
    else:
        async with get_session() as _sess:
            await _sess.execute(
                sa_update(CalendarIntegration)
                .where(CalendarIntegration.id == integration.id)
                .values(access_token=new_token, token_expiry=new_expiry)
            )

    return new_token


# ══════════════════════════════════════════════════════════════════════════════
#  MICROSOFT CALENDAR (Phase 3)
# ══════════════════════════════════════════════════════════════════════════════


async def _get_valid_microsoft_token(integration: Any, session: Any = None) -> str | None:
    """Return valid Microsoft access token, refreshing if needed."""
    from app.models.scheduler import CalendarIntegration
    from app.services.microsoft_calendar import refresh_access_token

    now = datetime.now(UTC)

    if integration.token_expiry and integration.access_token:
        expiry = integration.token_expiry
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if expiry > now + timedelta(minutes=5):
            return integration.access_token

    if not integration.refresh_token:
        return None

    try:
        data = await refresh_access_token(integration.refresh_token)
    except Exception as exc:
        logger.error("microsoft_token_refresh_error", error=str(exc))
        return None

    new_token = data.get("access_token")
    expires_in = data.get("expires_in", 3600)
    new_expiry = now + timedelta(seconds=expires_in)
    new_refresh = (
        data.get("refresh_token") or integration.refresh_token
    )  # MS rotates refresh tokens

    from sqlalchemy import update as sa_update

    def _persist(sess: Any) -> Any:
        return sess.execute(
            sa_update(CalendarIntegration)
            .where(CalendarIntegration.id == integration.id)
            .values(
                access_token=new_token,
                token_expiry=new_expiry,
                refresh_token=new_refresh,
            )
        )

    if session is not None:
        await _persist(session)
    else:
        async with get_session() as _sess:
            await _persist(_sess)

    return new_token


async def sync_microsoft_calendar(tenant_id: uuid.UUID) -> int:
    """
    Sync Microsoft / Outlook calendar events into blocked_slots for the given tenant.

    Fetches events for the next 60 days, upserts them as blocked_slots
    (source="microsoft"), and purges stale entries.

    Returns the number of events synced.
    """
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import update as sa_update

    from app.models.scheduler import BlockedSlot, CalendarIntegration
    from app.services.microsoft_calendar import list_events

    async with get_session(tenant_id=tenant_id) as session:
        integration = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == tenant_id,
                    CalendarIntegration.provider == "microsoft",
                    CalendarIntegration.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()

        if not integration:
            return 0

        token = await _get_valid_microsoft_token(integration, session)
        if not token:
            logger.warning("microsoft_sync_skipped_no_token", tenant_id=str(tenant_id))
            return 0

        calendar_id = integration.calendar_id or "primary"

    now = datetime.now(UTC)
    start = now - timedelta(hours=1)
    end = now + timedelta(days=60)

    try:
        events = await list_events(token, calendar_id, start, end)
    except Exception as exc:
        logger.error("microsoft_list_events_error", tenant_id=str(tenant_id), error=str(exc))
        return 0

    synced_external_ids: list[str] = []

    async with get_session(tenant_id=tenant_id) as session:
        for event in events:
            if event.get("isCancelled"):
                continue

            ext_id = event.get("id", "")
            subject = event.get("subject", "Outlook event")
            start_dt_raw = event.get("start", {}).get("dateTime", "")
            end_dt_raw = event.get("end", {}).get("dateTime", "")

            if not ext_id or not start_dt_raw or not end_dt_raw:
                continue

            try:
                slot_start = datetime.fromisoformat(start_dt_raw.rstrip("Z")).replace(tzinfo=UTC)
                slot_end = datetime.fromisoformat(end_dt_raw.rstrip("Z")).replace(tzinfo=UTC)
            except ValueError:
                continue

            # Upsert: check if blocked_slot with this external_id already exists
            existing = (
                await session.execute(
                    select(BlockedSlot).where(
                        BlockedSlot.tenant_id == tenant_id,
                        BlockedSlot.external_id == ext_id,
                    )
                )
            ).scalar_one_or_none()

            if existing:
                existing.start_time = slot_start
                existing.end_time = slot_end
                existing.label = subject
                session.add(existing)
            else:
                session.add(
                    BlockedSlot(
                        tenant_id=tenant_id,
                        start_time=slot_start,
                        end_time=slot_end,
                        label=subject,
                        source="microsoft",
                        external_id=ext_id,
                    )
                )

            synced_external_ids.append(ext_id)

        # Purge stale entries from past runs that no longer appear in the feed
        if synced_external_ids:
            await session.execute(
                sa_delete(BlockedSlot).where(
                    BlockedSlot.tenant_id == tenant_id,
                    BlockedSlot.source == "microsoft",
                    BlockedSlot.external_id.notin_(synced_external_ids),
                    BlockedSlot.start_time >= now,
                )
            )

        # Update last_sync_at
        await session.execute(
            sa_update(CalendarIntegration)
            .where(
                CalendarIntegration.tenant_id == tenant_id,
                CalendarIntegration.provider == "microsoft",
            )
            .values(last_sync_at=now)
        )

    logger.info(
        "microsoft_calendar_synced", tenant_id=str(tenant_id), count=len(synced_external_ids)
    )
    return len(synced_external_ids)


async def write_booking_to_microsoft_calendar(
    tenant_id: uuid.UUID,
    booking_id: uuid.UUID,
) -> bool:
    """
    Write a booking as a Microsoft Calendar event.

    Stores the Graph event ID in booking.external_booking_uid for later deletion.
    Returns True on success, False if no active integration or token unavailable.
    """
    from app.models.scheduler import Booking, CalendarIntegration
    from app.services.microsoft_calendar import create_event

    async with get_session(tenant_id=tenant_id) as session:
        integration = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == tenant_id,
                    CalendarIntegration.provider == "microsoft",
                    CalendarIntegration.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()

        if not integration:
            return False

        booking = (
            await session.execute(select(Booking).where(Booking.id == booking_id))
        ).scalar_one_or_none()

        if not booking:
            return False

        token = await _get_valid_microsoft_token(integration, session)
        if not token:
            return False

        calendar_id = integration.calendar_id or "primary"

    try:
        subject = f"Prenotazione: {booking.patient_name or 'Paziente'}"
        start_dt = booking.start_time
        end_dt = booking.end_time
        body_text = f"Paziente: {booking.patient_name}\nTel: {booking.patient_phone}"

        event = await create_event(
            access_token=token,
            calendar_id=calendar_id,
            subject=subject,
            start=start_dt,
            end=end_dt,
            body_text=body_text,
        )
        ms_event_id = event.get("id")
    except Exception as exc:
        logger.error("microsoft_write_booking_failed", booking_id=str(booking_id), error=str(exc))
        return False

    if ms_event_id:
        from sqlalchemy import update as sa_update

        async with get_session(tenant_id=tenant_id) as session:
            await session.execute(
                sa_update(Booking)
                .where(Booking.id == booking_id)
                .values(external_booking_uid=ms_event_id)
            )

    return True


async def delete_booking_from_microsoft_calendar(
    tenant_id: uuid.UUID,
    ms_event_id: str,
) -> bool:
    """
    Delete a booking event from Microsoft Calendar.

    Returns True on success or if event already deleted, False on failure.
    """
    from app.models.scheduler import CalendarIntegration
    from app.services.microsoft_calendar import delete_event

    async with get_session(tenant_id=tenant_id) as session:
        integration = (
            await session.execute(
                select(CalendarIntegration).where(
                    CalendarIntegration.tenant_id == tenant_id,
                    CalendarIntegration.provider == "microsoft",
                    CalendarIntegration.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()

        if not integration:
            return False

        token = await _get_valid_microsoft_token(integration, session)
        if not token:
            return False

        calendar_id = integration.calendar_id or "primary"

    try:
        await delete_event(token, calendar_id, ms_event_id)
        return True
    except Exception as exc:
        logger.error("microsoft_delete_event_failed", event_id=ms_event_id, error=str(exc))
        return False
