"""
Database connection management.

Uses SQLAlchemy 2.0 async engine with asyncpg driver.
Connects via PgBouncer (transaction mode) in production.

IMPORTANT: NullPool is required when using PgBouncer in transaction mode.
Server-side cursors and persistent connections are incompatible with it.

References:
- SQLAlchemy async: https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html
- asyncpg: https://magicstack.github.io/asyncpg/current/
- PgBouncer transaction mode: https://www.pgbouncer.org/config.html#pool_mode
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# Module-level engine and session factory (initialized in lifespan)
_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


async def init_db() -> None:
    """
    Initialize the database connection pool.
    Called once at application startup.
    """
    global _engine, _session_factory

    # NullPool: required for PgBouncer transaction mode.
    # SQLAlchemy will not hold connections between requests.
    # Each query opens a connection from the PgBouncer pool and releases immediately.
    # Reference: https://docs.sqlalchemy.org/en/20/core/pooling.html#using-connection-pool-with-multiprocessing-or-os-fork
    pool_cls = NullPool if settings.is_production else None  # type: ignore[assignment]

    engine_kwargs: dict = {
        "echo": settings.is_development,  # log SQL in development
        "future": True,
    }
    if pool_cls is not None:
        engine_kwargs["poolclass"] = pool_cls
    else:
        # Local development: use connection pool for performance
        engine_kwargs.update(
            {
                "pool_size": settings.database_pool_size,
                "max_overflow": settings.database_max_overflow,
                "pool_timeout": settings.database_pool_timeout,
                "pool_pre_ping": True,  # verify connections before use
            }
        )

    _engine = create_async_engine(settings.database_url, **engine_kwargs)

    _session_factory = async_sessionmaker(
        _engine,
        class_=AsyncSession,
        expire_on_commit=False,  # prevent lazy loading after commit
        autoflush=False,  # explicit flush for predictable behavior
        autocommit=False,
    )

    logger.info("database_engine_created", url=settings.database_url[:30] + "...")


async def close_db() -> None:
    """Dispose the connection pool. Called at application shutdown."""
    global _engine
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        logger.info("database_pool_closed")


@asynccontextmanager
async def get_session(tenant_id: uuid.UUID | None = None) -> AsyncGenerator[AsyncSession, None]:
    """
    Async context manager for database sessions.

    If tenant_id is provided, sets the PostgreSQL session variable
    `app.tenant_id` which activates Row-Level Security policies.

    Usage:
        async with get_session(tenant_id=tenant.id) as session:
            result = await session.execute(select(Booking))

    RLS reference:
        https://www.postgresql.org/docs/16/ddl-rowsecurity.html
    """
    if _session_factory is None:
        raise RuntimeError("Database not initialized. Call init_db() first.")

    async with _session_factory() as session:
        if tenant_id is not None:
            # Activate Row-Level Security for this session.
            # SET LOCAL is transaction-scoped — cleared when transaction ends.
            # SET LOCAL does not support bind parameters in PostgreSQL —
            # the value must be interpolated directly into the SQL string.
            # The tenant_id is a UUID from our own DB, so interpolation is safe.
            await session.execute(text(f"SET LOCAL app.tenant_id = '{tenant_id}'"))

        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
