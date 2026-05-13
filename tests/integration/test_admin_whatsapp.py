"""
Integration tests for WhatsApp admin endpoints (FASE 3).

Endpoints covered:
  GET  /v1/admin/tenants/{id}/whatsapp/status
  PATCH /v1/admin/tenants/{id}/whatsapp/sofia
  POST  /v1/admin/tenants/{id}/whatsapp/snooze
  DELETE /v1/admin/tenants/{id}/whatsapp/snooze
  POST  /v1/admin/tenants/{id}/whatsapp/connect
  POST  /v1/admin/tenants/{id}/whatsapp/disconnect

Tests use DB-backed tenant created in a fixture (real SQLite-compatible flow
avoided — we monkeypatch _load_client_for_wa instead for speed and isolation).
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_ADMIN_SECRET = "test-admin-secret-e2e"
_TENANT_ID = str(uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"))
_PHONE_ID = "phone_id_test_001"


def _make_client(
    *,
    tenant_id: str = _TENANT_ID,
    whatsapp_enabled: bool = False,
    whatsapp_mode: str | None = None,
    whatsapp_owned_by: str | None = None,
    whatsapp_display_name: str | None = None,
    meta_phone_number_id: str | None = None,
    sofia_whatsapp_active: bool = True,
    sofia_whatsapp_active_hours: dict | None = None,
    sofia_whatsapp_off_message: str | None = None,
    sofia_whatsapp_snooze_until: datetime | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.UUID(tenant_id),
        slug="studio-wa-test",
        name="Studio WA Test",
        to_number="+390000000001",
        timezone="Europe/Rome",
        is_active=True,
        # WhatsApp fields
        whatsapp_enabled=whatsapp_enabled,
        whatsapp_mode=whatsapp_mode,
        whatsapp_owned_by=whatsapp_owned_by,
        whatsapp_display_name=whatsapp_display_name,
        meta_phone_number_id=meta_phone_number_id,
        sofia_whatsapp_active=sofia_whatsapp_active,
        sofia_whatsapp_active_hours=sofia_whatsapp_active_hours,
        sofia_whatsapp_off_message=sofia_whatsapp_off_message,
        sofia_whatsapp_snooze_until=sofia_whatsapp_snooze_until,
    )


@pytest.fixture
def admin_stubs(monkeypatch):
    """
    Patch _load_client_for_wa, get_session(for updates), invalidate helpers.
    Each test can override the 'client' in state to control the returned object.
    """
    import app.routers.admin as admin_module

    state = {
        "client": _make_client(),
        "updates": [],
        "cache_invalidations": [],
    }

    async def fake_load_client(tenant_id: str):
        if tenant_id != _TENANT_ID:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Tenant not found")
        return state["client"]

    monkeypatch.setattr(admin_module, "_load_client_for_wa", fake_load_client)

    # Stub get_session for UPDATE statements
    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            state["updates"].append(stmt)
            r = MagicMock()
            # For conflict check: return None (no conflict by default)
            r.scalar_one_or_none = MagicMock(return_value=None)
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    monkeypatch.setattr(admin_module, "get_session", fake_session)

    # Stub cache invalidations
    def fake_invalidate_tenant(to_number=None):
        state["cache_invalidations"].append(("tenant", to_number))

    def fake_invalidate_wa_phone(phone_id=None):
        state["cache_invalidations"].append(("wa_phone", phone_id))

    with (
        patch("app.services.tenant.invalidate_tenant_cache", fake_invalidate_tenant),
        patch("app.routers.whatsapp._invalidate_wa_phone_cache", fake_invalidate_wa_phone),
    ):
        yield state


async def _call(method: str, path: str, *, json_body=None) -> object:
    from httpx import ASGITransport, AsyncClient
    from app.main import create_app

    app = create_app()
    headers = {"X-Voxora-Admin-Secret": _ADMIN_SECRET}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        fn = getattr(client, method)
        kwargs = {"headers": headers}
        if json_body is not None:
            kwargs["json"] = json_body
        return await fn(path, **kwargs)


# ── GET status ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_status_unconfigured_tenant(admin_stubs):
    """Tenant with no WhatsApp configured returns enabled=False, mode=null."""
    r = await _call("get", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is False
    assert body["mode"] is None
    assert body["phone_number_id"] is None
    assert body["current_status"] == "active"  # sofia_whatsapp_active defaults True


@pytest.mark.asyncio
async def test_status_with_snooze(admin_stubs):
    """Status shows off_snooze when snooze_until is in the future."""
    snooze = datetime.now(timezone.utc) + timedelta(hours=2)
    admin_stubs["client"] = _make_client(
        sofia_whatsapp_snooze_until=snooze,
        whatsapp_enabled=True,
        whatsapp_mode="coexistence",
    )
    r = await _call("get", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/status")
    assert r.status_code == 200
    body = r.json()
    assert body["current_status"] == "off_snooze"
    assert body["sofia_snoozed_until"] is not None


@pytest.mark.asyncio
async def test_status_404_unknown_tenant(admin_stubs):
    """Unknown tenant_id returns 404."""
    bad_id = str(uuid.uuid4())
    r = await _call("get", f"/v1/admin/tenants/{bad_id}/whatsapp/status")
    assert r.status_code == 404


# ── PATCH sofia ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_patch_sofia_active_false(admin_stubs):
    """PATCH active=False sets sofia_whatsapp_active=False."""
    r = await _call(
        "patch",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/sofia",
        json_body={"active": False},
    )
    assert r.status_code == 200, r.text
    assert admin_stubs["updates"]  # at least one UPDATE executed


@pytest.mark.asyncio
async def test_patch_sofia_active_hours(admin_stubs):
    """PATCH with active_hours stores the schedule."""
    schedule = {"monday": [{"start": "09:00", "end": "17:00", "next_day": False}]}
    r = await _call(
        "patch",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/sofia",
        json_body={"active_hours": schedule},
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_patch_sofia_no_fields_422(admin_stubs):
    """PATCH with empty body returns 422."""
    r = await _call(
        "patch",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/sofia",
        json_body={},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_patch_sofia_invalid_active_hours_422(admin_stubs):
    """PATCH with invalid active_hours (end <= start, no next_day) returns 422."""
    bad_schedule = {"monday": [{"start": "17:00", "end": "09:00", "next_day": False}]}
    r = await _call(
        "patch",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/sofia",
        json_body={"active_hours": bad_schedule},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_patch_sofia_overlapping_hours_422(admin_stubs):
    """PATCH with overlapping windows in same day returns 422."""
    overlapping = {
        "monday": [
            {"start": "08:00", "end": "13:00", "next_day": False},
            {"start": "12:00", "end": "17:00", "next_day": False},
        ]
    }
    r = await _call(
        "patch",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/sofia",
        json_body={"active_hours": overlapping},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_patch_sofia_valid_crossnight_hours_200(admin_stubs):
    """PATCH with valid cross-midnight schedule returns 200."""
    crossnight = {
        "friday": [{"start": "18:00", "end": "10:00", "next_day": True}]
    }
    r = await _call(
        "patch",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/sofia",
        json_body={"active_hours": crossnight},
    )
    assert r.status_code == 200, r.text


# ── POST snooze ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_snooze_sets_until(admin_stubs):
    """POST snooze returns snoozed_until timestamp and off_snooze status."""
    r = await _call(
        "post",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/snooze",
        json_body={"duration_minutes": 120},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["current_status"] == "off_snooze"
    assert body["snoozed_until"]


@pytest.mark.asyncio
async def test_snooze_duration_over_limit_422(admin_stubs):
    """duration_minutes > 10080 returns 422."""
    r = await _call(
        "post",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/snooze",
        json_body={"duration_minutes": 99999},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_snooze_duration_zero_422(admin_stubs):
    """duration_minutes = 0 returns 422."""
    r = await _call(
        "post",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/snooze",
        json_body={"duration_minutes": 0},
    )
    assert r.status_code == 422


# ── DELETE snooze ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_snooze_clears_until(admin_stubs):
    """DELETE snooze executes UPDATE and returns current status."""
    snooze = datetime.now(timezone.utc) + timedelta(hours=1)
    admin_stubs["client"] = _make_client(sofia_whatsapp_snooze_until=snooze)
    r = await _call("delete", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/snooze")
    assert r.status_code == 200, r.text
    assert admin_stubs["updates"]


# ── POST connect ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_connect_coexistence(admin_stubs):
    """POST connect with mode=coexistence stores owned_by=client."""
    r = await _call(
        "post",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/connect",
        json_body={
            "mode": "coexistence",
            "phone_number_id": _PHONE_ID,
            "display_name": "Studio Test WA",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is True
    assert body["mode"] == "coexistence"
    assert body["owned_by"] == "client"
    assert body["phone_number_id"] == _PHONE_ID


@pytest.mark.asyncio
async def test_connect_owned_by_voxora(admin_stubs):
    """POST connect with mode=owned_by_voxora stores owned_by=voxora."""
    r = await _call(
        "post",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/connect",
        json_body={"mode": "owned_by_voxora", "phone_number_id": _PHONE_ID},
    )
    assert r.status_code == 200, r.text
    assert r.json()["owned_by"] == "voxora"


@pytest.mark.asyncio
async def test_connect_invalid_mode_422(admin_stubs):
    """Invalid mode returns 422."""
    r = await _call(
        "post",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/connect",
        json_body={"mode": "invalid_mode", "phone_number_id": _PHONE_ID},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_connect_duplicate_phone_id_409(admin_stubs, monkeypatch):
    """phone_number_id already registered to another tenant → 409."""
    import app.routers.admin as admin_module
    from contextlib import asynccontextmanager

    existing_client = _make_client(tenant_id=str(uuid.uuid4()))

    @asynccontextmanager
    async def fake_session_conflict(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            r = MagicMock()
            # Simulate conflict: return a different client
            r.scalar_one_or_none = MagicMock(return_value=existing_client)
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    monkeypatch.setattr(admin_module, "get_session", fake_session_conflict)

    r = await _call(
        "post",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/connect",
        json_body={"mode": "coexistence", "phone_number_id": _PHONE_ID},
    )
    assert r.status_code == 409


# ── POST disconnect ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_disconnect_sets_enabled_false(admin_stubs):
    """POST disconnect sets whatsapp_enabled=False, keeps phone_number_id."""
    admin_stubs["client"] = _make_client(
        whatsapp_enabled=True,
        meta_phone_number_id=_PHONE_ID,
        whatsapp_mode="coexistence",
    )
    r = await _call("post", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/disconnect")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is False
    assert body["phone_number_id"] == _PHONE_ID
    assert admin_stubs["updates"]


# ── Auth ──────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_status_no_auth_returns_401(admin_stubs):
    """Missing admin secret returns 401."""
    from httpx import ASGITransport, AsyncClient
    from app.main import create_app

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get(f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/status")
    assert r.status_code == 401
