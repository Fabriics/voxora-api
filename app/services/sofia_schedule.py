"""
Sofia schedule helper — determina se Sofia è attiva in questo momento.

Logica a priorità decrescente:
  1. sofia_whatsapp_active == False  → OFF (manuale)
  2. sofia_whatsapp_snooze_until > now → OFF (snooze temporaneo)
  3. sofia_whatsapp_active_hours is None → ON (sempre attiva)
  4. active_hours JSONB → verifica finestra per giorno corrente

Gestione cross-midnight:
  Una finestra con next_day=True copre:
    - giorno D  dal momento `start` fino alle 24:00
    - giorno D+1 da 00:00 fino al momento `end` (escluso)

Timezone: usa tenant.timezone (default "Europe/Rome").
"""
from __future__ import annotations

from datetime import datetime, time
from typing import TYPE_CHECKING, Any

import pytz

if TYPE_CHECKING:
    from app.services.tenant import TenantWithServices

_DAY_NAMES = [
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
]

_DEFAULT_TIMEZONE = "Europe/Rome"


def _parse_hhmm(value: str) -> time:
    """Parse 'HH:MM' → datetime.time. Raises ValueError on bad format."""
    h, m = value.split(":")
    return time(int(h), int(m))


def _is_in_window(
    now_time: time,
    now_weekday: int,       # 0=Monday … 6=Sunday
    day_name: str,
    window: dict[str, Any],
) -> bool:
    """Return True if now falls inside a single schedule window."""
    start = _parse_hhmm(window["start"])
    end = _parse_hhmm(window["end"])
    next_day: bool = bool(window.get("next_day", False))
    day_idx = _DAY_NAMES.index(day_name)

    if not next_day:
        # Same-day window: start ≤ now < end, must be the same weekday.
        return now_weekday == day_idx and start <= now_time < end

    # Cross-midnight window (e.g., 18:00 Mon → 12:00 Tue).
    # Part 1: today is day_idx and time ≥ start
    if now_weekday == day_idx and now_time >= start:
        return True
    # Part 2: today is (day_idx + 1) % 7 and time < end
    if now_weekday == (day_idx + 1) % 7 and now_time < end:
        return True
    return False


def is_sofia_active_now(
    tenant: "TenantWithServices",
    channel: str = "whatsapp",
    now: datetime | None = None,
) -> tuple[bool, str]:
    """
    Determine if Sofia should respond on the given channel right now.

    Returns (is_active: bool, reason: str).

    Reason values:
      "manually_off"   — toggle globale disattivato
      "snoozed"        — snooze temporaneo ancora attivo
      "always_on"      — attiva_hours non configurato
      "in_schedule"    — dentro una finestra oraria
      "out_of_schedule"— fuori da tutte le finestre orarie
    """
    if channel != "whatsapp":
        # Voice and other channels: not yet implemented, default ON.
        return True, "always_on"

    # 1. Toggle manuale
    active: bool = getattr(tenant, "sofia_whatsapp_active", True)
    if not active:
        return False, "manually_off"

    # 2. Snooze temporaneo
    tz_name: str = getattr(tenant, "timezone", None) or _DEFAULT_TIMEZONE
    try:
        tz = pytz.timezone(tz_name)
    except pytz.UnknownTimeZoneError:
        tz = pytz.timezone(_DEFAULT_TIMEZONE)

    if now is None:
        now = datetime.now(tz=pytz.utc)
    now_local = now.astimezone(tz)

    snooze_until: datetime | None = getattr(tenant, "sofia_whatsapp_snooze_until", None)
    if snooze_until is not None:
        # Ensure aware datetime for comparison
        if snooze_until.tzinfo is None:
            snooze_until = pytz.utc.localize(snooze_until)
        if now <= snooze_until:
            return False, "snoozed"

    # 3. No schedule configured → always on
    active_hours: dict | None = getattr(tenant, "sofia_whatsapp_active_hours", None)
    if not active_hours:
        return True, "always_on"

    # 4. Check schedule
    now_time = now_local.time()
    now_weekday = now_local.weekday()  # 0=Monday, 6=Sunday

    for day_name, windows in active_hours.items():
        if day_name not in _DAY_NAMES:
            continue
        for window in windows:
            try:
                if _is_in_window(now_time, now_weekday, day_name, window):
                    return True, "in_schedule"
            except (ValueError, KeyError):
                continue

    return False, "out_of_schedule"
