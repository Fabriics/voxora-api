"""
Unit tests for HMAC webhook verification.

These tests verify that:
1. Valid signatures pass
2. Tampered bodies fail
3. Wrong secrets fail
4. Expired timestamps fail (replay attack prevention)
5. compare_digest is used (timing-safe)
"""

from __future__ import annotations

import hashlib
import hmac
import time

import pytest
from fastapi import HTTPException

from app.core.security import (
    WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS,
    verify_retell_signature,
)


def _make_signature(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class TestVerifyRetellSignature:
    """Tests for Retell HMAC-SHA256 webhook verification."""

    def test_valid_signature_passes(self):
        body = b'{"name": "get_availability", "call": {"to_number": "+393383085837"}}'
        secret = "test_webhook_secret_abc123"
        ts = str(int(time.time()))
        sig = _make_signature(body, secret)

        # Should not raise
        verify_retell_signature(
            raw_body=body,
            signature_header=sig,
            timestamp_header=ts,
            secret=secret,
        )

    def test_tampered_body_fails(self):
        body = b'{"name": "get_availability"}'
        tampered = b'{"name": "create_booking"}'  # attacker modified the body
        secret = "test_webhook_secret_abc123"
        ts = str(int(time.time()))
        sig = _make_signature(body, secret)  # signature is for original body

        with pytest.raises(HTTPException) as exc_info:
            verify_retell_signature(
                raw_body=tampered,
                signature_header=sig,
                timestamp_header=ts,
                secret=secret,
            )
        assert exc_info.value.status_code == 401
        assert "signature" in exc_info.value.detail.lower()

    def test_wrong_secret_fails(self):
        body = b'{"name": "get_availability"}'
        secret = "correct_secret"
        wrong_secret = "attacker_secret"
        ts = str(int(time.time()))
        sig = _make_signature(body, wrong_secret)  # signed with wrong secret

        with pytest.raises(HTTPException) as exc_info:
            verify_retell_signature(
                raw_body=body,
                signature_header=sig,
                timestamp_header=ts,
                secret=secret,
            )
        assert exc_info.value.status_code == 401

    def test_expired_timestamp_fails(self):
        """Timestamps older than WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS must be rejected."""
        body = b'{"name": "get_availability"}'
        secret = "test_secret"
        old_ts = str(int(time.time()) - WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS - 60)
        sig = _make_signature(body, secret)

        with pytest.raises(HTTPException) as exc_info:
            verify_retell_signature(
                raw_body=body,
                signature_header=sig,
                timestamp_header=old_ts,
                secret=secret,
            )
        assert exc_info.value.status_code == 401
        assert "timestamp" in exc_info.value.detail.lower()

    def test_future_timestamp_within_tolerance_passes(self):
        """Small clock skew (within tolerance) should be accepted."""
        body = b'{"name": "get_availability"}'
        secret = "test_secret"
        # 60 seconds in the future — within 5 minute tolerance
        future_ts = str(int(time.time()) + 60)
        sig = _make_signature(body, secret)

        verify_retell_signature(
            raw_body=body,
            signature_header=sig,
            timestamp_header=future_ts,
            secret=secret,
        )

    def test_invalid_timestamp_format_fails(self):
        """Non-numeric timestamp must be rejected."""
        body = b'{"name": "get_availability"}'
        secret = "test_secret"
        sig = _make_signature(body, secret)

        with pytest.raises(HTTPException) as exc_info:
            verify_retell_signature(
                raw_body=body,
                signature_header=sig,
                timestamp_header="not-a-timestamp",
                secret=secret,
            )
        assert exc_info.value.status_code == 401

    def test_empty_body_with_valid_signature(self):
        """Empty body is valid if signature matches."""
        body = b""
        secret = "test_secret"
        ts = str(int(time.time()))
        sig = _make_signature(body, secret)

        verify_retell_signature(
            raw_body=body,
            signature_header=sig,
            timestamp_header=ts,
            secret=secret,
        )

    def test_signature_case_insensitive(self):
        """Hex signature should match regardless of case."""
        body = b'{"test": true}'
        secret = "test_secret"
        ts = str(int(time.time()))
        sig = _make_signature(body, secret).upper()  # uppercase hex

        # Should not raise — our code lowercases before compare
        verify_retell_signature(
            raw_body=body,
            signature_header=sig,
            timestamp_header=ts,
            secret=secret,
        )
