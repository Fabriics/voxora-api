"""
Tests for Fix C6 — idempotency key harmonised across chat.py and retell.py.

Two regressions guarded:
  R1: idempotency_key must be derived from (session_id, reservation_id).
      Same session retrying the same reservation → same key.
      New reservation (after slot change) → new key.
  R2: An IntegrityError on duplicate INSERT must NOT bubble up as a 500.
      Instead the existing booking is recovered and returned (idempotent).
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.tenant import Booking, Reservation


TENANT_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
SERVICE_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
RESV_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")


def _make_tenant():
    svc = types.SimpleNamespace(
        id=SERVICE_ID, slug="visita", name="Visita", duration_min=30, is_active=True
    )
    return types.SimpleNamespace(
        id=TENANT_ID,
        timezone="Europe/Rome",
        services=[svc],
        owner_phone=None,
        feature_owner_approval=False,
        owner_approval_timeout_hours=2,
    )


def _make_reservation():
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    r = MagicMock(spec=Reservation)
    r.id = RESV_ID
    r.tenant_id = TENANT_ID
    r.service_id = SERVICE_ID
    r.start_iso_utc = now + timedelta(hours=1)
    r.end_iso_utc = now + timedelta(hours=1, minutes=30)
    return r


def _patch_chat_dependencies(monkeypatch, *, raise_integrity_on_insert=False,
                              recovered_booking=None):
    """Wire chat.py:_tool_create_booking dependencies. Returns state dict."""
    import app.routers.chat as chat_module

    state = {"sessions": [], "inserts": [], "saved_booking": None}

    @asynccontextmanager
    async def fake_session(*_args, **_kwargs):
        s = MagicMock()
        cur = {"queries": [], "kwargs": dict(_kwargs)}
        state["sessions"].append(cur)

        select_count = {"n": 0}

        async def fake_execute(stmt, *_a, **_k):
            cur["queries"].append(stmt)
            r = MagicMock()

            sql = str(stmt).lower()
            # First SELECT: lookup active reservation. Return one.
            if "select" in sql and "reservations" in sql and select_count["n"] == 0:
                select_count["n"] += 1
                r.scalar_one_or_none = MagicMock(return_value=_make_reservation())
                return r
            # Subsequent SELECT: lookup booking by idempotency_key (recovery path).
            if "select" in sql and "bookings" in sql:
                r.scalar_one_or_none = MagicMock(return_value=recovered_booking)
                return r
            # UPDATE Reservation set status='used'.
            r.rowcount = 1
            r.scalar_one_or_none = MagicMock(return_value=None)
            return r

        s.execute = AsyncMock(side_effect=fake_execute)

        def fake_add(obj):
            state["inserts"].append(obj)
            if raise_integrity_on_insert and isinstance(obj, Booking):
                raise IntegrityError("INSERT", {}, Exception("duplicate idempotency_key"))

        s.add = MagicMock(side_effect=fake_add)
        yield s

    monkeypatch.setattr(chat_module, "get_session", fake_session)

    async def fake_enqueue(*_a, **_k):
        return None

    monkeypatch.setattr(
        "app.workers.registry.enqueue_job", fake_enqueue, raising=False
    )

    async def fake_gcal(*_a, **_k):
        return True

    monkeypatch.setattr(
        chat_module._scheduler, "write_booking_to_google_calendar", fake_gcal
    )
    return state


# ── Idempotency key shape ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_idempotency_key_uses_session_and_reservation_id(monkeypatch):
    """The first INSERT carries idempotency_key == 'booking:{sess}:{resv_id}'."""
    import app.routers.chat as chat_module

    state = _patch_chat_dependencies(monkeypatch)

    await chat_module._tool_create_booking(
        args={"patient_name": "Mario Rossi", "patient_phone": "+393381234567"},
        tenant=_make_tenant(),
        session_id="sess-abc",
    )

    booking_inserts = [o for o in state["inserts"] if isinstance(o, Booking)]
    assert len(booking_inserts) == 1
    assert booking_inserts[0].idempotency_key == f"booking:sess-abc:{RESV_ID}", \
        f"got {booking_inserts[0].idempotency_key!r}"


# ── Integrity collision recovery ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_integrity_error_recovers_existing_booking(monkeypatch):
    """If INSERT fails with IntegrityError, existing booking is fetched and
    the function returns success — no exception bubbles up."""
    import app.routers.chat as chat_module

    existing = MagicMock(spec=Booking)
    existing.id = uuid.uuid4()
    existing.idempotency_key = f"booking:sess-abc:{RESV_ID}"

    state = _patch_chat_dependencies(
        monkeypatch,
        raise_integrity_on_insert=True,
        recovered_booking=existing,
    )

    # Should NOT raise.
    msg, ui = await chat_module._tool_create_booking(
        args={"patient_name": "Mario Rossi", "patient_phone": "+393381234567"},
        tenant=_make_tenant(),
        session_id="sess-abc",
    )

    # User-facing message must indicate confirmation, not a generic error.
    assert msg, "expected non-empty user message on idempotent retry"
    assert "errore" not in msg.lower() and "problema" not in msg.lower(), \
        f"idempotent retry must return success, got: {msg}"


@pytest.mark.asyncio
async def test_integrity_error_without_recovery_reraises(monkeypatch):
    """If IntegrityError fires but no booking can be recovered (truly broken
    invariant), the error must bubble up — not be silently swallowed."""
    import app.routers.chat as chat_module

    state = _patch_chat_dependencies(
        monkeypatch,
        raise_integrity_on_insert=True,
        recovered_booking=None,  # nothing to recover
    )

    with pytest.raises(IntegrityError):
        await chat_module._tool_create_booking(
            args={"patient_name": "Mario", "patient_phone": "+393381234567"},
            tenant=_make_tenant(),
            session_id="sess-broken",
        )
