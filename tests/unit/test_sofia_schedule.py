"""
Unit tests for app/services/sofia_schedule.py

Covers is_sofia_active_now with all branches:
  manually_off, snoozed, always_on, in_schedule, out_of_schedule.
Includes cross-midnight (next_day=True) boundary cases and timezone handling.
"""
from __future__ import annotations

import types
from datetime import datetime, timezone, timedelta

import pytz
import pytest

from app.services.sofia_schedule import is_sofia_active_now


def _make_tenant(
    *,
    sofia_whatsapp_active: bool = True,
    sofia_whatsapp_snooze_until: datetime | None = None,
    sofia_whatsapp_active_hours: dict | None = None,
    sofia_whatsapp_off_message: str | None = None,
    tz: str = "Europe/Rome",
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        timezone=tz,
        sofia_whatsapp_active=sofia_whatsapp_active,
        sofia_whatsapp_snooze_until=sofia_whatsapp_snooze_until,
        sofia_whatsapp_active_hours=sofia_whatsapp_active_hours,
        sofia_whatsapp_off_message=sofia_whatsapp_off_message,
    )


def _utc(year, month, day, hour, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


# ── 1. Toggle manuale OFF ────────────────────────────────────────────────────

def test_manually_off():
    tenant = _make_tenant(sofia_whatsapp_active=False)
    active, reason = is_sofia_active_now(tenant, now=_utc(2026, 5, 7, 10))
    assert active is False
    assert reason == "manually_off"


# ── 2. Snooze attivo ────────────────────────────────────────────────────────

def test_snoozed_future():
    snooze = _utc(2026, 5, 7, 12)  # snooze until 12:00 UTC
    tenant = _make_tenant(sofia_whatsapp_snooze_until=snooze)
    now = _utc(2026, 5, 7, 10)    # 10:00 UTC < 12:00 → snoozed
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is False
    assert reason == "snoozed"


def test_snooze_expired():
    snooze = _utc(2026, 5, 7, 8)   # snooze until 08:00 UTC
    tenant = _make_tenant(sofia_whatsapp_snooze_until=snooze)
    now = _utc(2026, 5, 7, 10)     # 10:00 UTC > 08:00 → snooze expired
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is True
    assert reason == "always_on"


# ── 3. No schedule → sempre attiva ──────────────────────────────────────────

def test_always_on_no_schedule():
    tenant = _make_tenant(sofia_whatsapp_active_hours=None)
    active, reason = is_sofia_active_now(tenant, now=_utc(2026, 5, 7, 3))
    assert active is True
    assert reason == "always_on"


# ── 4. Schedule normale (same-day window) ───────────────────────────────────

def _thursday_schedule():
    # 2026-05-07 è un giovedì (weekday=3)
    return {
        "thursday": [{"start": "09:00", "end": "17:00", "next_day": False}]
    }


def test_inside_normal_window():
    # 2026-05-07 09:30 UTC → CEST+2 = 11:30, dentro 09-17
    tenant = _make_tenant(sofia_whatsapp_active_hours=_thursday_schedule(), tz="Europe/Rome")
    # 07:30 UTC = 09:30 CEST
    now = _utc(2026, 5, 7, 7, 30)
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is True
    assert reason == "in_schedule"


def test_outside_normal_window():
    # 2026-05-07 18:00 UTC = 20:00 CEST → fuori dalla window 09-17
    tenant = _make_tenant(sofia_whatsapp_active_hours=_thursday_schedule(), tz="Europe/Rome")
    now = _utc(2026, 5, 7, 18, 0)
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is False
    assert reason == "out_of_schedule"


def test_at_window_start_boundary():
    # 07:00 UTC = 09:00 CEST — esattamente sul bordo start → inside
    tenant = _make_tenant(sofia_whatsapp_active_hours=_thursday_schedule(), tz="Europe/Rome")
    now = _utc(2026, 5, 7, 7, 0)
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is True


def test_at_window_end_boundary():
    # 15:00 UTC = 17:00 CEST — esattamente sul bordo end → outside (end escluso)
    tenant = _make_tenant(sofia_whatsapp_active_hours=_thursday_schedule(), tz="Europe/Rome")
    now = _utc(2026, 5, 7, 15, 0)
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is False


# ── 5. Schedule cross-midnight (next_day=True) ──────────────────────────────
# Window: lunedì 18:00 → martedì 12:00  (Europe/Rome = UTC+2 in estate)

def _monday_crossnight_schedule():
    # 2026-05-04 è lunedì
    return {
        "monday": [{"start": "18:00", "end": "12:00", "next_day": True}]
    }


def test_crossnight_inside_first_part():
    # Lunedì 20:00 CEST = 18:00 UTC → dentro la prima metà (≥18:00 lunedì CEST)
    tenant = _make_tenant(
        sofia_whatsapp_active_hours=_monday_crossnight_schedule(), tz="Europe/Rome"
    )
    now = _utc(2026, 5, 4, 18, 0)  # 18:00 UTC = 20:00 CEST lunedì
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is True
    assert reason == "in_schedule"


def test_crossnight_inside_second_part():
    # Martedì 09:00 CEST = 07:00 UTC → dentro la seconda metà (<12:00 martedì CEST)
    tenant = _make_tenant(
        sofia_whatsapp_active_hours=_monday_crossnight_schedule(), tz="Europe/Rome"
    )
    now = _utc(2026, 5, 5, 7, 0)  # 07:00 UTC = 09:00 CEST martedì
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is True
    assert reason == "in_schedule"


def test_crossnight_at_end_boundary_exactly():
    # Martedì 10:00 UTC = 12:00 CEST — end escluso → fuori
    tenant = _make_tenant(
        sofia_whatsapp_active_hours=_monday_crossnight_schedule(), tz="Europe/Rome"
    )
    now = _utc(2026, 5, 5, 10, 0)  # 10:00 UTC = 12:00 CEST martedì
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is False
    assert reason == "out_of_schedule"


def test_crossnight_after_end():
    # Martedì 10:01 UTC = 12:01 CEST → fuori
    tenant = _make_tenant(
        sofia_whatsapp_active_hours=_monday_crossnight_schedule(), tz="Europe/Rome"
    )
    now = _utc(2026, 5, 5, 10, 1)
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is False


# ── 6. Timezone diverso dal default ─────────────────────────────────────────

def test_utc_timezone_tenant():
    # Tenant in UTC, schedule giovedì 09-17 UTC
    schedule = {"thursday": [{"start": "09:00", "end": "17:00", "next_day": False}]}
    tenant = _make_tenant(sofia_whatsapp_active_hours=schedule, tz="UTC")
    # 09:30 UTC giovedì → inside
    now = _utc(2026, 5, 7, 9, 30)
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is True
    # Lo stesso orario con tenant Europe/Rome (09:30 UTC = 11:30 CEST) → dentro window 09-17 CEST
    tenant_rome = _make_tenant(sofia_whatsapp_active_hours=schedule, tz="Europe/Rome")
    active2, _ = is_sofia_active_now(tenant_rome, now=now)
    assert active2 is True  # 11:30 CEST è comunque dentro 09-17


def test_unknown_timezone_falls_back_to_rome():
    schedule = {"thursday": [{"start": "09:00", "end": "17:00", "next_day": False}]}
    tenant = _make_tenant(sofia_whatsapp_active_hours=schedule, tz="Invalid/Zone")
    now = _utc(2026, 5, 7, 7, 30)  # 09:30 CEST → inside
    active, reason = is_sofia_active_now(tenant, now=now)
    assert active is True
