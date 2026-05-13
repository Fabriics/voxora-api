"""
Tests for Fix C9 — WhatsApp webhook enqueues to arq instead of asyncio.create_task.

Regression guarded:
  Pre-fix: webhook called asyncio.create_task(_process_and_reply(...)) —
  fire-and-forget. Tasks were lost on container restart and had no
  concurrency cap.

Tests verify:
  - Webhook responds 200 quickly.
  - The arq pool is opened, enqueue_job is called with the right primitives.
  - Meta credentials are NOT in the queue payload.
  - When the queue is unavailable, the webhook returns 503 so Meta retries.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

_TEST_WA_SECRET = "test-wa-app-secret-e2e"


def _wa_signature(body: bytes) -> str:
    """Compute X-Hub-Signature-256 for a given body using the test secret."""
    digest = hmac.new(_TEST_WA_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.fixture
def webhook_stubs(monkeypatch):
    """Wire whatsapp router so the inbound message reaches the enqueue path."""
    import app.routers.whatsapp as wa_module

    state = {
        "enqueue_calls": [],
        "pool_closed": False,
    }

    # Tenant lookup
    fake_client = types.SimpleNamespace(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        slug="studio-test",
        to_number="+390000000000",
        is_active=True,
    )
    fake_tenant = types.SimpleNamespace(
        id=fake_client.id,
        slug=fake_client.slug,
        to_number=fake_client.to_number,
        timezone="Europe/Rome",
        sofia_whatsapp_enabled=True,
        feature_patient_recognition=False,
    )

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()
        r = MagicMock()
        r.scalar_one_or_none = MagicMock(return_value=fake_client)
        s.execute = AsyncMock(return_value=r)
        yield s

    monkeypatch.setattr(wa_module, "get_session", fake_session)
    monkeypatch.setattr(wa_module, "get_tenant", AsyncMock(return_value=fake_tenant))
    monkeypatch.setattr(
        wa_module.wa_service,
        "get_tenant_wa_by_phone_number_id",
        AsyncMock(return_value="studio-test"),
    )
    # Rate limiter green-light by default.
    monkeypatch.setattr(wa_module, "_check_rate_limit", AsyncMock(return_value=True))
    # No automated reply intercept.
    monkeypatch.setattr(
        wa_module,
        "_intercept_automated_reply",
        AsyncMock(return_value=None),
    )

    # Mock arq pool
    fake_pool = MagicMock()

    async def fake_enqueue_job(name, **kwargs):
        state["enqueue_calls"].append({"name": name, "kwargs": kwargs})

    async def fake_aclose():
        state["pool_closed"] = True

    fake_pool.enqueue_job = fake_enqueue_job
    fake_pool.aclose = fake_aclose

    async def fake_create_pool(*_a, **_k):
        return fake_pool

    # Import arq inside the function-under-test, so monkeypatch the module.
    import arq as arq_mod
    import arq.connections as arq_conn

    monkeypatch.setattr(arq_mod, "create_pool", fake_create_pool)
    monkeypatch.setattr(
        arq_conn.RedisSettings,
        "from_dsn",
        classmethod(lambda cls, _dsn: object()),
    )

    return state


def _meta_payload(message_id="wamid_test_1", body="ciao"):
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
                                "phone_number_id": "111111111",
                            },
                            "messages": [
                                {
                                    "from": "393381234567",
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


@pytest.mark.asyncio
async def test_webhook_enqueues_inbound_message(webhook_stubs):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = json.dumps(_meta_payload(body="prenotare visita")).encode()
        r = await client.post(
            "/v1/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _wa_signature(body),
            },
        )

    assert r.status_code == 200, r.text
    assert r.json() == {"status": "ok"}

    calls = webhook_stubs["enqueue_calls"]
    assert len(calls) == 1, f"expected one enqueue, got {len(calls)}"
    assert calls[0]["name"] == "process_whatsapp_message"
    kwargs = calls[0]["kwargs"]

    # The payload must be all primitives (Meta creds NOT in the queue).
    assert kwargs == {
        "from_number": "+393381234567",
        "to_number": "+390000000000",
        "body": "prenotare visita",
        "message_sid": "wamid_test_1",
        "tenant_slug": "studio-test",
    }
    # Sanity: no obvious credential keys leaked.
    assert "access_token" not in kwargs
    assert "phone_number_id" not in kwargs

    # Pool was closed.
    assert webhook_stubs["pool_closed"] is True


@pytest.mark.asyncio
async def test_webhook_returns_503_when_queue_unavailable(monkeypatch, webhook_stubs):
    """If Redis/arq enqueue fails, return 503 so Meta retries."""
    import arq as arq_mod
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    async def broken_create_pool(*_a, **_k):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(arq_mod, "create_pool", broken_create_pool)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = json.dumps(_meta_payload(message_id="wamid_test_2")).encode()
        r = await client.post(
            "/v1/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _wa_signature(body),
            },
        )

    assert r.status_code == 503
    # Nothing got enqueued.
    assert webhook_stubs["enqueue_calls"] == []
