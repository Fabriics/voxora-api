"""
Performance baseline — Voxora API hardening session, FASE 3.2.

Runs three workloads against the in-process FastAPI app (no real network):
  1. 50× GET /health
  2. 50× GET /v1/chat/config/{slug}        (mock tenant resolver)
  3. 10× POST /v1/chat/message (mocked Anthropic with 2-turn tool dispatch)

Outputs a table with p50/p95/p99 plus mean, and dumps the raw timings to
/tmp/perf_baseline.json. Intended to be re-run after future changes to spot
regressions; on this first run the values become the recorded baseline.

Usage:
    .venv/bin/python scripts/perf_baseline.py
"""
from __future__ import annotations

import asyncio
import json
import statistics
import time
import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    k = (len(s) - 1) * pct
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return s[f]
    return s[f] + (s[c] - s[f]) * (k - f)


def _summary(label: str, samples_ms: list[float]) -> dict:
    return {
        "label": label,
        "n": len(samples_ms),
        "mean_ms": round(statistics.mean(samples_ms), 2),
        "p50_ms": round(_percentile(samples_ms, 0.50), 2),
        "p95_ms": round(_percentile(samples_ms, 0.95), 2),
        "p99_ms": round(_percentile(samples_ms, 0.99), 2),
        "min_ms": round(min(samples_ms), 2),
        "max_ms": round(max(samples_ms), 2),
    }


# ── Stubs to keep the in-process probe self-contained ────────────────────────


def _patch_chat_pipeline(monkey_apply, *, claude_turns: int = 2):
    """Stub Anthropic + tenant resolution so /v1/chat/message returns ~instantly.

    Returns the patcher functions; caller is expected to apply them via
    its own monkeypatch context.
    """
    from contextlib import asynccontextmanager
    import app.routers.chat as chat_module

    state = {"calls": 0}

    async def fake_call_claude(system, messages, tools):
        state["calls"] += 1
        if state["calls"] % claude_turns == 1 and claude_turns > 1:
            return {
                "content": [{
                    "type": "tool_use", "id": "toolu_x",
                    "name": "get_availability",
                    "input": {"start_date": "2026-06-15"},
                }],
                "stop_reason": "tool_use",
            }
        return {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}

    async def fake_execute_tool(name, args, tenant, session_id, *, from_phone=None):
        if name == "get_availability":
            return ("Slot disponibili", {"slot_options": []})
        return ("ok", {})

    fake_tenant = types.SimpleNamespace(
        id=uuid.UUID("33333333-3333-3333-3333-333333333333"),
        name="Studio Perf", slug="perf", to_number="+390000000099",
        timezone="Europe/Rome", owner_phone=None, services=[],
        feature_waitlist=False, feature_owner_approval=False,
        feature_reminders=True, feature_patient_recognition=False,
        owner_approval_timeout_hours=2, business_type="medico",
        agent_instructions=None, opening_hours=None, greeting_template=None,
        sip_trunk_uri=None, voice_number_type=None, retell_phone_number=None,
        meta_phone_number_id=None, meta_waba_id=None, whatsapp_number=None,
        whatsapp_number_type=None, sofia_voice_enabled=True,
        sofia_voice_start=None, sofia_voice_end=None, sofia_voice_days=None,
        sofia_whatsapp_enabled=False, sofia_whatsapp_start=None,
        sofia_whatsapp_end=None, sofia_whatsapp_days=None, context_rules=None,
    )
    fake_client = types.SimpleNamespace(
        id=fake_tenant.id, slug=fake_tenant.slug,
        to_number=fake_tenant.to_number, is_active=True,
    )

    @asynccontextmanager
    async def fake_session(*_a, **_k):
        s = MagicMock()
        r = MagicMock()
        r.scalar_one_or_none = MagicMock(return_value=fake_client)
        s.execute = AsyncMock(return_value=r)
        yield s

    return {
        "patches": [
            (chat_module, "_call_claude", fake_call_claude),
            (chat_module, "_execute_tool", fake_execute_tool),
            (chat_module, "get_session", fake_session),
            (chat_module, "get_tenant", AsyncMock(return_value=fake_tenant)),
        ],
        "state": state,
    }


async def _run_workload(client, method, url, *, n, json_body=None) -> list[float]:
    """Run `n` requests and return per-request elapsed milliseconds."""
    samples = []
    for _ in range(n):
        t0 = time.perf_counter()
        if method == "GET":
            r = await client.get(url)
        else:
            r = await client.post(url, json=json_body)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if r.status_code >= 400:
            # Don't taint the baseline with a misconfigured run.
            raise RuntimeError(f"{method} {url} → {r.status_code} {r.text[:200]}")
        samples.append(elapsed_ms)
    return samples


async def main() -> None:
    from httpx import ASGITransport, AsyncClient
    from app.main import create_app
    from app.services import sofia_persona as sofia_module

    # We want the perf numbers to reflect the real prompt-build path, but
    # without hitting Anthropic. The Anthropic call is the only blocking
    # external IO in the chat path; everything else is in-process.
    config = _patch_chat_pipeline(None, claude_turns=2)
    saved = []
    for module, attr, value in config["patches"]:
        saved.append((module, attr, getattr(module, attr, None)))
        setattr(module, attr, value)

    try:
        app = create_app()
        results = {}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. /health
            samples_health = await _run_workload(client, "GET", "/health", n=50)
            results["health"] = _summary("/health", samples_health)

            # 2. /v1/chat/config/{slug}
            samples_cfg = await _run_workload(
                client, "GET", "/v1/chat/config/perf", n=50,
            )
            results["chat_config"] = _summary("/v1/chat/config/{slug}", samples_cfg)

            # 3. /v1/chat/message (full agentic round-trip, mocked Claude)
            payload = {
                "session_id": "perf-sess",
                "tenant_slug": "perf",
                "message": "Vorrei prenotare lunedi 15 giugno",
                "history": [],
            }
            samples_chat = await _run_workload(
                client, "POST", "/v1/chat/message", n=10, json_body=payload,
            )
            results["chat_message"] = _summary(
                "/v1/chat/message (mocked Claude, 2 turns)", samples_chat,
            )

        out_path = "/tmp/perf_baseline.json"
        with open(out_path, "w") as f:
            json.dump(results, f, indent=2)

        # Pretty table.
        print()
        print(f"{'Endpoint':<45} {'n':>4} {'p50':>8} {'p95':>8} {'p99':>8} {'mean':>8}")
        print("-" * 85)
        for r in results.values():
            print(
                f"{r['label']:<45} {r['n']:>4} "
                f"{r['p50_ms']:>7.2f}ms {r['p95_ms']:>7.2f}ms "
                f"{r['p99_ms']:>7.2f}ms {r['mean_ms']:>7.2f}ms"
            )
        print()
        print(f"Raw samples: {out_path}")

    finally:
        for module, attr, original in saved:
            if original is not None:
                setattr(module, attr, original)


if __name__ == "__main__":
    asyncio.run(main())
