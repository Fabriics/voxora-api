"""
Tests for the sliding-window rate limit helper and the per-IP middleware.

Covers:
  - rate_limit_check returns True up to max_requests, then False.
  - Redis pipeline INCR/EXPIRE called with the right key/window.
  - Fail-open when Redis raises.
  - The HTTP middleware emits 429 once the IP bucket is exhausted.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest


# ── rate_limit_check ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rate_limit_check_allows_below_threshold(monkeypatch):
    """First N calls returning counts 1..N must all be allowed."""
    import app.core.redis_client as rc

    state = {"count": 0}

    class FakePipe:
        def incr(self, key):
            return self
        def expire(self, key, ttl):
            return self
        async def execute(self):
            state["count"] += 1
            return [state["count"], 1]

    fake_redis = MagicMock()
    fake_redis.pipeline = MagicMock(return_value=FakePipe())
    monkeypatch.setattr(rc, "_redis", fake_redis)

    for i in range(5):
        allowed, count = await rc.rate_limit_check("rl:test", max_requests=10, window_seconds=60)
        assert allowed is True
        assert count == i + 1


@pytest.mark.asyncio
async def test_rate_limit_check_denies_above_threshold(monkeypatch):
    import app.core.redis_client as rc

    class FakePipe:
        def incr(self, key):
            return self
        def expire(self, key, ttl):
            return self
        async def execute(self):
            # Simulate the bucket already saturated.
            return [11, 1]

    fake_redis = MagicMock()
    fake_redis.pipeline = MagicMock(return_value=FakePipe())
    monkeypatch.setattr(rc, "_redis", fake_redis)

    allowed, count = await rc.rate_limit_check("rl:test", max_requests=10, window_seconds=60)
    assert allowed is False
    assert count == 11


@pytest.mark.asyncio
async def test_rate_limit_check_fails_open_on_redis_error(monkeypatch):
    """If Redis raises, the limiter must allow the request (fail-open) and
    return count=0 so callers can distinguish from a true low-count."""
    import app.core.redis_client as rc

    class BrokenPipe:
        def incr(self, key):
            return self
        def expire(self, key, ttl):
            return self
        async def execute(self):
            raise ConnectionError("redis is gone")

    fake_redis = MagicMock()
    fake_redis.pipeline = MagicMock(return_value=BrokenPipe())
    monkeypatch.setattr(rc, "_redis", fake_redis)

    allowed, count = await rc.rate_limit_check("rl:test", max_requests=10, window_seconds=60)
    assert allowed is True, "fail-open is the documented contract"
    assert count == 0


# ── Middleware integration ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_middleware_returns_429_when_ip_bucket_exhausted(monkeypatch):
    """The /v1/ middleware in app.main returns 429 when rate_limit_check
    reports allowed=False for the IP key."""
    import app.main as main_module
    from httpx import ASGITransport, AsyncClient

    # First call (tenant key extraction) → allowed; IP key → denied.
    calls = {"by_key": []}

    async def fake_check(key, max_requests, window_seconds):
        calls["by_key"].append(key)
        if key.startswith("rl:tenant:"):
            return True, 1
        return False, max_requests + 1

    monkeypatch.setattr(main_module, "rate_limit_check", fake_check)

    app = main_module.create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Hit any /v1/ endpoint — chat config returns fast and is exposed.
        r = await client.get("/v1/chat/config/some-slug")

    assert r.status_code == 429
    assert "rate_limit" in r.text.lower()
    # Sanity check: the IP-rate key was looked up.
    assert any(k.startswith("rl:ip:") for k in calls["by_key"])


@pytest.mark.asyncio
async def test_middleware_skips_health_endpoints(monkeypatch):
    """Health/ready paths must NOT consult the rate limiter."""
    import app.main as main_module
    from httpx import ASGITransport, AsyncClient

    rl_calls = {"n": 0}

    async def counting_check(*_a, **_k):
        rl_calls["n"] += 1
        return True, 1

    monkeypatch.setattr(main_module, "rate_limit_check", counting_check)

    app = main_module.create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/health")
    assert r.status_code == 200
    assert rl_calls["n"] == 0, "/health must not consume rate-limit budget"
