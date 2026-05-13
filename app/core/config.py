"""
Application settings.

In production: secrets are loaded from Azure Key Vault via Managed Identity.
In development: values are read from .env file.

Reference:
- Pydantic Settings: https://docs.pydantic.dev/latest/concepts/pydantic_settings/
- DefaultAzureCredential: https://learn.microsoft.com/en-us/python/api/azure-identity/azure.identity.defaultazurecredential
"""

from __future__ import annotations

import functools
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    All application configuration.

    Values marked 'Key Vault' in comments are loaded from Azure Key Vault
    at startup in production. In development they come from .env.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Environment ──────────────────────────────────────────────────────────
    environment: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    debug: bool = False

    # ── Azure Key Vault ───────────────────────────────────────────────────────
    # Only needed in production. In development, secrets come directly from .env.
    key_vault_url: str = ""  # e.g. "https://voxora-kv.vault.azure.net/"

    # ── Database (Key Vault: "database-url") ──────────────────────────────────
    # Format: postgresql+asyncpg://user:password@host:port/dbname
    # In production: connect via PgBouncer port 6432 (transaction mode)
    database_url: str = Field(
        default="postgresql+asyncpg://voxora:voxora_dev@localhost:5432/voxora_dev"
    )
    database_pool_size: int = 10
    database_max_overflow: int = 20
    database_pool_timeout: int = 30  # seconds

    # ── Redis (Key Vault: "redis-url") ────────────────────────────────────────
    # Production: Upstash TLS URL (rediss://...)
    # Development: local Redis (redis://localhost:6379)
    redis_url: str = "redis://localhost:6379"

    # ── Retell AI (Key Vault: "retell-webhook-secret") ────────────────────────
    # Used to verify HMAC-SHA256 signature on inbound Retell webhooks.
    # Reference: https://docs.retellai.com/features/webhook-security
    retell_webhook_secret: str = ""
    test_to_number: str = ""  # used for web test calls without a real phone number

    # ── Meta WhatsApp Cloud API ────────────────────────────────────────────────
    # I token per tenant sono in Key Vault: wa-token-{slug}
    meta_wa_app_secret: str = ""  # App Secret per verifica firma webhook
    meta_wa_verify_token: str = ""  # Token verifica webhook (scegli una stringa random)
    # Fallback dev: credenziali singolo numero (se Key Vault non configurato)
    meta_wa_phone_number_id: str = ""
    meta_wa_access_token: str = ""
    meta_wa_waba_id: str = ""

    # ── Twilio / Cal.com (REMOVED 2026-05-04, F1) ─────────────────────────────
    # Twilio replaced by Meta WhatsApp Cloud API (services/meta_whatsapp.py).
    # Cal.com replaced by internal scheduler (migration 011, services/scheduler.py).
    # Old env vars TWILIO_*, CAL_* are now ignored (extra="ignore" in model_config).

    # ── API base URL ──────────────────────────────────────────────────────────
    api_base_url: str = "http://localhost:8000"  # Override in production con URL Azure

    # ── Voxora secrets ────────────────────────────────────────────────────────
    # Chat secret (Key Vault: "voxora-chat-secret"): autentica chat widget e WhatsApp adapter.
    voxora_chat_secret: str = ""
    # Admin secret (Key Vault: "voxora-admin-secret"): autentica endpoint admin interni.
    # DEVE essere diverso da voxora_chat_secret — il chat secret è esposto nel widget JS.
    voxora_admin_secret: str = ""

    # ── Anthropic (Key Vault: "anthropic-api-key") ───────────────────────────
    # Usato da chat.py e whatsapp.py per il motore conversazionale Claude
    anthropic_api_key: str = ""
    chat_model: str = "claude-sonnet-4-6"  # Override via env var CHAT_MODEL

    # ── Google Calendar OAuth (Key Vault: opzionale) ──────────────────────────
    # Necessario solo se i clienti vogliono sync con Google Calendar
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""
    google_oauth_redirect_uri: str = ""  # es. https://api.voxora.ai/v1/admin/google-callback

    # ── Microsoft / Outlook Calendar OAuth (Key Vault: opzionale) ────────────
    # Necessario solo se i clienti vogliono sync con Outlook / Microsoft 365
    # App registration: https://portal.azure.com → App registrations
    microsoft_oauth_client_id: str = ""
    microsoft_oauth_client_secret: str = ""
    microsoft_oauth_redirect_uri: str = ""  # es. https://api.voxora.ai/v1/admin/microsoft-callback
    # Scopes richiesti: Calendars.ReadWrite offline_access
    microsoft_oauth_scopes: str = "https://graph.microsoft.com/Calendars.ReadWrite offline_access"

    # ── Sentry ────────────────────────────────────────────────────────────────
    sentry_dsn: str = ""
    sentry_traces_sample_rate: float = 0.1  # 10% of requests in production

    # ── API ───────────────────────────────────────────────────────────────────
    api_host: str = "0.0.0.0"  # noqa: S104 — bound by container/proxy in production
    api_port: int = 8000
    # Allowed origins for CORS (chat widget)
    cors_origins: list[str] = [
        "http://localhost:3000",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "http://[::1]:8080",
    ]  # widget chat origin in dev

    # ── Tenant cache ──────────────────────────────────────────────────────────
    tenant_cache_ttl_seconds: int = 60

    # ── Idempotency ───────────────────────────────────────────────────────────
    idempotency_ttl_seconds: int = 86400  # 24 hours

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        if not v.startswith("postgresql"):
            raise ValueError("DATABASE_URL must be a PostgreSQL URL")
        return v

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def is_development(self) -> bool:
        return self.environment == "development"


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    Return cached Settings instance.
    Called once at startup; subsequent calls return the cached object.
    Use get_settings.cache_clear() in tests to reset.
    """
    return Settings()


# Module-level singleton for convenience imports
# Usage: from app.core.config import settings
settings = get_settings()
