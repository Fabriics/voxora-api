"""
Integration tests for WhatsApp conversation history endpoints (FASE 5).

Endpoints covered:
  GET /v1/admin/tenants/{id}/whatsapp/conversations
  GET /v1/admin/tenants/{id}/whatsapp/conversations/{patient_phone}

Tests stub get_session and _load_client_for_wa to avoid DB; inject
WhatsAppMessage-like rows directly through the fake session.
"""

from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

_ADMIN_SECRET = "test-admin-secret-e2e"
_TENANT_ID = str(uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"))
_PATIENT_A = "+39333000001"
_PATIENT_B = "+39333000002"


def _make_msg(
    *,
    direction: str = "inbound",
    from_number: str = _PATIENT_A,
    to_number: str = "+390000000001",
    body: str = "Ciao",
    sent_by: str = "patient",
    meta_message_id: str | None = None,
    minutes_ago: int = 0,
) -> types.SimpleNamespace:
    ts = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.UUID(_TENANT_ID),
        direction=direction,
        from_number=from_number,
        to_number=to_number,
        body=body,
        sent_by=sent_by,
        meta_message_id=meta_message_id,
        created_at=ts,
    )


async def _call(method: str, path: str, *, params: dict | None = None) -> object:
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    headers = {"X-Voxora-Admin-Secret": _ADMIN_SECRET}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        fn = getattr(client, method)
        kwargs = {"headers": headers}
        if params:
            kwargs["params"] = params
        return await fn(path, **kwargs)


def _make_fake_session(rows_by_call: list):
    """
    Returns a fake get_session context manager.
    `rows_by_call` is a list of return values, one per execute() call in order.
    Each item can be a list of row-like objects or a single scalar.
    """
    call_index = {"i": 0}

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()

        async def fake_execute(stmt):
            idx = call_index["i"]
            call_index["i"] += 1
            r = MagicMock()

            data = rows_by_call[idx] if idx < len(rows_by_call) else []

            # Support .all(), .first(), .scalars().all()
            r.all = MagicMock(return_value=data if isinstance(data, list) else [data])
            r.first = MagicMock(
                return_value=data[0]
                if isinstance(data, list) and data
                else data
                if not isinstance(data, list)
                else None
            )
            scalars_mock = MagicMock()
            scalars_mock.all = MagicMock(return_value=data if isinstance(data, list) else [data])
            r.scalars = MagicMock(return_value=scalars_mock)
            return r

        s.execute = fake_execute
        s.commit = AsyncMock()
        yield s

    return fake_session


# ── GET /conversations ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_conversations_empty_returns_ok(monkeypatch):
    """Empty tenant returns ok=True with empty list."""
    import app.routers.admin as admin_module

    monkeypatch.setattr(admin_module, "get_session", _make_fake_session([[]]))

    r = await _call("get", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["conversations"] == []
    assert body["next_cursor"] is None


@pytest.mark.asyncio
async def test_conversations_single_patient(monkeypatch):
    """One grouped row returns one conversation entry."""
    import app.routers.admin as admin_module

    msg = _make_msg(minutes_ago=5)
    grouped_row = types.SimpleNamespace(
        patient_phone=_PATIENT_A,
        message_count=3,
        last_updated=msg.created_at,
    )
    last_msg_row = types.SimpleNamespace(
        body="Arrivederci",
        direction="inbound",
        sent_by="patient",
    )

    monkeypatch.setattr(
        admin_module, "get_session", _make_fake_session([[grouped_row], [last_msg_row]])
    )

    r = await _call("get", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations")
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["conversations"]) == 1
    conv = body["conversations"][0]
    assert conv["patient_phone"] == _PATIENT_A
    assert conv["message_count"] == 3
    assert conv["last_message"] == "Arrivederci"
    assert conv["last_message_direction"] == "inbound"
    assert conv["last_message_sent_by"] == "patient"


@pytest.mark.asyncio
async def test_conversations_long_body_truncated(monkeypatch):
    """last_message is truncated to 120 chars."""
    import app.routers.admin as admin_module

    long_body = "x" * 200
    grouped_row = types.SimpleNamespace(
        patient_phone=_PATIENT_A,
        message_count=1,
        last_updated=datetime.now(UTC),
    )
    last_msg_row = types.SimpleNamespace(
        body=long_body,
        direction="outbound",
        sent_by="sofia",
    )

    monkeypatch.setattr(
        admin_module, "get_session", _make_fake_session([[grouped_row], [last_msg_row]])
    )

    r = await _call("get", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations")
    assert r.status_code == 200
    conv = r.json()["conversations"][0]
    assert len(conv["last_message"]) == 120


@pytest.mark.asyncio
async def test_conversations_invalid_tenant_id_422(monkeypatch):
    """Malformed UUID returns 422."""
    r = await _call("get", "/v1/admin/tenants/not-a-uuid/whatsapp/conversations")
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_conversations_cursor_pagination(monkeypatch):
    """next_cursor is set when rows == limit."""
    import app.routers.admin as admin_module

    ts = datetime.now(UTC)
    grouped_rows = [
        types.SimpleNamespace(patient_phone=f"+3933300000{i}", message_count=1, last_updated=ts)
        for i in range(50)
    ]
    last_msg_rows = [
        types.SimpleNamespace(body="ok", direction="inbound", sent_by="patient") for _ in range(50)
    ]

    call_queue = [grouped_rows] + [[row] for row in last_msg_rows]
    monkeypatch.setattr(admin_module, "get_session", _make_fake_session(call_queue))

    r = await _call(
        "get", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations", params={"limit": 50}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["next_cursor"] is not None


@pytest.mark.asyncio
async def test_conversations_no_cursor_when_less_than_limit(monkeypatch):
    """next_cursor is None when rows < limit."""
    import app.routers.admin as admin_module

    ts = datetime.now(UTC)
    grouped_rows = [
        types.SimpleNamespace(patient_phone=_PATIENT_A, message_count=1, last_updated=ts)
    ]
    last_msg_row = types.SimpleNamespace(body="hi", direction="inbound", sent_by="patient")

    monkeypatch.setattr(
        admin_module, "get_session", _make_fake_session([grouped_rows, [last_msg_row]])
    )

    r = await _call(
        "get", f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations", params={"limit": 50}
    )
    assert r.status_code == 200
    assert r.json()["next_cursor"] is None


@pytest.mark.asyncio
async def test_conversations_invalid_cursor_422(monkeypatch):
    """Invalid cursor string returns 422."""
    import app.routers.admin as admin_module

    monkeypatch.setattr(admin_module, "get_session", _make_fake_session([[]]))

    r = await _call(
        "get",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations",
        params={"cursor": "not-a-timestamp"},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_conversations_no_auth_401():
    """Missing admin secret returns 401."""
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get(f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations")
    assert r.status_code == 401


# ── GET /conversations/{patient_phone} ────────────────────────────────────────


@pytest.mark.asyncio
async def test_conversation_detail_empty(monkeypatch):
    """No messages for patient returns empty list."""
    import app.routers.admin as admin_module

    monkeypatch.setattr(admin_module, "get_session", _make_fake_session([[]]))

    r = await _call(
        "get",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations/{_PATIENT_A}",
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["messages"] == []
    assert body["total"] == 0
    assert body["patient_phone"] == _PATIENT_A


@pytest.mark.asyncio
async def test_conversation_detail_returns_messages(monkeypatch):
    """Returns message list in chronological order."""
    import app.routers.admin as admin_module

    msgs = [
        _make_msg(body="Ciao", direction="inbound", sent_by="patient", minutes_ago=10),
        _make_msg(
            body="Buongiorno!",
            direction="outbound",
            from_number="+390000000001",
            to_number=_PATIENT_A,
            sent_by="sofia",
            minutes_ago=9,
        ),
        _make_msg(body="Grazie", direction="inbound", sent_by="patient", minutes_ago=8),
    ]

    monkeypatch.setattr(admin_module, "get_session", _make_fake_session([msgs]))

    r = await _call(
        "get",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations/{_PATIENT_A}",
    )
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 3
    assert body["messages"][0]["body"] == "Ciao"
    assert body["messages"][1]["sent_by"] == "sofia"
    assert body["messages"][2]["direction"] == "inbound"


@pytest.mark.asyncio
async def test_conversation_detail_message_fields(monkeypatch):
    """Each message includes all required fields."""
    import app.routers.admin as admin_module

    wamid = "wamid.test001"
    msg = _make_msg(body="Test", meta_message_id=wamid)

    monkeypatch.setattr(admin_module, "get_session", _make_fake_session([[msg]]))

    r = await _call(
        "get",
        f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations/{_PATIENT_A}",
    )
    assert r.status_code == 200
    m = r.json()["messages"][0]
    assert "id" in m
    assert "direction" in m
    assert "from_number" in m
    assert "to_number" in m
    assert "body" in m
    assert "sent_by" in m
    assert "meta_message_id" in m
    assert m["meta_message_id"] == wamid
    assert "created_at" in m


@pytest.mark.asyncio
async def test_conversation_detail_invalid_tenant_422(monkeypatch):
    """Malformed UUID in tenant_id returns 422."""
    r = await _call(
        "get",
        f"/v1/admin/tenants/bad-uuid/whatsapp/conversations/{_PATIENT_A}",
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_conversation_detail_no_auth_401():
    """Missing admin secret returns 401."""
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get(f"/v1/admin/tenants/{_TENANT_ID}/whatsapp/conversations/{_PATIENT_A}")
    assert r.status_code == 401
