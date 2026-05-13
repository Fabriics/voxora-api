"""
Tests for Fix C1 — webhook fail-open → fail-closed in production.

Verifies the require_secret_or_warn helper and the call sites in
whatsapp/retell/chat behave correctly:

  prod + secret missing  → 503
  prod + secret present  → proceeds (caller decides 200/401)
  dev  + secret missing  → bypass with warning (caller proceeds)
  dev  + secret present  → caller verifies as usual
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

# ── require_secret_or_warn unit tests ─────────────────────────────────────────


@pytest.fixture
def patched_settings(monkeypatch):
    """Lightweight settings patcher — flips environment without re-loading config."""
    import app.core.security as security_module

    class _Stub:
        environment = "development"

        @property
        def is_production(self) -> bool:
            return self.environment == "production"

    stub = _Stub()
    monkeypatch.setattr(security_module, "settings", stub)
    return stub


def test_secret_present_returns_true(patched_settings):
    from app.core.security import require_secret_or_warn

    assert require_secret_or_warn("some-secret", "TEST_SECRET") is True


def test_secret_missing_in_dev_returns_false(patched_settings):
    from app.core.security import require_secret_or_warn

    patched_settings.environment = "development"
    assert require_secret_or_warn("", "TEST_SECRET") is False


def test_secret_missing_in_staging_returns_false(patched_settings):
    """Staging is not production — same fail-open behaviour as dev."""
    from app.core.security import require_secret_or_warn

    patched_settings.environment = "staging"
    assert require_secret_or_warn("", "TEST_SECRET") is False


def test_secret_missing_in_prod_raises_503(patched_settings):
    from app.core.security import require_secret_or_warn

    patched_settings.environment = "production"
    with pytest.raises(HTTPException) as exc_info:
        require_secret_or_warn("", "TEST_SECRET")
    assert exc_info.value.status_code == 503
    assert "TEST_SECRET" in exc_info.value.detail


# ── _verify_meta_signature integration ────────────────────────────────────────


def _patch_settings(monkeypatch, **attrs):
    """Patch settings on every module that imports it from app.core.config."""
    import app.core.security as security_module
    import app.routers.chat as chat_module
    import app.routers.whatsapp as whatsapp_module

    class _Stub:
        environment = attrs.get("environment", "development")
        meta_wa_app_secret = attrs.get("meta_wa_app_secret", "")
        voxora_chat_secret = attrs.get("voxora_chat_secret", "")
        retell_webhook_secret = attrs.get("retell_webhook_secret", "")

        @property
        def is_production(self) -> bool:
            return self.environment == "production"

    stub = _Stub()
    monkeypatch.setattr(security_module, "settings", stub)
    monkeypatch.setattr(whatsapp_module, "settings", stub)
    monkeypatch.setattr(chat_module, "settings", stub)
    return stub


def test_verify_meta_signature_dev_bypass(monkeypatch):
    _patch_settings(monkeypatch, environment="development", meta_wa_app_secret="")
    from app.routers.whatsapp import _verify_meta_signature

    # Should not raise — dev bypass.
    _verify_meta_signature(b'{"x":1}', signature_header="")


def test_verify_meta_signature_prod_missing_secret_503(monkeypatch):
    _patch_settings(monkeypatch, environment="production", meta_wa_app_secret="")
    from app.routers.whatsapp import _verify_meta_signature

    with pytest.raises(HTTPException) as exc_info:
        _verify_meta_signature(b'{"x":1}', signature_header="")
    assert exc_info.value.status_code == 503


def test_verify_meta_signature_prod_valid_signature(monkeypatch):
    import hashlib
    import hmac

    secret = "abcd1234"
    body = b'{"hello":"world"}'
    expected_sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    _patch_settings(monkeypatch, environment="production", meta_wa_app_secret=secret)
    from app.routers.whatsapp import _verify_meta_signature

    # Should not raise.
    _verify_meta_signature(body, signature_header=expected_sig)


def test_verify_meta_signature_prod_invalid_signature_401(monkeypatch):
    secret = "abcd1234"
    _patch_settings(monkeypatch, environment="production", meta_wa_app_secret=secret)
    from app.routers.whatsapp import _verify_meta_signature

    with pytest.raises(HTTPException) as exc_info:
        _verify_meta_signature(b'{"x":1}', signature_header="sha256=deadbeef")
    assert exc_info.value.status_code == 401


# ── _verify_chat_secret integration ───────────────────────────────────────────


def test_verify_chat_secret_dev_bypass(monkeypatch):
    _patch_settings(monkeypatch, environment="development", voxora_chat_secret="")
    from app.routers.chat import _verify_chat_secret

    # Should not raise — dev bypass even with missing client header.
    _verify_chat_secret("")


def test_verify_chat_secret_prod_missing_secret_503(monkeypatch):
    _patch_settings(monkeypatch, environment="production", voxora_chat_secret="")
    from app.routers.chat import _verify_chat_secret

    with pytest.raises(HTTPException) as exc_info:
        _verify_chat_secret("anything")
    assert exc_info.value.status_code == 503


def test_verify_chat_secret_prod_valid(monkeypatch):
    _patch_settings(monkeypatch, environment="production", voxora_chat_secret="known-secret")
    from app.routers.chat import _verify_chat_secret

    # Should not raise.
    _verify_chat_secret("known-secret")


def test_verify_chat_secret_prod_invalid_401(monkeypatch):
    _patch_settings(monkeypatch, environment="production", voxora_chat_secret="known-secret")
    from app.routers.chat import _verify_chat_secret

    with pytest.raises(HTTPException) as exc_info:
        _verify_chat_secret("wrong-secret")
    assert exc_info.value.status_code == 401
