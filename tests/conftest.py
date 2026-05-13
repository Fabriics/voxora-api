"""
Pytest configuration and shared fixtures.

Unit tests (tests/unit/): mock external dependencies (DB, WhatsApp, auth).
Integration tests (tests/integration/): real FastAPI app, external services mocked.

No test hits real external APIs.
"""

from __future__ import annotations

import types
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.tenant import Base, Client, Service

# ── Settings override ─────────────────────────────────────────────────────────
# Must run before any app module is imported.
# Use os.environ[] (not setdefault) to force-override any values already
# set by the .env file, which pydantic-settings loads automatically.


@pytest.fixture(scope="session", autouse=True)
def override_settings():
    import os

    os.environ["ENVIRONMENT"] = "development"
    os.environ["DATABASE_URL"] = (
        "postgresql+asyncpg://voxora:voxora_test@localhost:5432/voxora_test"
    )
    os.environ["REDIS_URL"] = "redis://localhost:6379"
    os.environ["RETELL_WEBHOOK_SECRET"] = "test_secret_abc123"
    os.environ["VOXORA_ADMIN_SECRET"] = "test-admin-secret-e2e"
    os.environ["VOXORA_CHAT_SECRET"] = "test-chat-secret-e2e"
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ── FastAPI app + client ──────────────────────────────────────────────────────


@pytest.fixture
def app():
    from app.main import create_app

    return create_app()


@pytest_asyncio.fixture
async def async_client(app) -> AsyncGenerator[AsyncClient, None]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


# ── Retell auth bypass (CRITICAL for unit tests) ──────────────────────────────
# FastAPI dependency_overrides replaces verify_retell_webhook with a no-op.
# This is the idiomatic FastAPI way to bypass auth in unit tests.
# Without this, every test that calls /v1/retell/tool gets a 401 because
# the HMAC secret in .env doesn't match the test secret.


@pytest.fixture
def bypass_retell_auth(app):
    """Override the Retell HMAC verification dependency to a no-op."""
    from app.routers.retell import verify_retell_webhook

    app.dependency_overrides[verify_retell_webhook] = lambda: None
    yield
    app.dependency_overrides.clear()


# ── DB session mock ───────────────────────────────────────────────────────────


@pytest.fixture
def mock_db_session(monkeypatch):
    """
    Mock get_session as an async context manager.
    Use in tests that call handlers which read/write to DB.
    """
    import app.db as db_module

    @asynccontextmanager
    async def _mock(*args, **kwargs):
        session = AsyncMock()
        session.add = MagicMock()
        session.execute = AsyncMock(
            return_value=MagicMock(
                scalar_one_or_none=MagicMock(return_value=None),
                first=MagicMock(return_value=None),
            )
        )
        yield session

    monkeypatch.setattr(db_module, "get_session", _mock)
    import app.routers.retell as retell_module

    monkeypatch.setattr(retell_module, "get_session", _mock)
    import app.routers.webhooks as webhooks_module

    monkeypatch.setattr(webhooks_module, "get_session", _mock)


# ── Tenant resolver mock ──────────────────────────────────────────────────────


@pytest.fixture
def mock_tenant_resolver(monkeypatch):
    """Return a test tenant with one active service for all retell handler tests."""
    import app.routers.retell as retell_module
    import app.services.tenant as tenant_module
    from app.services.tenant import TenantWithServices

    mock_service = types.SimpleNamespace(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        name="Visita Demo",
        slug="visita-demo",
        duration_min=35,
        is_active=True,
        tenant_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
    )

    resolved = TenantWithServices(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        name="Studio Test",
        slug="studio-test",
        to_number="+393383085837",
        timezone="Europe/Rome",
        owner_phone=None,
        business_type="medico",
        agent_instructions=None,
        opening_hours=None,
        sip_trunk_uri=None,
        feature_waitlist=False,
        feature_owner_approval=False,
        feature_reminders=True,
        owner_approval_timeout_hours=2,
        services=[mock_service],
    )
    monkeypatch.setattr(tenant_module, "get_tenant", AsyncMock(return_value=resolved))
    monkeypatch.setattr(retell_module, "get_tenant", AsyncMock(return_value=resolved))
    return resolved


# mock_cal_client and mock_twilio removed (F1 2026-05-04) — Cal.com and Twilio
# decommissioned. Their service modules no longer exist; mocks would ImportError.


# ── Worker enqueue mock ───────────────────────────────────────────────────────


@pytest.fixture
def mock_enqueue(monkeypatch):
    import app.workers.registry as registry_module

    mock = AsyncMock()
    monkeypatch.setattr(registry_module, "enqueue_job", mock)
    import app.routers.webhooks as webhooks_module

    monkeypatch.setattr(webhooks_module, "enqueue_job", mock)
    return mock


# ── Integration DB fixtures ───────────────────────────────────────────────────


@pytest.fixture(scope="session")
def engine():
    from app.core.config import settings

    return create_async_engine(settings.database_url, echo=False)


@pytest_asyncio.fixture(scope="session")
async def create_tables(engine):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def db_session(engine, create_tables) -> AsyncGenerator[AsyncSession, None]:
    async with engine.connect() as conn:
        await conn.begin()
        factory = async_sessionmaker(bind=conn, expire_on_commit=False, autoflush=False)
        async with factory() as session:
            yield session
        await conn.rollback()


@pytest_asyncio.fixture
async def test_tenant(db_session: AsyncSession) -> Client:
    tenant = Client(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        name="Studio Test",
        slug="studio-test",
        to_number="+393383085837",
        timezone="Europe/Rome",
        is_active=True,
        business_type="medico",
        feature_reminders=True,
        feature_owner_approval=False,
        feature_waitlist=False,
        owner_approval_timeout_hours=2,
    )
    db_session.add(tenant)
    await db_session.flush()
    return tenant


@pytest_asyncio.fixture
async def test_service(db_session: AsyncSession, test_tenant: Client) -> Service:
    service = Service(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        tenant_id=test_tenant.id,
        name="Visita Demo",
        slug="visita-demo",
        duration_min=35,
        is_active=True,
    )
    db_session.add(service)
    await db_session.flush()
    return service
