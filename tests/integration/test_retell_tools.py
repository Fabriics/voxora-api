"""
Integration tests for the Retell tool endpoint /v1/retell/tool.

Covers the critical paths flagged in the pre-launch audit:
  T1: Production guard — TEST_TO_NUMBER fallback rejected with 503 in production.
  T2: cancel_booking returns a friendly message when no booking is found.
  T3: cancel_booking happy path — updates DB, deletes from calendars, enqueues
      the waitlist worker for the freed slot.
  T4: WhatsApp inbound — malformed phone numbers (non-E.164) are rejected
      silently without invoking the tenant lookup or queue.

These tests mock external boundaries (DB, scheduler, tenant resolver, worker
queue) and exercise the FastAPI app via the ASGI client, so they validate
both routing and handler logic without hitting Postgres/Redis.
"""

from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
SERVICE_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
BOOKING_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")


def _payload(name: str, args: dict, to_number: str | None = "+393383085837") -> dict:
    """Build a minimal Retell tool-call payload."""
    return {
        "name": name,
        "args": args,
        "call": {
            "call_id": "test-call-" + uuid.uuid4().hex[:8],
            "to_number": to_number,
            "from_number": "+393334445566",
        },
    }


# ── T1: production guard ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_production_blocks_test_to_number_fallback(
    async_client, bypass_retell_auth, monkeypatch
):
    """In production, a tool call without to_number must 503 instead of
    silently falling back to TEST_TO_NUMBER (which could route web-test
    traffic to a real tenant)."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "test_to_number", "+393383085837")

    body = _payload("get_client_config", {}, to_number=None)
    resp = await async_client.post("/v1/retell/tool", json=body)

    assert resp.status_code == 503
    assert "TEST_TO_NUMBER" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_dev_allows_test_to_number_fallback(
    async_client,
    bypass_retell_auth,
    mock_tenant_resolver,
    mock_db_session,
    monkeypatch,
):
    """In development, the TEST_TO_NUMBER fallback is allowed so the Retell
    web tester works without a real phone number assigned."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "test_to_number", "+393383085837")

    body = _payload("get_client_config", {}, to_number=None)
    resp = await async_client.post("/v1/retell/tool", json=body)

    assert resp.status_code == 200


# ── T2 & T3: cancel_booking ───────────────────────────────────────────────────


def _patch_cancel_dependencies(monkeypatch, *, booking=None, scheduler_calls=None):
    """Wire fake DB + scheduler for _handle_cancel_booking. Returns state dict
    capturing add/execute calls for assertions."""
    import app.routers.retell as retell_module

    state = {
        "selected_booking": booking,
        "update_calls": [],
        "google_delete_calls": [],
        "microsoft_delete_calls": [],
    }

    @asynccontextmanager
    async def fake_session(*_args, **_kwargs):
        s = MagicMock()
        select_count = {"n": 0}

        async def fake_execute(stmt, *_a, **_k):
            r = MagicMock()
            sql = str(stmt).lower()
            # First call is a SELECT to look up the booking.
            if "select" in sql and select_count["n"] == 0:
                select_count["n"] += 1
                r.scalar_one_or_none = MagicMock(return_value=state["selected_booking"])
                return r
            # Subsequent calls are UPDATE Booking SET status='cancelled'.
            state["update_calls"].append(stmt)
            r.rowcount = 1
            r.scalar_one_or_none = MagicMock(return_value=None)
            return r

        s.execute = AsyncMock(side_effect=fake_execute)
        s.add = MagicMock()
        yield s

    monkeypatch.setattr(retell_module, "get_session", fake_session)

    async def fake_delete_google(tenant_id, uid):
        state["google_delete_calls"].append((tenant_id, uid))

    async def fake_delete_ms(tenant_id, uid):
        state["microsoft_delete_calls"].append((tenant_id, uid))

    monkeypatch.setattr(
        retell_module._scheduler, "delete_booking_from_google_calendar", fake_delete_google
    )
    monkeypatch.setattr(
        retell_module._scheduler, "delete_booking_from_microsoft_calendar", fake_delete_ms
    )
    return state


@pytest.mark.asyncio
async def test_cancel_booking_not_found_returns_friendly_message(
    async_client,
    bypass_retell_auth,
    mock_tenant_resolver,
    monkeypatch,
):
    """When the DB lookup returns no matching booking, the tool must respond
    with a clear Italian message rather than an error."""
    _patch_cancel_dependencies(monkeypatch, booking=None)

    body = _payload(
        "cancel_booking",
        {"patient_name": "Mario Rossi", "appointment_date": "2026-06-15"},
    )
    resp = await async_client.post("/v1/retell/tool", json=body)

    assert resp.status_code == 200
    msg = resp.json()["result"].lower()
    assert "non ho trovato" in msg
    assert "mario rossi" in msg


@pytest.mark.asyncio
async def test_cancel_booking_requires_patient_name(
    async_client,
    bypass_retell_auth,
    mock_tenant_resolver,
    monkeypatch,
):
    """Missing patient_name must short-circuit before any DB access."""
    _patch_cancel_dependencies(monkeypatch, booking=None)

    body = _payload("cancel_booking", {})
    resp = await async_client.post("/v1/retell/tool", json=body)

    assert resp.status_code == 200
    assert "nome" in resp.json()["result"].lower()


@pytest.mark.asyncio
async def test_cancel_booking_success_deletes_calendars_and_enqueues_waitlist(
    async_client,
    bypass_retell_auth,
    monkeypatch,
):
    """End-to-end happy path:
      - booking found,
      - DB updated to 'cancelled',
      - Google + Microsoft calendar deletions attempted (external_booking_uid set),
      - waitlist worker enqueued for the freed slot when feature_waitlist=True."""
    import app.routers.retell as retell_module
    import app.services.tenant as tenant_module
    from app.services.tenant import TenantWithServices

    # Tenant with feature_waitlist=True so the cancel path enqueues waitlist_check.
    svc = types.SimpleNamespace(
        id=SERVICE_ID,
        name="Visita Demo",
        slug="visita-demo",
        duration_min=30,
        is_active=True,
        tenant_id=TENANT_ID,
    )
    tenant = TenantWithServices(
        id=TENANT_ID,
        name="Studio Test",
        slug="studio-test",
        to_number="+393383085837",
        timezone="Europe/Rome",
        owner_phone=None,
        business_type="medico",
        agent_instructions=None,
        opening_hours=None,
        sip_trunk_uri=None,
        feature_waitlist=True,
        feature_owner_approval=False,
        feature_reminders=True,
        owner_approval_timeout_hours=2,
        services=[svc],
    )
    monkeypatch.setattr(tenant_module, "get_tenant", AsyncMock(return_value=tenant))
    monkeypatch.setattr(retell_module, "get_tenant", AsyncMock(return_value=tenant))

    # Booking with an external UID (non-VX-prefixed → triggers calendar deletion).
    booking = types.SimpleNamespace(
        id=BOOKING_ID,
        tenant_id=TENANT_ID,
        service_id=SERVICE_ID,
        patient_name="Mario Rossi",
        status="confirmed",
        external_booking_uid="google-event-abc123",
        start_iso_utc=datetime.now(UTC) + timedelta(days=2),
        end_iso_utc=datetime.now(UTC) + timedelta(days=2, minutes=30),
    )
    state = _patch_cancel_dependencies(monkeypatch, booking=booking)

    # Capture waitlist enqueue calls.
    enqueue_mock = AsyncMock()
    import app.workers.registry as registry_module

    monkeypatch.setattr(registry_module, "enqueue_job", enqueue_mock)

    body = _payload("cancel_booking", {"patient_name": "Mario Rossi"})
    resp = await async_client.post("/v1/retell/tool", json=body)

    assert resp.status_code == 200
    result = resp.json()["result"].lower()
    assert "cancellata" in result
    assert "mario rossi" in result

    # DB UPDATE was issued.
    assert len(state["update_calls"]) >= 1, "expected an UPDATE Booking call"
    # Both calendar providers were attempted with the external UID.
    assert state["google_delete_calls"] == [(TENANT_ID, "google-event-abc123")]
    assert state["microsoft_delete_calls"] == [(TENANT_ID, "google-event-abc123")]
    # Waitlist worker was enqueued for the freed slot.
    assert enqueue_mock.await_count == 1
    call_args = enqueue_mock.await_args
    assert call_args.args[0] == "waitlist_check"
    assert call_args.kwargs["tenant_id"] == str(TENANT_ID)
    assert call_args.kwargs["service_id"] == str(SERVICE_ID)
    assert call_args.kwargs["freed_slot_start"] == booking.start_iso_utc.isoformat()


@pytest.mark.asyncio
async def test_cancel_booking_internal_uid_skips_calendar_delete(
    async_client,
    bypass_retell_auth,
    mock_tenant_resolver,
    monkeypatch,
):
    """Bookings with internal VX-* uids must NOT trigger external calendar
    deletion (no Google/Microsoft event was ever created)."""
    booking = types.SimpleNamespace(
        id=BOOKING_ID,
        tenant_id=TENANT_ID,
        service_id=SERVICE_ID,
        patient_name="Anna Bianchi",
        status="confirmed",
        external_booking_uid="VX-internal-xyz",
        start_iso_utc=datetime.now(UTC) + timedelta(days=1),
        end_iso_utc=datetime.now(UTC) + timedelta(days=1, minutes=30),
    )
    state = _patch_cancel_dependencies(monkeypatch, booking=booking)

    body = _payload("cancel_booking", {"patient_name": "Anna Bianchi"})
    resp = await async_client.post("/v1/retell/tool", json=body)

    assert resp.status_code == 200
    assert "cancellata" in resp.json()["result"].lower()
    # Neither calendar provider should be touched.
    assert state["google_delete_calls"] == []
    assert state["microsoft_delete_calls"] == []


# ── T4: WhatsApp E.164 validation ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_whatsapp_inbound_rejects_malformed_phone_numbers(
    async_client, monkeypatch
):
    """Malformed phone numbers in the Meta webhook payload must be skipped
    silently — no tenant lookup, no queue enqueue. This prevents downstream
    errors from Meta API rejecting our send attempts."""
    import app.routers.whatsapp as wa_module

    # Force signature verification to pass.
    monkeypatch.setattr(wa_module, "_verify_meta_signature", lambda *_a, **_k: None)

    # If the tenant lookup is reached, the test fails — we should bail out
    # before this is called for an invalid phone.
    tenant_lookup_called = {"hit": False}

    async def fake_tenant_lookup(*_a, **_k):
        tenant_lookup_called["hit"] = True
        return None

    monkeypatch.setattr(wa_module, "_lookup_tenant_by_wa_phone_id", fake_tenant_lookup)

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {
                                "phone_number_id": "1234567890",
                                "display_phone_number": "+393335555555",
                            },
                            "messages": [
                                {
                                    "from": "abc-not-a-number",  # malformed
                                    "type": "text",
                                    "id": "wamid.test1",
                                    "text": {"body": "ciao"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }

    resp = await async_client.post("/v1/whatsapp/webhook", json=payload)
    assert resp.status_code == 200
    assert tenant_lookup_called["hit"] is False


# ── T5: per-call circuit breaker ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retell_per_call_circuit_breaker_trips(
    async_client,
    bypass_retell_auth,
    mock_tenant_resolver,
    mock_db_session,
    monkeypatch,
):
    """When a single Retell call_id exceeds the per-call tool-invocation cap,
    the handler must return a friendly Italian message and skip dispatch."""
    import app.core.redis_client as redis_client

    # Force the rate limiter to deny — simulates the 21st tool call.
    async def fake_rl(key, max_requests, window_seconds):
        assert key.startswith("retell:call:")
        return False, 21

    monkeypatch.setattr(redis_client, "rate_limit_check", fake_rl)

    body = _payload("get_client_config", {})
    resp = await async_client.post("/v1/retell/tool", json=body)

    assert resp.status_code == 200
    msg = resp.json()["result"].lower()
    assert "troppe richieste" in msg


@pytest.mark.asyncio
async def test_retell_per_call_circuit_breaker_allows_under_limit(
    async_client,
    bypass_retell_auth,
    mock_tenant_resolver,
    mock_db_session,
    monkeypatch,
):
    """Under the cap, the handler proceeds normally (no breaker trip)."""
    import app.core.redis_client as redis_client

    async def fake_rl(key, max_requests, window_seconds):
        return True, 3

    monkeypatch.setattr(redis_client, "rate_limit_check", fake_rl)

    body = _payload("get_client_config", {})
    resp = await async_client.post("/v1/retell/tool", json=body)

    assert resp.status_code == 200
    assert "troppe richieste" not in resp.json()["result"].lower()


# ── T6: outbound DLQ monitoring ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_outbound_dlq_report_aggregates_counts(monkeypatch):
    """run_outbound_dlq_report must return failed_recent/failed_stale/stuck
    counts pulled from a single aggregate query."""
    import app.workers.outbound as outbound_module

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()
        r = MagicMock()
        r.first = MagicMock(return_value=(5, 12, 0))  # recent, stale, stuck
        s.execute = AsyncMock(return_value=r)
        yield s

    monkeypatch.setattr(outbound_module, "get_session", fake_session)

    counts = await outbound_module.run_outbound_dlq_report()
    assert counts == {"failed_recent": 5, "failed_stale": 12, "stuck_queued": 0}


@pytest.mark.asyncio
async def test_outbound_dlq_archive_returns_deleted_count(monkeypatch):
    """run_outbound_dlq_archive must DELETE old failed messages and report
    the row count to the caller."""
    import app.workers.outbound as outbound_module

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()
        r = MagicMock()
        r.rowcount = 7
        s.execute = AsyncMock(return_value=r)
        yield s

    monkeypatch.setattr(outbound_module, "get_session", fake_session)

    deleted = await outbound_module.run_outbound_dlq_archive(retention_days=30)
    assert deleted == 7
