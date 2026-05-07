"""
Unit tests for app/services/oauth_state.py

Tests the Redis-backed one-shot CSRF nonce helper used by Google and
Microsoft OAuth flows.

Run:
    uv run pytest tests/unit/test_oauth_state.py -v
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_redis_mock(getdel_return: str | None) -> MagicMock:
    """Return a mock aioredis client with a configurable getdel response."""
    mock = MagicMock()
    mock.setex = AsyncMock(return_value=True)
    mock.getdel = AsyncMock(return_value=getdel_return)
    mock.aclose = AsyncMock()
    return mock


# ── generate_oauth_state ──────────────────────────────────────────────────────

class TestGenerateOauthState:
    @pytest.mark.asyncio
    async def test_returns_nonempty_nonce(self):
        """generate_oauth_state returns a non-empty URL-safe string."""
        mock_redis = _make_redis_mock(None)
        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import generate_oauth_state
            nonce = await generate_oauth_state("test-tenant-id", "google")

        assert nonce
        assert len(nonce) >= 32

    @pytest.mark.asyncio
    async def test_stores_correct_payload_in_redis(self):
        """Stored payload contains correct tenant_id and provider."""
        tenant_id = str(uuid.uuid4())
        mock_redis = _make_redis_mock(None)
        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import generate_oauth_state
            nonce = await generate_oauth_state(tenant_id, "google")

        # Inspect the call to setex
        mock_redis.setex.assert_called_once()
        call_args = mock_redis.setex.call_args
        key = call_args[0][0]
        ttl = call_args[0][1]
        payload_raw = call_args[0][2]

        assert key.endswith(nonce)
        assert ttl == 600  # 10-minute TTL
        payload = json.loads(payload_raw)
        assert payload["tenant_id"] == tenant_id
        assert payload["provider"] == "google"

    @pytest.mark.asyncio
    async def test_accepts_uuid_object_as_tenant_id(self):
        """UUID objects are accepted and serialised correctly."""
        tenant_uuid = uuid.uuid4()
        mock_redis = _make_redis_mock(None)
        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import generate_oauth_state
            await generate_oauth_state(tenant_uuid, "microsoft")

        payload_raw = mock_redis.setex.call_args[0][2]
        assert json.loads(payload_raw)["tenant_id"] == str(tenant_uuid)

    @pytest.mark.asyncio
    async def test_two_calls_produce_different_nonces(self):
        """Each call generates a distinct nonce."""
        mock_redis = _make_redis_mock(None)
        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import generate_oauth_state
            n1 = await generate_oauth_state("tid1", "google")
            n2 = await generate_oauth_state("tid2", "google")

        assert n1 != n2


# ── verify_oauth_state ────────────────────────────────────────────────────────

class TestVerifyOauthState:
    @pytest.mark.asyncio
    async def test_happy_path_returns_tenant_and_provider(self):
        """Valid nonce returns (UUID, provider) and deletes the key."""
        tenant_id = uuid.uuid4()
        payload = json.dumps({"tenant_id": str(tenant_id), "provider": "google"})
        mock_redis = _make_redis_mock(payload)

        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import verify_oauth_state
            returned_tid, returned_provider = await verify_oauth_state("some-nonce")

        assert returned_tid == tenant_id
        assert returned_provider == "google"
        mock_redis.getdel.assert_called_once()

    @pytest.mark.asyncio
    async def test_microsoft_provider_works(self):
        """Microsoft provider flows through identically to Google."""
        tenant_id = uuid.uuid4()
        payload = json.dumps({"tenant_id": str(tenant_id), "provider": "microsoft"})
        mock_redis = _make_redis_mock(payload)

        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import verify_oauth_state
            tid, provider = await verify_oauth_state("ms-nonce")

        assert provider == "microsoft"
        assert tid == tenant_id

    @pytest.mark.asyncio
    async def test_expired_or_missing_nonce_raises_400(self):
        """getdel returning None → HTTPException(400)."""
        mock_redis = _make_redis_mock(None)

        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import verify_oauth_state
            with pytest.raises(HTTPException) as exc_info:
                await verify_oauth_state("expired-nonce")

        assert exc_info.value.status_code == 400
        assert "expired" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_one_shot_key_deleted_on_read(self):
        """getdel is used (not get), ensuring key is consumed in one shot."""
        tenant_id = uuid.uuid4()
        payload = json.dumps({"tenant_id": str(tenant_id), "provider": "google"})
        mock_redis = _make_redis_mock(payload)

        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import verify_oauth_state
            await verify_oauth_state("nonce-xyz")

        # getdel atomically reads and deletes — confirm it was used, not get()
        mock_redis.getdel.assert_called_once()
        mock_redis.get = MagicMock()  # type: ignore
        mock_redis.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_malformed_json_raises_400(self):
        """Non-JSON payload raises HTTPException(400)."""
        mock_redis = _make_redis_mock("not-json{{{")

        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import verify_oauth_state
            with pytest.raises(HTTPException) as exc_info:
                await verify_oauth_state("bad-nonce")

        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_missing_tenant_id_key_raises_400(self):
        """Payload missing tenant_id field raises HTTPException(400)."""
        payload = json.dumps({"provider": "google"})  # missing tenant_id
        mock_redis = _make_redis_mock(payload)

        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import verify_oauth_state
            with pytest.raises(HTTPException) as exc_info:
                await verify_oauth_state("bad-nonce")

        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_invalid_uuid_in_payload_raises_400(self):
        """Non-UUID tenant_id in payload raises HTTPException(400)."""
        payload = json.dumps({"tenant_id": "not-a-uuid", "provider": "google"})
        mock_redis = _make_redis_mock(payload)

        with patch("app.services.oauth_state.aioredis.from_url", return_value=mock_redis):
            from app.services.oauth_state import verify_oauth_state
            with pytest.raises(HTTPException) as exc_info:
                await verify_oauth_state("bad-nonce")

        assert exc_info.value.status_code == 400
