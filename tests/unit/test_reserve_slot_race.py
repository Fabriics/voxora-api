"""
Tests for Fix C3 — race condition reserve_slot (advisory lock).

Race condition guarded:
  R1: Two concurrent reserve_slot for the same (tenant, slot) used to both
      pass `check_slot_available` (separate transactions) and then both
      INSERT a Reservation. Now they serialise via pg_advisory_xact_lock,
      and the second one re-checks under the lock and refuses.

These are unit-level tests that verify:
  - The lock SQL is emitted exactly once per call.
  - The re-check queries are emitted INSIDE the locked transaction.
  - When the re-check finds a conflict, no INSERT happens.
  - The lock key is stable for the same (tenant, slot) but differs across
    tenants and slots.
"""
from __future__ import annotations

import hashlib
import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.tenant import Booking, Reservation, Service


TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")


def _make_tenant(tenant_id=TENANT_A):
    svc = types.SimpleNamespace(
        id=uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        slug="visita",
        name="Visita",
        duration_min=30,
        is_active=True,
    )
    return types.SimpleNamespace(
        id=tenant_id,
        timezone="Europe/Rome",
        services=[svc],
    )


def _expected_lock_key(tenant_id: uuid.UUID, slot_iso: str) -> int:
    digest = hashlib.sha256(f"{tenant_id}:{slot_iso}".encode()).digest()[:8]
    return int.from_bytes(digest, "big", signed=True)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _patch_reserve_dependencies(
    monkeypatch,
    *,
    booking_conflict: bool = False,
    reservation_conflict: bool = False,
    in_schedule: bool = True,
    fast_path_free: bool = True,
):
    """Wire chat.py's _tool_reserve_slot dependencies for test isolation.

    Returns a dict with `executions` (list of (sql_or_stmt, params)) and
    `inserts` (list of objects added to the session).
    """
    import app.routers.chat as chat_module

    state = {"executions": [], "inserts": [], "lock_calls": 0}

    async def fake_check_in_schedule(**_kwargs):
        return in_schedule

    async def fake_check_available(**_kwargs):
        return fast_path_free

    monkeypatch.setattr(
        chat_module._scheduler, "check_slot_in_schedule", fake_check_in_schedule
    )
    monkeypatch.setattr(
        chat_module._scheduler, "check_slot_available", fake_check_available
    )

    # The re-check inside the lock issues SELECT statements; we model them by
    # tracking the order of queries and returning a conflict for the right
    # statement type when requested.
    @asynccontextmanager
    async def fake_session(*_args, **_kwargs):
        s = MagicMock()

        async def fake_execute(stmt, params=None):
            sql = str(stmt)
            state["executions"].append((sql, params))

            r = MagicMock()
            # pg_advisory_xact_lock returns void / no rows.
            if "pg_advisory_xact_lock" in sql:
                state["lock_calls"] += 1
                r.scalar_one_or_none = MagicMock(return_value=None)
                return r

            # The booking re-check is the first SELECT after the lock; the
            # reservation re-check is the second.
            select_count = sum(
                1 for sql_, _ in state["executions"]
                if sql_.lstrip().upper().startswith("SELECT")
                and "pg_advisory_xact_lock" not in sql_
            )
            if select_count == 1:
                r.scalar_one_or_none = MagicMock(
                    return_value=("conflict-id" if booking_conflict else None)
                )
                return r
            if select_count == 2:
                r.scalar_one_or_none = MagicMock(
                    return_value=("conflict-id" if reservation_conflict else None)
                )
                return r

            # UPDATE or any other statement.
            r.scalar_one_or_none = MagicMock(return_value=None)
            r.rowcount = 0
            return r

        s.execute = AsyncMock(side_effect=fake_execute)
        s.add = MagicMock(side_effect=lambda obj: state["inserts"].append(obj))
        yield s

    monkeypatch.setattr(chat_module, "get_session", fake_session)
    return state


# ── Tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reserve_slot_acquires_advisory_lock(monkeypatch):
    """Happy path: lock acquired, re-check passes, reservation inserted."""
    import app.routers.chat as chat_module

    state = _patch_reserve_dependencies(monkeypatch)

    result_text, ui = await chat_module._tool_reserve_slot(
        args={"slot_start": "2026-06-15T09:00:00+02:00", "service_slug": "visita"},
        tenant=_make_tenant(),
        session_id="sess-1",
    )

    assert state["lock_calls"] == 1, "advisory lock must be acquired exactly once"
    # Lock must be the first SQL emitted in the locked transaction.
    sqls = [s for s, _ in state["executions"]]
    first_lock_idx = next(i for i, s in enumerate(sqls) if "pg_advisory_xact_lock" in s)
    # All re-check SELECTs must come AFTER the lock.
    later_selects = [s for s in sqls[first_lock_idx + 1:] if s.lstrip().upper().startswith("SELECT")]
    assert len(later_selects) >= 2, "expected booking + reservation re-checks under lock"
    # Insert happened.
    assert any(isinstance(o, Reservation) for o in state["inserts"]), \
        "Reservation row must be inserted on success"


@pytest.mark.asyncio
async def test_reserve_slot_lock_key_is_stable_for_same_inputs(monkeypatch):
    state = _patch_reserve_dependencies(monkeypatch)
    import app.routers.chat as chat_module

    slot_iso = "2026-06-15T09:00:00+02:00"
    expected_key_utc = _expected_lock_key(
        TENANT_A,
        # The function converts slot_start to UTC before hashing.
        # 2026-06-15T09:00:00+02:00 → 2026-06-15T07:00:00+00:00
        "2026-06-15T07:00:00+00:00",
    )

    await chat_module._tool_reserve_slot(
        args={"slot_start": slot_iso, "service_slug": "visita"},
        tenant=_make_tenant(),
        session_id="sess-2",
    )

    lock_calls = [
        params for sql, params in state["executions"]
        if "pg_advisory_xact_lock" in sql
    ]
    assert len(lock_calls) == 1
    assert lock_calls[0]["k"] == expected_key_utc, (
        f"lock key must be deterministic from (tenant_id, slot_utc); "
        f"expected {expected_key_utc}, got {lock_calls[0]['k']}"
    )


@pytest.mark.asyncio
async def test_reserve_slot_lock_keys_differ_across_tenants(monkeypatch):
    """Two tenants reserving the same wall-clock slot must take DIFFERENT locks."""
    import app.routers.chat as chat_module

    state_a = _patch_reserve_dependencies(monkeypatch)
    await chat_module._tool_reserve_slot(
        args={"slot_start": "2026-06-15T09:00:00+02:00", "service_slug": "visita"},
        tenant=_make_tenant(uuid.UUID("11111111-1111-1111-1111-111111111111")),
        session_id="sess-a",
    )
    key_a = next(
        params["k"] for sql, params in state_a["executions"]
        if "pg_advisory_xact_lock" in sql
    )

    state_b = _patch_reserve_dependencies(monkeypatch)
    await chat_module._tool_reserve_slot(
        args={"slot_start": "2026-06-15T09:00:00+02:00", "service_slug": "visita"},
        tenant=_make_tenant(uuid.UUID("22222222-2222-2222-2222-222222222222")),
        session_id="sess-b",
    )
    key_b = next(
        params["k"] for sql, params in state_b["executions"]
        if "pg_advisory_xact_lock" in sql
    )

    assert key_a != key_b, "different tenants must use different lock keys"


@pytest.mark.asyncio
async def test_reserve_slot_recheck_blocks_when_booking_conflict(monkeypatch):
    """If the under-lock re-check finds a Booking conflict, no Reservation
    should be inserted (this is the second-arriver in a race)."""
    import app.routers.chat as chat_module

    state = _patch_reserve_dependencies(monkeypatch, booking_conflict=True)

    result_text, ui = await chat_module._tool_reserve_slot(
        args={"slot_start": "2026-06-15T09:00:00+02:00", "service_slug": "visita"},
        tenant=_make_tenant(),
        session_id="sess-late",
    )

    # User-facing message indicates the slot is taken.
    assert "appena stato prenotato" in result_text.lower() or \
           "altro orario" in result_text.lower()
    # No reservation must be inserted.
    assert not any(isinstance(o, Reservation) for o in state["inserts"]), \
        "second concurrent reserver must NOT insert when conflict found under lock"


@pytest.mark.asyncio
async def test_reserve_slot_recheck_blocks_when_reservation_conflict(monkeypatch):
    """If the under-lock re-check finds an active Reservation from another
    session, refuse to insert."""
    import app.routers.chat as chat_module

    state = _patch_reserve_dependencies(monkeypatch, reservation_conflict=True)

    result_text, ui = await chat_module._tool_reserve_slot(
        args={"slot_start": "2026-06-15T09:00:00+02:00", "service_slug": "visita"},
        tenant=_make_tenant(),
        session_id="sess-late-2",
    )

    assert "altro orario" in result_text.lower()
    assert not any(isinstance(o, Reservation) for o in state["inserts"])


@pytest.mark.asyncio
async def test_reserve_slot_fast_path_skips_when_not_in_schedule(monkeypatch):
    """If the slot is outside opening hours, no lock should be acquired —
    we never even reach the locked transaction."""
    import app.routers.chat as chat_module

    state = _patch_reserve_dependencies(monkeypatch, in_schedule=False)

    result_text, ui = await chat_module._tool_reserve_slot(
        args={"slot_start": "2026-06-15T09:00:00+02:00", "service_slug": "visita"},
        tenant=_make_tenant(),
        session_id="sess-x",
    )

    assert state["lock_calls"] == 0, \
        "out-of-schedule slot must short-circuit before opening a DB transaction"
    assert "orari di apertura" in result_text.lower()
