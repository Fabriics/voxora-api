"""
Tests for Fix C5 — propagate from_phone in chat.py:_execute_tool.

Regression guarded:
  Web chat used to call _execute_tool without the caller's phone, which made
  cancel_booking and get_my_bookings fall back to name-only matching. This
  let any web user cancel any booking they knew the name of.

Test approach: stub _execute_tool to capture its kwargs, then drive the
full /v1/chat/message endpoint and assert from_phone is passed through.
"""

from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def chat_stubs(monkeypatch):
    """Stub Anthropic, tenant resolver, rate limit, and capture _execute_tool calls."""
    import app.routers.chat as chat_module

    captured = {"calls": []}

    async def fake_execute_tool(name, args, tenant, session_id, *, from_phone=None):
        captured["calls"].append(
            {
                "name": name,
                "args": args,
                "session_id": session_id,
                "from_phone": from_phone,
            }
        )
        return ("ok", {})

    # Single-turn fake Claude: returns text immediately, no tool calls.
    async def fake_call_claude(system, messages, tools):
        return {"content": [{"type": "text", "text": "Risposta Sofia"}], "stop_reason": "end_turn"}

    # Tool-call Claude: emits a cancel_booking tool_use first turn, then text.
    state_tool_call = {"calls_made": 0}

    async def fake_call_claude_with_tool(system, messages, tools):
        state_tool_call["calls_made"] += 1
        if state_tool_call["calls_made"] == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "cancel_booking",
                        "input": {"patient_name": "Mario Rossi"},
                    }
                ],
                "stop_reason": "tool_use",
            }
        return {"content": [{"type": "text", "text": "Cancellata"}], "stop_reason": "end_turn"}

    # Tenant resolver
    fake_tenant = types.SimpleNamespace(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        name="Studio Test",
        slug="studio-test",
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

    async def fake_get_tenant(to_number):
        return fake_tenant

    # Bypass tenant DB lookup by patching get_session to return a session whose
    # SELECT Client returns fake_client.
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_session(*_args, **_kwargs):
        s = MagicMock()
        r = MagicMock()
        r.scalar_one_or_none = MagicMock(return_value=fake_client)
        s.execute = AsyncMock(return_value=r)
        yield s

    monkeypatch.setattr(chat_module, "get_session", fake_session)
    monkeypatch.setattr(chat_module, "get_tenant", fake_get_tenant)
    monkeypatch.setattr(chat_module, "_execute_tool", fake_execute_tool)
    monkeypatch.setattr(chat_module, "_call_claude", fake_call_claude_with_tool)

    # Bypass auth (Fix C1: in dev mode, missing secret bypasses).
    return {"captured": captured, "claude_state": state_tool_call}


@pytest.mark.asyncio
async def test_from_phone_propagated_when_provided(chat_stubs):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(
            "/v1/chat/message",
            json={
                "session_id": "sess-1",
                "tenant_slug": "studio-test",
                "message": "cancella la prenotazione di Mario Rossi",
                "patient_phone": "+393389999999",
                "history": [],
            },
            headers={"X-Voxora-Chat-Secret": "test-chat-secret-e2e"},
        )

    assert r.status_code == 200, r.text
    calls = chat_stubs["captured"]["calls"]
    assert len(calls) == 1, f"expected 1 tool call, got {len(calls)}"
    assert calls[0]["name"] == "cancel_booking"
    assert (
        calls[0]["from_phone"] == "+393389999999"
    ), f"from_phone must be propagated; got {calls[0]['from_phone']!r}"


@pytest.mark.asyncio
async def test_from_phone_none_when_not_provided(chat_stubs):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(
            "/v1/chat/message",
            json={
                "session_id": "sess-2",
                "tenant_slug": "studio-test",
                "message": "cancella la prenotazione",
                # patient_phone omitted entirely
                "history": [],
            },
            headers={"X-Voxora-Chat-Secret": "test-chat-secret-e2e"},
        )

    assert r.status_code == 200, r.text
    calls = chat_stubs["captured"]["calls"]
    assert len(calls) == 1
    assert (
        calls[0]["from_phone"] is None
    ), "from_phone should be None when widget didn't collect a phone"
