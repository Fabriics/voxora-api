"""
Tests for Fix C10 — production startup secret validation.

Behaviour guarded:
  - In development/staging: missing secrets do NOT block startup.
  - In production: any missing required secret raises RuntimeError before
    side-effects (DB pool init, Redis init).
"""

from __future__ import annotations

import pytest


def _make_stub_settings(environment: str, **overrides):
    """Build a settings stub with all required secrets populated by default,
    overridable via kwargs."""
    base = {
        "meta_wa_app_secret": "x" * 16,
        "retell_webhook_secret": "x" * 16,
        "voxora_chat_secret": "x" * 16,
        "voxora_admin_secret": "x" * 16,
        "anthropic_api_key": "sk-ant-test",
        "database_url": "postgresql+asyncpg://u:p@h/db",
        "redis_url": "redis://localhost:6379",
    }
    base.update(overrides)

    class _Stub:
        pass

    s = _Stub()
    s.environment = environment
    for k, v in base.items():
        setattr(s, k, v)
    s.is_production = environment == "production"
    return s


def _patch_main_settings(monkeypatch, stub):
    import app.main as main_module

    monkeypatch.setattr(main_module, "settings", stub)


def test_dev_missing_secret_does_not_raise(monkeypatch):
    from app.main import _validate_production_secrets

    stub = _make_stub_settings("development", meta_wa_app_secret="")
    _patch_main_settings(monkeypatch, stub)

    # Should not raise.
    _validate_production_secrets()


def test_staging_missing_secret_does_not_raise(monkeypatch):
    from app.main import _validate_production_secrets

    stub = _make_stub_settings("staging", retell_webhook_secret="", voxora_chat_secret="")
    _patch_main_settings(monkeypatch, stub)

    _validate_production_secrets()


def test_production_all_secrets_present_passes(monkeypatch):
    from app.main import _validate_production_secrets

    stub = _make_stub_settings("production")
    _patch_main_settings(monkeypatch, stub)

    _validate_production_secrets()  # no raise


def test_production_missing_meta_secret_raises(monkeypatch):
    from app.main import _validate_production_secrets

    stub = _make_stub_settings("production", meta_wa_app_secret="")
    _patch_main_settings(monkeypatch, stub)

    with pytest.raises(RuntimeError) as exc_info:
        _validate_production_secrets()
    assert "meta_wa_app_secret" in str(exc_info.value)


def test_production_missing_anthropic_key_raises(monkeypatch):
    from app.main import _validate_production_secrets

    stub = _make_stub_settings("production", anthropic_api_key="")
    _patch_main_settings(monkeypatch, stub)

    with pytest.raises(RuntimeError) as exc_info:
        _validate_production_secrets()
    assert "anthropic_api_key" in str(exc_info.value)


def test_production_lists_all_missing_secrets(monkeypatch):
    """Operator-friendly: a single error must list ALL missing keys."""
    from app.main import _validate_production_secrets

    stub = _make_stub_settings(
        "production",
        meta_wa_app_secret="",
        retell_webhook_secret="",
        voxora_chat_secret="",
    )
    _patch_main_settings(monkeypatch, stub)

    with pytest.raises(RuntimeError) as exc_info:
        _validate_production_secrets()
    msg = str(exc_info.value)
    for key in ("meta_wa_app_secret", "retell_webhook_secret", "voxora_chat_secret"):
        assert key in msg, f"expected {key} in error message, got: {msg}"
