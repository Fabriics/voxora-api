"""
Integration tests — full HTTP layer with mocked external services.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient


class TestHealthEndpoints:
    @pytest.mark.asyncio
    async def test_health_returns_200(self, async_client: AsyncClient):
        r = await async_client.get("/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

    @pytest.mark.asyncio
    async def test_health_has_uptime(self, async_client: AsyncClient):
        r = await async_client.get("/health")
        assert "uptime_seconds" in r.json()

    @pytest.mark.asyncio
    async def test_correlation_id_propagated(self, async_client: AsyncClient):
        cid = "test-correlation-id-xyz"
        r = await async_client.get("/health", headers={"X-Correlation-ID": cid})
        assert r.headers["X-Correlation-ID"] == cid

    @pytest.mark.asyncio
    async def test_response_time_header_present(self, async_client: AsyncClient):
        r = await async_client.get("/health")
        assert "X-Response-Time-Ms" in r.headers

    @pytest.mark.asyncio
    async def test_ready_with_mocked_db_and_redis(self, async_client: AsyncClient, monkeypatch):
        """Fix C8: /ready must check both DB and Redis, both up → 200."""
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, MagicMock

        import app.routers.health as health_module

        @asynccontextmanager
        async def mock_session(*args, **kwargs):
            s = AsyncMock()
            s.execute = AsyncMock(return_value=MagicMock())
            yield s

        fake_redis = MagicMock()
        fake_redis.ping = AsyncMock(return_value=True)

        monkeypatch.setattr(health_module, "get_session", mock_session)
        monkeypatch.setattr(health_module, "get_redis", lambda: fake_redis)

        r = await async_client.get("/ready")
        assert r.status_code == 200
        body = r.json()
        assert body["checks"]["database"] == "ok"
        assert body["checks"]["redis"] == "ok"

    @pytest.mark.asyncio
    async def test_ready_returns_503_when_redis_down(self, async_client: AsyncClient, monkeypatch):
        """Fix C8: Redis failure must turn /ready into 503 (was 200 pre-fix)."""
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, MagicMock

        import app.routers.health as health_module

        @asynccontextmanager
        async def mock_session(*args, **kwargs):
            s = AsyncMock()
            s.execute = AsyncMock(return_value=MagicMock())
            yield s

        fake_redis = MagicMock()
        fake_redis.ping = AsyncMock(side_effect=ConnectionError("redis is down"))

        monkeypatch.setattr(health_module, "get_session", mock_session)
        monkeypatch.setattr(health_module, "get_redis", lambda: fake_redis)

        r = await async_client.get("/ready")
        assert r.status_code == 503
        body = r.json()
        assert body["checks"]["database"] == "ok"
        assert body["checks"]["redis"] == "error"

    @pytest.mark.asyncio
    async def test_ready_returns_503_when_redis_timeout(
        self, async_client: AsyncClient, monkeypatch
    ):
        """Fix C8: a Redis ping that exceeds the timeout fails the probe."""
        import asyncio
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, MagicMock

        import app.routers.health as health_module

        @asynccontextmanager
        async def mock_session(*args, **kwargs):
            s = AsyncMock()
            s.execute = AsyncMock(return_value=MagicMock())
            yield s

        async def slow_ping():
            await asyncio.sleep(5)  # > _REDIS_PING_TIMEOUT_SEC

        fake_redis = MagicMock()
        fake_redis.ping = slow_ping

        monkeypatch.setattr(health_module, "get_session", mock_session)
        monkeypatch.setattr(health_module, "get_redis", lambda: fake_redis)
        # Tighten timeout so the test runs fast.
        monkeypatch.setattr(health_module, "_REDIS_PING_TIMEOUT_SEC", 0.05)

        r = await async_client.get("/ready")
        assert r.status_code == 503
        assert r.json()["checks"]["redis"] == "timeout"


# TestCalWebhook removed (F1 2026-05-04) — Cal.com decommissioned.


class TestOwnerApproval:
    @pytest.mark.asyncio
    async def test_invalid_action_returns_400(self, async_client: AsyncClient):
        r = await async_client.get(
            "/v1/webhook/owner-approval",
            params={
                "token": "tok",
                "action": "delete",
                "tid": "00000000-0000-0000-0000-000000000001",
            },
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_invalid_tid_returns_400(self, async_client: AsyncClient):
        r = await async_client.get(
            "/v1/webhook/owner-approval",
            params={"token": "tok", "action": "approve", "tid": "not-a-uuid"},
        )
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_missing_token_returns_404(self, async_client: AsyncClient, mock_db_session):
        """Non-existent token must return 404 (mocked session returns None)."""
        r = await async_client.get(
            "/v1/webhook/owner-approval",
            params={
                "token": "nonexistent-token",
                "action": "approve",
                "tid": "00000000-0000-0000-0000-000000000001",
            },
        )
        assert r.status_code == 404
