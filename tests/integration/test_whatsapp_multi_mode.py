"""
Integration tests for WhatsApp multi-mode webhook logic.

Tests the branching added in FASE 2:
  - Tenant lookup by phone_number_id (new _lookup_tenant_by_wa_phone_id)
  - Sofia active check (is_sofia_active_now)
  - Coexistence: Sofia OFF → no reply, no enqueue
  - Owned: Sofia OFF → auto-reply sent, no enqueue
  - Sofia ON → normal enqueue
  - Unknown phone_number_id → 200 ignored
  - whatsapp_enabled=False → 200 ignored (lookup returns None)
  - Snooze still active → OFF behaviour
  - Snooze expired → ON behaviour
  - Status update payload (no messages key) → 200 ok
"""

from __future__ import annotations

import hashlib
import hmac
import json
import types
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

_TEST_WA_SECRET = "test-wa-app-secret-e2e"


def _wa_signature(body: bytes) -> str:
    digest = hmac.new(_TEST_WA_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _meta_payload(
    phone_number_id: str = "phone_id_001",
    from_number: str = "393381234567",
    body: str = "ciao",
    message_id: str = "wamid_001",
) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba_id",
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "+390000000000",
                                "phone_number_id": phone_number_id,
                            },
                            "messages": [
                                {
                                    "from": from_number,
                                    "id": message_id,
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                        "field": "messages",
                    }
                ],
            }
        ],
    }


def _status_payload(phone_number_id: str = "phone_id_001") -> dict:
    """Payload with statuses but no messages — e.g. delivery receipt."""
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba_id",
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "+390000000000",
                                "phone_number_id": phone_number_id,
                            },
                            "statuses": [{"id": "wamid_status", "status": "delivered"}],
                        },
                        "field": "messages",
                    }
                ],
            }
        ],
    }


def _make_tenant(
    *,
    phone_number_id: str = "phone_id_001",
    whatsapp_enabled: bool = True,
    whatsapp_mode: str = "coexistence",
    whatsapp_owned_by: str = "client",
    sofia_whatsapp_active: bool = True,
    sofia_whatsapp_active_hours: dict | None = None,
    sofia_whatsapp_off_message: str | None = None,
    sofia_whatsapp_snooze_until: datetime | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        slug="studio-test",
        to_number="+390000000000",
        timezone="Europe/Rome",
        meta_phone_number_id=phone_number_id,
        whatsapp_enabled=whatsapp_enabled,
        whatsapp_mode=whatsapp_mode,
        whatsapp_owned_by=whatsapp_owned_by,
        whatsapp_display_name="Studio Test",
        sofia_whatsapp_active=sofia_whatsapp_active,
        sofia_whatsapp_active_hours=sofia_whatsapp_active_hours,
        sofia_whatsapp_off_message=sofia_whatsapp_off_message,
        sofia_whatsapp_snooze_until=sofia_whatsapp_snooze_until,
        # Legacy fields
        sofia_whatsapp_enabled=True,
        feature_patient_recognition=False,
    )


@pytest.fixture
def base_stubs(monkeypatch):
    """Stub common dependencies: arq pool, rate limit, intercept, send."""
    import app.routers.whatsapp as wa_module

    state = {"enqueue_calls": [], "send_calls": []}

    fake_pool = MagicMock()

    async def fake_enqueue(name, **kwargs):
        state["enqueue_calls"].append({"name": name, "kwargs": kwargs})

    fake_pool.enqueue_job = fake_enqueue
    fake_pool.aclose = AsyncMock()

    async def fake_create_pool(*_a, **_k):
        return fake_pool

    import arq as arq_mod

    monkeypatch.setattr(arq_mod, "create_pool", fake_create_pool)

    import arq.connections as arq_conn

    monkeypatch.setattr(arq_conn.RedisSettings, "from_dsn", classmethod(lambda cls, _dsn: object()))

    monkeypatch.setattr(wa_module, "_check_rate_limit", AsyncMock(return_value=True))
    monkeypatch.setattr(wa_module, "_intercept_automated_reply", AsyncMock(return_value=None))

    async def fake_send(
        to, from_number, text, wa_creds=None, tenant_slug="", tenant_id=None, sent_by="sofia"
    ):
        state["send_calls"].append({"to": to, "text": text})

    monkeypatch.setattr(wa_module, "_send_whatsapp", fake_send)

    return state


def _set_tenant_lookup(monkeypatch, tenant_or_none):
    """Patch _lookup_tenant_by_wa_phone_id to return a fixed value."""
    import app.routers.whatsapp as wa_module

    monkeypatch.setattr(
        wa_module, "_lookup_tenant_by_wa_phone_id", AsyncMock(return_value=tenant_or_none)
    )


async def _post(payload: dict) -> object:
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    body = json.dumps(payload).encode()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            "/v1/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _wa_signature(body),
            },
        )


# ── Tests ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sofia_on_coexistence_enqueues(monkeypatch, base_stubs):
    """Sofia ON + coexistence → message enqueued normally."""
    tenant = _make_tenant(whatsapp_mode="coexistence", whatsapp_owned_by="client")
    _set_tenant_lookup(monkeypatch, tenant)

    r = await _post(_meta_payload())

    assert r.status_code == 200, r.text
    assert len(base_stubs["enqueue_calls"]) == 1
    assert base_stubs["enqueue_calls"][0]["name"] == "process_whatsapp_message"
    assert base_stubs["send_calls"] == []


@pytest.mark.asyncio
async def test_sofia_off_manual_coexistence_no_reply(monkeypatch, base_stubs):
    """Sofia OFF (manual) + coexistence → no reply, no enqueue."""
    tenant = _make_tenant(
        whatsapp_mode="coexistence",
        whatsapp_owned_by="client",
        sofia_whatsapp_active=False,
    )
    _set_tenant_lookup(monkeypatch, tenant)

    r = await _post(_meta_payload())

    assert r.status_code == 200
    assert base_stubs["enqueue_calls"] == []
    assert base_stubs["send_calls"] == []


@pytest.mark.asyncio
async def test_sofia_off_manual_owned_sends_auto_reply(monkeypatch, base_stubs):
    """Sofia OFF (manual) + owned_by_voxora → auto-reply sent."""
    off_msg = "Siamo chiusi, richiama domani."
    tenant = _make_tenant(
        whatsapp_mode="owned_by_voxora",
        whatsapp_owned_by="voxora",
        sofia_whatsapp_active=False,
        sofia_whatsapp_off_message=off_msg,
    )
    _set_tenant_lookup(monkeypatch, tenant)

    r = await _post(_meta_payload())

    assert r.status_code == 200
    assert base_stubs["enqueue_calls"] == []
    assert len(base_stubs["send_calls"]) == 1
    assert base_stubs["send_calls"][0]["text"] == off_msg


@pytest.mark.asyncio
async def test_sofia_off_owned_uses_default_message_when_none(monkeypatch, base_stubs):
    """Owned tenant with no off_message falls back to DEFAULT_OFF_MESSAGE."""
    import app.routers.whatsapp as wa_module

    tenant = _make_tenant(
        whatsapp_mode="owned_by_voxora",
        whatsapp_owned_by="voxora",
        sofia_whatsapp_active=False,
        sofia_whatsapp_off_message=None,
    )
    _set_tenant_lookup(monkeypatch, tenant)

    r = await _post(_meta_payload())

    assert r.status_code == 200
    assert len(base_stubs["send_calls"]) == 1
    assert base_stubs["send_calls"][0]["text"] == wa_module.DEFAULT_OFF_MESSAGE


@pytest.mark.asyncio
async def test_unknown_phone_number_id_ignored(monkeypatch, base_stubs):
    """Unknown phone_number_id → 200, no processing."""
    _set_tenant_lookup(monkeypatch, None)

    r = await _post(_meta_payload(phone_number_id="unknown_999"))

    assert r.status_code == 200
    assert base_stubs["enqueue_calls"] == []
    assert base_stubs["send_calls"] == []


@pytest.mark.asyncio
async def test_snooze_active_coexistence_no_reply(monkeypatch, base_stubs):
    """Active snooze + coexistence → Sofia considered OFF, no reply."""
    snooze_until = datetime.now(UTC) + timedelta(hours=2)
    tenant = _make_tenant(
        whatsapp_mode="coexistence",
        whatsapp_owned_by="client",
        sofia_whatsapp_snooze_until=snooze_until,
    )
    _set_tenant_lookup(monkeypatch, tenant)

    r = await _post(_meta_payload())

    assert r.status_code == 200
    assert base_stubs["enqueue_calls"] == []
    assert base_stubs["send_calls"] == []


@pytest.mark.asyncio
async def test_snooze_active_owned_sends_reply(monkeypatch, base_stubs):
    """Active snooze + owned_by_voxora → auto-reply sent."""
    snooze_until = datetime.now(UTC) + timedelta(hours=2)
    tenant = _make_tenant(
        whatsapp_mode="owned_by_voxora",
        whatsapp_owned_by="voxora",
        sofia_whatsapp_snooze_until=snooze_until,
        sofia_whatsapp_off_message="Snooze attivo.",
    )
    _set_tenant_lookup(monkeypatch, tenant)

    r = await _post(_meta_payload())

    assert r.status_code == 200
    assert len(base_stubs["send_calls"]) == 1


@pytest.mark.asyncio
async def test_snooze_expired_enqueues(monkeypatch, base_stubs):
    """Expired snooze → Sofia considered ON, message enqueued."""
    snooze_until = datetime.now(UTC) - timedelta(hours=1)
    tenant = _make_tenant(
        whatsapp_mode="coexistence",
        whatsapp_owned_by="client",
        sofia_whatsapp_snooze_until=snooze_until,
    )
    _set_tenant_lookup(monkeypatch, tenant)

    r = await _post(_meta_payload())

    assert r.status_code == 200
    assert len(base_stubs["enqueue_calls"]) == 1


@pytest.mark.asyncio
async def test_status_update_no_messages_returns_ok(monkeypatch, base_stubs):
    """Delivery receipt / status update (no messages array) → 200 ok."""
    _set_tenant_lookup(monkeypatch, None)  # lookup not even called for status updates

    r = await _post(_status_payload())

    assert r.status_code == 200
    assert base_stubs["enqueue_calls"] == []
