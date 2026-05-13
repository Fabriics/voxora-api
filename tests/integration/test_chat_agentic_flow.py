"""
End-to-end test for the Sofia chat agentic loop with a mocked Anthropic API.

Covers the happy path:
  user message → Claude returns get_availability tool_use →
  backend dispatches → Claude returns final text → endpoint returns 200.

The race-condition path is covered by tests/unit/test_reserve_slot_race.py
(Fix C3); the idempotency path by tests/unit/test_idempotency_booking.py
(Fix C6); fail-closed webhook by tests/unit/test_webhook_security.py (C1);
from_phone propagation by tests/unit/test_chat_from_phone_propagation.py (C5).
"""

from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def chat_e2e_stubs(monkeypatch):
    import app.routers.chat as chat_module

    state = {
        "tool_calls": [],
        "claude_calls": 0,
    }

    # Two-turn fake Claude: first turn → tool_use(get_availability),
    # second turn → final text reply.
    async def fake_call_claude(system, messages, tools):
        state["claude_calls"] += 1
        if state["claude_calls"] == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_avail",
                        "name": "get_availability",
                        "input": {"start_date": "2026-06-15"},
                    }
                ],
                "stop_reason": "tool_use",
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "Le posso proporre questi orari.",
                }
            ],
            "stop_reason": "end_turn",
        }

    async def fake_execute_tool(name, args, tenant, session_id, *, from_phone=None):
        state["tool_calls"].append({"name": name, "args": args})
        if name == "get_availability":
            slot = chat_module.SlotOption(
                label="lunedi 15 giugno alle 09:00",
                value="2026-06-15T09:00:00+02:00",
            )
            return ("Slot disponibili: 1. lunedi 15 giugno alle 09:00", {"slot_options": [slot]})
        return ("ok", {})

    fake_tenant = types.SimpleNamespace(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        name="Studio E2E",
        slug="studio-e2e",
        to_number="+390000000000",
        timezone="Europe/Rome",
        owner_phone=None,
        services=[],
        feature_waitlist=False,
        feature_owner_approval=False,
        feature_reminders=True,
        feature_patient_recognition=False,
        owner_approval_timeout_hours=2,
        business_type="medico",
        agent_instructions=None,
        opening_hours=None,
        greeting_template=None,
        sip_trunk_uri=None,
        voice_number_type=None,
        retell_phone_number=None,
        meta_phone_number_id=None,
        meta_waba_id=None,
        whatsapp_number=None,
        whatsapp_number_type=None,
        sofia_voice_enabled=True,
        sofia_voice_start=None,
        sofia_voice_end=None,
        sofia_voice_days=None,
        sofia_whatsapp_enabled=False,
        sofia_whatsapp_start=None,
        sofia_whatsapp_end=None,
        sofia_whatsapp_days=None,
        context_rules=None,
    )
    fake_client = types.SimpleNamespace(
        id=fake_tenant.id,
        slug=fake_tenant.slug,
        to_number=fake_tenant.to_number,
        is_active=True,
    )

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()
        r = MagicMock()
        r.scalar_one_or_none = MagicMock(return_value=fake_client)
        s.execute = AsyncMock(return_value=r)
        yield s

    monkeypatch.setattr(chat_module, "get_session", fake_session)
    monkeypatch.setattr(chat_module, "get_tenant", AsyncMock(return_value=fake_tenant))
    monkeypatch.setattr(chat_module, "_call_claude", fake_call_claude)
    monkeypatch.setattr(chat_module, "_execute_tool", fake_execute_tool)
    return state


@pytest.mark.asyncio
async def test_chat_agentic_simple_booking_flow(chat_e2e_stubs):
    """End-to-end happy path: tool_use round-trip yields a 200 response with
    slot_options. This validates the agentic loop wiring after Fix C5
    (from_phone propagation)."""
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(
            "/v1/chat/message",
            json={
                "session_id": "sess-e2e-1",
                "tenant_slug": "studio-e2e",
                "message": "Vorrei prenotare una visita lunedi 15 giugno",
                "patient_phone": "+393381234567",
                "history": [],
            },
            headers={"X-Voxora-Chat-Secret": "test-chat-secret-e2e"},
        )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["session_id"] == "sess-e2e-1"
    assert body["message"]
    # The mocked Claude emitted a get_availability tool_use → backend should
    # have dispatched it → response should expose slot_options.
    assert body["slot_options"] is not None
    assert len(body["slot_options"]) == 1
    assert body["slot_options"][0]["value"] == "2026-06-15T09:00:00+02:00"

    # Two Claude turns fired (tool_use, then final text).
    assert chat_e2e_stubs["claude_calls"] == 2
    # Exactly one tool dispatched.
    assert len(chat_e2e_stubs["tool_calls"]) == 1
    assert chat_e2e_stubs["tool_calls"][0]["name"] == "get_availability"


@pytest.mark.asyncio
async def test_chat_agentic_empty_response_falls_back(monkeypatch, chat_e2e_stubs):
    """If Claude exits without producing text and without tool_use, the
    endpoint must return a graceful Italian fallback (not crash)."""
    from httpx import ASGITransport, AsyncClient

    import app.routers.chat as chat_module
    from app.main import create_app

    async def empty_claude(system, messages, tools):
        return {"content": [], "stop_reason": "end_turn"}

    monkeypatch.setattr(chat_module, "_call_claude", empty_claude)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(
            "/v1/chat/message",
            json={
                "session_id": "sess-empty",
                "tenant_slug": "studio-e2e",
                "message": "ciao",
                "history": [],
            },
            headers={"X-Voxora-Chat-Secret": "test-chat-secret-e2e"},
        )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["message"], "fallback message must be non-empty"
