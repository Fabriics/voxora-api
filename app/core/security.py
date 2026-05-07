"""
Security utilities.

Provides HMAC-SHA256 webhook verification for Retell.
All comparisons use hmac.compare_digest() to prevent timing attacks.

References:
- Retell webhook security: https://docs.retellai.com/features/webhook-security

History:
- 2026-05-04 (F1): removed verify_cal_signature and verify_twilio_signature
  along with the Cal.com / Twilio decommissioning.
"""

from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import HTTPException, Request, status

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# Maximum age of an inbound webhook before we reject it as a replay attack.
# Retell includes X-Retell-Timestamp (Unix seconds); we reject if abs(now - ts) > this.
WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS = 300  # 5 minutes


def require_secret_or_warn(secret_value: str, secret_name: str) -> bool:
    """
    Fix C1 — fail-closed in production, fail-open with warning in dev/staging.

    Returns True if `secret_value` is non-empty (caller should proceed with
    verification). If empty:
    - in production: log error and raise HTTPException(503).
    - in dev/staging: log warning and return False so the caller can bypass
      the verification step (useful for local development).

    This consolidates the previously duplicated `if not secret: log warning; return`
    pattern across whatsapp/retell/chat into one consistent policy.
    """
    if secret_value:
        return True
    if settings.is_production:
        logger.error(
            "webhook_secret_missing_in_production",
            secret=secret_name,
            policy="fail_closed",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{secret_name} not configured in production",
        )
    logger.warning(
        "webhook_secret_missing_dev_bypass",
        secret=secret_name,
        environment=settings.environment,
    )
    return False


def verify_retell_signature(
    raw_body: bytes,
    signature_header: str,
    timestamp_header: str,
    secret: str,
) -> None:
    """
    Verify the HMAC-SHA256 signature sent by Retell on inbound webhook calls.

    Retell signs the raw request body using HMAC-SHA256 with the webhook secret.
    The signature is sent in the X-Retell-Signature header (hex-encoded).
    The Unix timestamp is sent in X-Retell-Timestamp.

    Raises HTTPException(401) if signature or timestamp is invalid.

    Reference: https://docs.retellai.com/features/webhook-security
    """
    # 1. Check timestamp to prevent replay attacks
    try:
        request_ts = int(timestamp_header)
    except (ValueError, TypeError) as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid X-Retell-Timestamp",
        ) from err

    now = int(time.time())
    if abs(now - request_ts) > WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook timestamp out of tolerance (possible replay attack)",
        )

    # 2. Compute expected signature: HMAC-SHA256(secret, body)
    expected = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    # 3. Timing-safe comparison
    if not hmac.compare_digest(expected, signature_header.lower()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Retell webhook signature",
        )


async def get_raw_body(request: Request) -> bytes:
    """
    FastAPI dependency that reads and caches the raw request body.

    Needed because FastAPI's body parsing is destructive — once read by
    JSON parsing, the raw bytes are gone. We need raw bytes for HMAC verification.

    Usage:
        @router.post("/webhook")
        async def handler(
            request: Request,
            raw_body: bytes = Depends(get_raw_body),
            data: MyModel = Body(...),
        ): ...
    """
    body = await request.body()
    # Cache on the request state so it can be read again by JSON parser
    request.state.raw_body = body
    return body
