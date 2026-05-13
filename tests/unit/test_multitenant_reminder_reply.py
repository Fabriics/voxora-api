"""
Tests for Fix C2 — multi-tenant filter on automated reminder replies.

Two regressions guarded:
  R1: _intercept_automated_reply must filter Booking by tenant_id, otherwise
      a "1" reply from a patient with bookings in tenants A and B can act on
      the wrong tenant.
  R2: _process_reply must refuse to run when tenant_id is missing — falling
      back to a global lookup (the pre-Fix-C2 behaviour) is unsafe.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


# ── Helpers ───────────────────────────────────────────────────────────────────


def _patch_get_session(monkeypatch, target_module, captured_queries: list):
    """Replace get_session with an async-context-manager that records every
    `execute(stmt)` call into `captured_queries` and yields a session whose
    .scalar_one_or_none() returns None (so the function exits without a hit)."""

    @asynccontextmanager
    async def fake_session(*args, **kwargs):
        captured_queries.append({"session_kwargs": dict(kwargs), "queries": []})
        cur = captured_queries[-1]

        async def fake_execute(stmt, *_a, **_k):
            cur["queries"].append(stmt)
            r = MagicMock()
            r.scalar_one_or_none = MagicMock(return_value=None)
            r.scalar = MagicMock(return_value=None)
            r.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
            r.first = MagicMock(return_value=None)
            return r

        s = AsyncMock()
        s.execute = fake_execute
        yield s

    monkeypatch.setattr(target_module, "get_session", fake_session)


def _stmt_contains_tenant_filter(stmt, tenant_id: uuid.UUID) -> bool:
    """Render the SQLAlchemy statement and check that the tenant_id appears
    bound to the bookings.tenant_id column.

    Note: SQLAlchemy serialises UUIDs as 32-char hex without dashes when
    `literal_binds=True`, so we check both forms.
    """
    compiled = stmt.compile(compile_kwargs={"literal_binds": True})
    sql = str(compiled).lower().replace("\n", " ")
    hex_form = tenant_id.hex
    dashed_form = str(tenant_id)
    return (
        f"bookings.tenant_id = '{hex_form}'" in sql
        or f"bookings.tenant_id = '{dashed_form}'" in sql
    )


# ── _intercept_automated_reply (whatsapp.py) ──────────────────────────────────


@pytest.mark.asyncio
async def test_intercept_filters_by_tenant_a(monkeypatch):
    captured: list = []
    import app.routers.whatsapp as wa_module

    _patch_get_session(monkeypatch, wa_module, captured)

    result = await wa_module._intercept_automated_reply(
        from_number="+393381234567",
        body="1",
        tenant_id=TENANT_A,
    )

    # Lookup ran but no booking matched → returns None.
    assert result is None
    assert len(captured) == 1, "expected one DB session opened"
    assert (
        captured[0]["session_kwargs"].get("tenant_id") == TENANT_A
    ), "get_session must be called with tenant_id for RLS"
    assert len(captured[0]["queries"]) == 1
    stmt = captured[0]["queries"][0]
    assert _stmt_contains_tenant_filter(
        stmt, TENANT_A
    ), f"statement must filter by tenant_id={TENANT_A}; got SQL: {stmt}"


@pytest.mark.asyncio
async def test_intercept_filters_by_tenant_b(monkeypatch):
    """Same patient phone, different tenant_id → query must scope to tenant_b."""
    captured: list = []
    import app.routers.whatsapp as wa_module

    _patch_get_session(monkeypatch, wa_module, captured)

    await wa_module._intercept_automated_reply(
        from_number="+393381234567",
        body="2",
        tenant_id=TENANT_B,
    )

    assert captured[0]["session_kwargs"].get("tenant_id") == TENANT_B
    stmt = captured[0]["queries"][0]
    assert _stmt_contains_tenant_filter(stmt, TENANT_B)
    # And does NOT contain the OTHER tenant id.
    assert not _stmt_contains_tenant_filter(stmt, TENANT_A)


@pytest.mark.asyncio
async def test_intercept_ignores_non_digit_replies(monkeypatch):
    """Reply not in {1,2,…} short-circuits before any DB call."""
    captured: list = []
    import app.routers.whatsapp as wa_module

    _patch_get_session(monkeypatch, wa_module, captured)

    result = await wa_module._intercept_automated_reply(
        from_number="+393381234567",
        body="ciao come va",
        tenant_id=TENANT_A,
    )

    assert result is None
    assert len(captured) == 0, "no DB query should run for non-numeric replies"


# ── _process_reply (workers/reminder.py) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_process_reply_without_tenant_id_refuses(monkeypatch):
    """Pre-Fix-C2 path: tenant_id missing must NOT fall back to a global
    Booking lookup. The function should bail out early."""
    captured: list = []
    import app.workers.reminder as reminder_module

    _patch_get_session(monkeypatch, reminder_module, captured)

    await reminder_module._process_reply(
        from_number="+393381234567",
        action="confirm",
        tenant_id=None,
    )

    assert captured == [], "no DB session must be opened when tenant_id is None"


@pytest.mark.asyncio
async def test_process_reply_filters_by_tenant_id(monkeypatch):
    captured: list = []
    import app.workers.reminder as reminder_module

    _patch_get_session(monkeypatch, reminder_module, captured)

    await reminder_module._process_reply(
        from_number="+393381234567",
        action="confirm",
        tenant_id=TENANT_A,
    )

    # First query is the booking lookup. Subsequent ones (if booking found)
    # would be tenant load — but our mock returns None, so only one runs.
    assert len(captured) >= 1
    first_session = captured[0]
    assert first_session["session_kwargs"].get("tenant_id") == TENANT_A
    stmt = first_session["queries"][0]
    assert _stmt_contains_tenant_filter(stmt, TENANT_A)


@pytest.mark.asyncio
async def test_process_reply_accepts_str_uuid(monkeypatch):
    """Job queues serialise UUID as string; _process_reply must accept that."""
    captured: list = []
    import app.workers.reminder as reminder_module

    _patch_get_session(monkeypatch, reminder_module, captured)

    await reminder_module._process_reply(
        from_number="+393381234567",
        action="confirm",
        tenant_id=str(TENANT_A),
    )

    assert captured[0]["session_kwargs"].get("tenant_id") == TENANT_A
