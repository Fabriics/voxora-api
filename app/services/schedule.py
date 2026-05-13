"""
Schedule utilities — per-channel active window check.

Ogni canale (voce, WhatsApp) ha la propria finestra oraria indipendente.
Supporta finestre cross-midnight (es. 18:00-09:00) e qualsiasi giorno.

Esempio casi d'uso:
  Sofia sempre attiva        → start="00:00"  end="23:59"  days="everyday"
  Sofia solo dopo le 18      → start="18:00"  end="09:00"  days="mon-fri"
  Sofia solo 09:00-11:00     → start="09:00"  end="11:00"  days="everyday"
  Sofia solo nei weekend     → start="00:00"  end="23:59"  days="weekends"
  Sofia fuori orario ufficio → start="18:00"  end="09:00"  days="everyday"
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytz

from app.core.logging import get_logger

logger = get_logger(__name__)

# ── Core window check ─────────────────────────────────────────────────────────


def is_channel_active(
    start: str,
    end: str,
    days: str,
    timezone_str: str,
) -> bool:
    """
    Returns True if the current moment falls inside the given window.

    start / end: "HH:MM" strings.
    days: 'everyday' | 'mon-fri' | 'mon-sat' | 'weekends'
    timezone_str: IANA timezone name, e.g. 'Europe/Rome'

    Cross-midnight window: if start > end (e.g. "18:00"-"09:00"),
    Sofia is active when time >= start OR time < end.
    """
    try:
        start = (start or "00:00").strip()
        end = (end or "23:59").strip()
        days = (days or "everyday").lower().strip()
        tz_name = timezone_str or "Europe/Rome"

        # "always active" shortcut — 00:00 to 23:59 = 24/7
        if start == "00:00" and end in ("23:59", "24:00"):
            if days == "everyday":
                return True  # skip DB + timezone entirely

        tz = pytz.timezone(tz_name)
        now = datetime.now(tz)

        # ── Day of week ───────────────────────────────────────────────────
        # 0=Mon 1=Tue 2=Wed 3=Thu 4=Fri 5=Sat 6=Sun
        weekday = now.weekday()
        if days == "mon-fri" and weekday >= 5:
            return False
        if days == "mon-sat" and weekday == 6:
            return False
        if days == "weekends" and weekday < 5:
            return False
        # "everyday" passes

        # ── Time window ───────────────────────────────────────────────────
        sh, sm = map(int, start.split(":"))
        eh, em = map(int, end.split(":"))
        current = now.hour * 60 + now.minute
        start_m = sh * 60 + sm
        end_m = eh * 60 + em

        if start_m == end_m:
            return True  # edge case: same time = full 24h
        elif start_m < end_m:
            # Normal window: e.g. 09:00–18:00
            return start_m <= current < end_m
        else:
            # Cross-midnight: e.g. 18:00–09:00
            # Active when >= 18:00 OR < 09:00
            return current >= start_m or current < end_m

    except Exception as exc:
        logger.warning("schedule_check_failed", error=str(exc))
        return True  # fail-open: don't block customers


# ── Per-channel helpers ───────────────────────────────────────────────────────


def sofia_should_handle_voice(tenant: Any) -> bool:
    """True if Sofia should pick up a voice call for this tenant right now."""
    if not getattr(tenant, "sofia_voice_enabled", True):
        return False
    return is_channel_active(
        start=getattr(tenant, "sofia_voice_start", "00:00") or "00:00",
        end=getattr(tenant, "sofia_voice_end", "23:59") or "23:59",
        days=getattr(tenant, "sofia_voice_days", "everyday") or "everyday",
        timezone_str=getattr(tenant, "timezone", "Europe/Rome") or "Europe/Rome",
    )


def sofia_should_handle_whatsapp(tenant: Any) -> bool:
    """True if Sofia should reply to a WhatsApp message for this tenant right now."""
    if not getattr(tenant, "sofia_whatsapp_enabled", False):
        return False
    return is_channel_active(
        start=getattr(tenant, "sofia_whatsapp_start", "00:00") or "00:00",
        end=getattr(tenant, "sofia_whatsapp_end", "23:59") or "23:59",
        days=getattr(tenant, "sofia_whatsapp_days", "everyday") or "everyday",
        timezone_str=getattr(tenant, "timezone", "Europe/Rome") or "Europe/Rome",
    )


# ── User-facing messages ──────────────────────────────────────────────────────


def get_inactive_voice_message(tenant: Any) -> str:
    """
    Spoken message when Sofia is outside her active voice window.
    Read aloud by Retell — keep it short and clear.
    """
    name = getattr(tenant, "name", "questo studio")
    start = getattr(tenant, "sofia_voice_start", "00:00") or "00:00"
    end = getattr(tenant, "sofia_voice_end", "23:59") or "23:59"
    days = (getattr(tenant, "sofia_voice_days", "everyday") or "everyday").lower()

    days_it = {
        "mon-fri": "dal lunedì al venerdì",
        "mon-sat": "dal lunedì al sabato",
        "weekends": "nel weekend",
        "everyday": "tutti i giorni",
    }.get(days, "nei giorni previsti")

    # Cross-midnight: invert the description
    sh = int(start.split(":")[0])
    eh = int(end.split(":")[0])
    if sh > eh:
        # Active after hours: describe when NOT active (business hours)
        return (
            f"Grazie per aver chiamato {name}. "
            f"In questo momento il personale dello studio è disponibile. "
            "La invitiamo a richiamare in orario lavorativo "
            "oppure a lasciare un messaggio su WhatsApp. Arrivederci."
        )
    else:
        return (
            f"Grazie per aver chiamato {name}. "
            f"Il servizio di prenotazione automatica è attivo "
            f"{days_it} dalle {start} alle {end}. "
            "La invitiamo a richiamare in quell'orario. Arrivederci."
        )
