"""
Integration tests for admin_tasks endpoints + approve_intake channels handling.

Endpoints covered:
  GET  /v1/admin/tasks
  PATCH /v1/admin/tasks/{id}

Approve intake with channels:
  POST /v1/admin/intakes/{id}/approve → creates AdminTask when whatsapp selected
"""

from __future__ import annotations

import json
import types
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

_ADMIN_SECRET = "test-admin-secret-e2e"
_TENANT_ID = str(uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc"))
_TASK_ID = str(uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd"))


def _make_task(
    *,
    task_id: str = _TASK_ID,
    tenant_id: str = _TENANT_ID,
    task_type: str = "wa_send_signup",
    status: str = "pending",
    title: str = "Test task",
    description: str | None = "Descrizione",
    assigned_to: str | None = None,
    created_at: datetime | None = None,
    completed_at: datetime | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.UUID(task_id),
        tenant_id=uuid.UUID(tenant_id),
        task_type=task_type,
        status=status,
        title=title,
        description=description,
        assigned_to=assigned_to,
        created_at=created_at or datetime.now(UTC),
        completed_at=completed_at,
    )


async def _call(method: str, path: str, *, json_body=None, params=None) -> object:
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    headers = {"X-Voxora-Admin-Secret": _ADMIN_SECRET}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        fn = getattr(client, method)
        kwargs = {"headers": headers}
        if json_body is not None:
            kwargs["json"] = json_body
        if params is not None:
            kwargs["params"] = params
        return await fn(path, **kwargs)


# ── GET /tasks ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_tasks_empty(monkeypatch):
    """Empty task list returns ok=True with empty list."""
    from contextlib import asynccontextmanager

    import app.routers.admin as admin_module

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            r = MagicMock()
            r.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    monkeypatch.setattr(admin_module, "get_session", fake_session)

    r = await _call("get", "/v1/admin/tasks")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["tasks"] == []
    assert body["total"] == 0


@pytest.mark.asyncio
async def test_list_tasks_returns_items(monkeypatch):
    """Returns task list with all fields."""
    import app.routers.admin as admin_module

    task = _make_task()

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            r = MagicMock()
            r.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=[task])))
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    monkeypatch.setattr(admin_module, "get_session", fake_session)

    r = await _call("get", "/v1/admin/tasks")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    t = body["tasks"][0]
    assert t["id"] == _TASK_ID
    assert t["task_type"] == "wa_send_signup"
    assert t["status"] == "pending"
    assert t["title"] == "Test task"
    assert t["completed_at"] is None


@pytest.mark.asyncio
async def test_list_tasks_no_auth_returns_401():
    """Missing admin secret returns 401."""
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/v1/admin/tasks")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_list_tasks_invalid_tenant_id_422(monkeypatch):
    """Invalid tenant_id filter returns 422."""
    r = await _call("get", "/v1/admin/tasks", params={"tenant_id": "not-a-uuid"})
    assert r.status_code == 422


# ── PATCH /tasks/{id} ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_patch_task_status_done(monkeypatch):
    """PATCH status=done sets completed_at and returns ok."""
    import app.routers.admin as admin_module

    task = _make_task()

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            r = MagicMock()
            r.scalar_one_or_none = MagicMock(return_value=task)
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    monkeypatch.setattr(admin_module, "get_session", fake_session)

    r = await _call("patch", f"/v1/admin/tasks/{_TASK_ID}", json_body={"status": "done"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["status"] == "done"
    assert body["completed_at"] is not None


@pytest.mark.asyncio
async def test_patch_task_status_in_progress(monkeypatch):
    """PATCH status=in_progress clears completed_at."""
    import app.routers.admin as admin_module

    task = _make_task(status="done", completed_at=datetime.now(UTC))

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            r = MagicMock()
            r.scalar_one_or_none = MagicMock(return_value=task)
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    monkeypatch.setattr(admin_module, "get_session", fake_session)

    r = await _call("patch", f"/v1/admin/tasks/{_TASK_ID}", json_body={"status": "in_progress"})
    assert r.status_code == 200
    assert r.json()["status"] == "in_progress"
    # completed_at deve essere None perché la logica lo azzera
    assert r.json()["completed_at"] is None


@pytest.mark.asyncio
async def test_patch_task_assigns_to(monkeypatch):
    """PATCH with assigned_to sets the field."""
    import app.routers.admin as admin_module

    task = _make_task()

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            r = MagicMock()
            r.scalar_one_or_none = MagicMock(return_value=task)
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    monkeypatch.setattr(admin_module, "get_session", fake_session)

    r = await _call(
        "patch",
        f"/v1/admin/tasks/{_TASK_ID}",
        json_body={"status": "in_progress", "assigned_to": "fabrizio"},
    )
    assert r.status_code == 200
    assert task.assigned_to == "fabrizio"


@pytest.mark.asyncio
async def test_patch_task_invalid_status_422(monkeypatch):
    """Invalid status returns 422."""
    r = await _call(
        "patch",
        f"/v1/admin/tasks/{_TASK_ID}",
        json_body={"status": "invalid_status"},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_patch_task_invalid_uuid_422():
    """Malformed task_id returns 422."""
    r = await _call(
        "patch",
        "/v1/admin/tasks/not-a-uuid",
        json_body={"status": "done"},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_patch_task_not_found_404(monkeypatch):
    """Non-existent task_id returns 404."""
    import app.routers.admin as admin_module

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            r = MagicMock()
            r.scalar_one_or_none = MagicMock(return_value=None)
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    monkeypatch.setattr(admin_module, "get_session", fake_session)

    r = await _call(
        "patch",
        f"/v1/admin/tasks/{_TASK_ID}",
        json_body={"status": "done"},
    )
    assert r.status_code == 404


# ── Approve intake → channels → tasks ────────────────────────────────────────


def _make_intake_data(channels: dict | None = None) -> dict:
    return {
        "business_name": "Studio Test",
        "business_type": "medico",
        "contact_name": "Mario Rossi",
        "contact_phone": "+393331234567",
        "voxora_phone": "+390123456789",
        "opening_hours": "Lun-Ven 9-18",
        "agent_instructions": "",
        "notes": "",
        "feature_reminders": True,
        "feature_waitlist": False,
        "feature_patient_recognition": True,
        "feature_feedback": False,
        "google_review_url": "",
        "context_rules": None,
        "calendar_provider": "none",
        "channels": channels,
    }


def _make_approve_fake_session(intake_data: dict, *, with_client: bool = True):
    """
    Returns a fake app.db.get_session for approve_intake tests.
    approve_intake imports get_session locally as db_session, so we patch app.db.get_session.
    """
    from app.models.tenant import Client as TClient

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()
        s.commit = AsyncMock()

        async def fake_execute(stmt, *args, **kwargs):
            r = MagicMock()
            r.fetchone = MagicMock(return_value=(json.dumps(intake_data), "pending"))
            if with_client:
                mock_client = MagicMock(spec=TClient)
                mock_client.id = uuid.UUID(_TENANT_ID)
                mock_client.whatsapp_mode = None
                mock_client.whatsapp_owned_by = None
                r.scalar_one_or_none = MagicMock(return_value=mock_client)
            else:
                r.scalar_one_or_none = MagicMock(return_value=None)
            r.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
            return r

        s.execute = fake_execute
        yield s

    return fake_session


@pytest.mark.asyncio
async def test_approve_intake_byo_creates_signup_task(monkeypatch):
    """Approve intake with WhatsApp BYO creates wa_send_signup task."""
    import app.routers.admin as admin_module

    intake_data = _make_intake_data(
        channels={"voice": {"enabled": False}, "whatsapp": {"enabled": True, "mode": "byo"}}
    )

    monkeypatch.setattr("app.db.get_session", _make_approve_fake_session(intake_data))

    async def fake_onboard(*_a, **_k):
        return MagicMock(tenant_id=_TENANT_ID)

    monkeypatch.setattr(admin_module, "onboard_tenant", fake_onboard)
    monkeypatch.setattr("app.services.tenant.invalidate_tenant_cache", MagicMock())

    intake_id = str(uuid.uuid4())
    r = await _call("post", f"/v1/admin/intakes/{intake_id}/approve")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "wa_send_signup" in body.get("wa_tasks_created", [])


@pytest.mark.asyncio
async def test_approve_intake_owned_creates_acquire_task(monkeypatch):
    """Approve intake with WhatsApp owned creates wa_acquire_number task."""
    import app.routers.admin as admin_module

    intake_data = _make_intake_data(
        channels={"voice": {"enabled": True}, "whatsapp": {"enabled": True, "mode": "owned"}}
    )

    monkeypatch.setattr("app.db.get_session", _make_approve_fake_session(intake_data))

    async def fake_onboard(*_a, **_k):
        return MagicMock(tenant_id=_TENANT_ID)

    monkeypatch.setattr(admin_module, "onboard_tenant", fake_onboard)
    monkeypatch.setattr("app.services.tenant.invalidate_tenant_cache", MagicMock())

    intake_id = str(uuid.uuid4())
    r = await _call("post", f"/v1/admin/intakes/{intake_id}/approve")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "wa_acquire_number" in body.get("wa_tasks_created", [])


@pytest.mark.asyncio
async def test_approve_intake_no_whatsapp_no_task(monkeypatch):
    """Approve intake with only voice channel creates no WhatsApp task."""
    import app.routers.admin as admin_module

    intake_data = _make_intake_data(
        channels={"voice": {"enabled": True}, "whatsapp": {"enabled": False, "mode": None}}
    )

    monkeypatch.setattr(
        "app.db.get_session", _make_approve_fake_session(intake_data, with_client=False)
    )

    async def fake_onboard(*_a, **_k):
        return MagicMock(tenant_id=_TENANT_ID)

    monkeypatch.setattr(admin_module, "onboard_tenant", fake_onboard)
    monkeypatch.setattr("app.services.tenant.invalidate_tenant_cache", MagicMock())

    intake_id = str(uuid.uuid4())
    r = await _call("post", f"/v1/admin/intakes/{intake_id}/approve")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("wa_tasks_created", []) == []
