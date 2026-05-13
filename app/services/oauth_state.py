"""
OAuth CSRF state helper — Redis-backed, one-shot nonces.

Used by both Google and Microsoft OAuth flows to prevent token-substitution
attacks (CSRF on the callback endpoint).

Flow:
  1. generate_oauth_state(tenant_id, provider) → opaque nonce
     - stores nonce → {tenant_id, provider} in Redis with 10-min TTL
  2. OAuth provider redirects to callback with state=<nonce>
  3. verify_oauth_state(nonce) → (tenant_id, provider)
     - deletes key after read (one-shot)
     - raises HTTPException 400 if missing, expired, or malformed

Security properties:
- TTL 10 min — short enough that an intercepted state param is useless
- One-shot (DEL after read) — prevents replay
- secrets.token_urlsafe(32) — 256 bits of entropy, URL-safe
"""

from __future__ import annotations

import json
import secrets
from uuid import UUID

from fastapi import HTTPException

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_STATE_TTL_SECONDS = 600  # 10 minutes
_KEY_PREFIX = "oauth:state:"


def _key(nonce: str) -> str:
    return f"{_KEY_PREFIX}{nonce}"


async def generate_oauth_state(tenant_id: str | UUID, provider: str) -> str:
    """
    Generate a one-shot CSRF nonce and store it in Redis.

    Returns the nonce to embed in the OAuth `state` parameter.
    """
    import redis.asyncio as aioredis

    nonce = secrets.token_urlsafe(32)
    payload = json.dumps({"tenant_id": str(tenant_id), "provider": provider})

    r = aioredis.from_url(settings.redis_url, encoding="utf-8", decode_responses=True)  # type: ignore[no-untyped-call]
    try:
        await r.setex(_key(nonce), _STATE_TTL_SECONDS, payload)
    finally:
        await r.aclose()

    logger.info("oauth_state_generated", provider=provider, tenant_id=str(tenant_id))
    return nonce


async def verify_oauth_state(nonce: str) -> tuple[UUID, str]:
    """
    Verify and consume a CSRF nonce.

    Returns (tenant_id: UUID, provider: str).
    Deletes the key after successful read — one-shot.
    Raises HTTPException(400) if the nonce is missing, expired, or malformed.
    """
    import redis.asyncio as aioredis

    r = aioredis.from_url(settings.redis_url, encoding="utf-8", decode_responses=True)  # type: ignore[no-untyped-call]
    try:
        raw = await r.getdel(_key(nonce))
    finally:
        await r.aclose()

    if not raw:
        logger.warning("oauth_state_invalid_or_expired", nonce=nonce[:8] + "...")
        raise HTTPException(
            status_code=400,
            detail="OAuth state invalid or expired. Restart the OAuth flow.",
        )

    try:
        data = json.loads(raw)
        tenant_id = UUID(data["tenant_id"])
        provider = data["provider"]
    except (KeyError, ValueError, TypeError) as exc:
        logger.error("oauth_state_malformed", error=str(exc))
        raise HTTPException(status_code=400, detail="OAuth state malformed.") from exc

    logger.info("oauth_state_verified", provider=provider, tenant_id=str(tenant_id))
    return tenant_id, provider
