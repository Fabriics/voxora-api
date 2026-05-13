"""
Voxora API — FastAPI application entry point.

This module defines the application factory and lifespan.
It wires together all routers, middleware, and startup/shutdown logic.

Reference:
- FastAPI lifespan: https://fastapi.tiangolo.com/advanced/events/
- FastAPI middleware: https://fastapi.tiangolo.com/tutorial/middleware/
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import sentry_sdk
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.logging import bind_request_context, configure_logging, get_logger
from app.core.redis_client import close_redis, init_redis, rate_limit_check
from app.db import close_db, init_db
from app.routers import admin, chat, health, preview_chat, retell, webhooks, whatsapp

logger = get_logger(__name__)


# ── Lifespan ──────────────────────────────────────────────────────────────────

REQUIRED_PRODUCTION_SECRETS: tuple[str, ...] = (
    "meta_wa_app_secret",  # X-Hub-Signature-256 verification
    "retell_webhook_secret",  # X-Retell-Signature verification
    "voxora_chat_secret",  # chat widget auth
    "voxora_admin_secret",  # admin endpoints auth (separate from chat secret)
    "anthropic_api_key",  # Claude API
    "database_url",  # validated by pydantic but safety-net here
    "redis_url",  # rate-limit + idempotency
)


def _validate_production_secrets() -> None:
    """Fix C10: in production, refuse to start if any required secret is empty.

    The biggest operational risk pre-pilot was deploying with a missing env
    var: combined with the old fail-open webhook behaviour, that turned the
    service into an open relay. With Fix C1 individual endpoints fail closed,
    but the user-visible failure mode is still 503-per-request — at startup
    we'd rather refuse to come up at all.
    """
    if not settings.is_production:
        return
    missing = [
        name for name in REQUIRED_PRODUCTION_SECRETS if not (getattr(settings, name, "") or "")
    ]
    if missing:
        raise RuntimeError(
            "Production startup blocked — missing required secrets: "
            f"{missing}. Configure them via Azure Key Vault or env vars."
        )
    logger.info("startup_secrets_ok", count=len(REQUIRED_PRODUCTION_SECRETS))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Application lifespan handler.
    Code before yield: startup. Code after yield: shutdown.
    """
    # ── Startup ──────────────────────────────────────────────────────────────
    configure_logging(
        environment=settings.environment,
        log_level=settings.log_level,
    )
    logger.info("voxora_api_starting", environment=settings.environment)

    # Fix C10: validate required secrets before any side-effects (DB, Redis, …).
    _validate_production_secrets()

    # Initialize Sentry (no-op if DSN is empty)
    if settings.sentry_dsn:
        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            environment=settings.environment,
            traces_sample_rate=settings.sentry_traces_sample_rate,
            send_default_pii=False,
        )
        logger.info("sentry_initialized")

    # Initialize database connection pool
    await init_db()
    logger.info("database_pool_initialized")

    # Initialize Redis (used for rate limiting and idempotency)
    try:
        await init_redis()
        logger.info("redis_initialized")
    except Exception as exc:
        # Redis failure is non-fatal — rate limiting will fail-open
        logger.warning("redis_init_failed", error=str(exc))

    logger.info("voxora_api_ready", port=settings.api_port)

    yield  # Application runs here

    # ── Shutdown ──────────────────────────────────────────────────────────────
    logger.info("voxora_api_shutting_down")
    await close_redis()
    await close_db()
    logger.info("voxora_api_stopped")


# ── App factory ───────────────────────────────────────────────────────────────


def create_app() -> FastAPI:
    app = FastAPI(
        title="Voxora API",
        description="Multi-tenant AI Receptionist — voice & chat automation for Italian SMBs",
        version="1.0.0",
        # Only expose docs in non-production
        docs_url="/docs" if not settings.is_production else None,
        redoc_url="/redoc" if not settings.is_production else None,
        openapi_url="/openapi.json" if not settings.is_production else None,
        lifespan=lifespan,
    )

    # ── Middleware ────────────────────────────────────────────────────────────

    # CORS — Fix U: usa settings.cors_origins invece di "*" per
    # GDPR Art. 32 compliance (misure di sicurezza adeguate per dati sanitari).
    # Default localhost-only; in prod override via env VOXORA_CORS_ORIGINS.
    _cors_origins = settings.cors_origins if settings.cors_origins else []
    if not _cors_origins:
        logger.warning("cors_no_origins_configured — all cross-origin requests will be denied")
    else:
        logger.info("cors_configured", origins=_cors_origins, count=len(_cors_origins))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "X-Correlation-ID",
            "X-Voxora-Chat-Secret",
            "X-Voxora-Admin-Secret",
            "X-Retell-Signature",
        ],
    )

    # Rate limiting middleware — applied before business logic
    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next: Any) -> Response:
        """
        Sliding window rate limiter per tenant (to_number) and per IP.

        Limits:
        - Per to_number: 30 req/min — prevents abuse of a single tenant
        - Per IP: 100 req/min — general DDoS protection

        Only applied to /v1/ endpoints (not /health, /ready).
        Fails open if Redis is unavailable.
        """
        # Skip rate limiting for health/ready probes
        if not request.url.path.startswith("/v1/"):
            return await call_next(request)  # type: ignore[no-any-return]

        # Try to extract to_number from body (non-destructive read)
        to_number: str | None = None
        try:
            body = await request.body()
            if body:
                data = json.loads(body)
                to_number = data.get("call", {}).get("to_number")
        except Exception:  # noqa: S110 — body parse failure must not block rate limiting
            pass

        # Rate limit by to_number (tenant-level: 30 req/min)
        if to_number:
            rl_key = f"rl:tenant:{to_number}"
            allowed, count = await rate_limit_check(rl_key, max_requests=30, window_seconds=60)
            if not allowed:
                logger.warning(
                    "rate_limit_tenant_exceeded",
                    to_number=to_number[-4:],  # log only last 4 digits
                    count=count,
                    path=request.url.path,
                )
                return JSONResponse(
                    status_code=429,
                    content={
                        "ok": False,
                        "error": "rate_limit_exceeded",
                        "detail": "Troppe richieste. Riprovare tra un minuto.",
                    },
                    headers={"Retry-After": "60"},
                )

        # Rate limit by IP (general: 100 req/min)
        client_ip = request.client.host if request.client else "unknown"
        rl_key_ip = f"rl:ip:{client_ip}"
        allowed_ip, _ = await rate_limit_check(rl_key_ip, max_requests=100, window_seconds=60)
        if not allowed_ip:
            logger.warning(
                "rate_limit_ip_exceeded",
                ip=client_ip,
                path=request.url.path,
            )
            return JSONResponse(
                status_code=429,
                content={
                    "ok": False,
                    "error": "rate_limit_exceeded",
                    "detail": "Troppe richieste. Riprovare tra un minuto.",
                },
                headers={"Retry-After": "60"},
            )

        return await call_next(request)  # type: ignore[no-any-return]

    # Request ID + timing + structured log middleware
    @app.middleware("http")
    async def request_middleware(request: Request, call_next: Any) -> Response:
        # Generate or propagate correlation ID
        correlation_id = request.headers.get("X-Correlation-ID") or str(uuid.uuid4())

        # Bind to structlog context (all log lines in this request get these fields)
        bind_request_context(correlation_id=correlation_id)

        start = time.perf_counter()
        try:
            response: Response = await call_next(request)
        except Exception as exc:
            logger.error(
                "unhandled_exception",
                path=request.url.path,
                method=request.method,
                error=str(exc),
            )
            raise

        duration_ms = round((time.perf_counter() - start) * 1000, 1)

        logger.info(
            "request_completed",
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            duration_ms=duration_ms,
        )

        response.headers["X-Correlation-ID"] = correlation_id
        response.headers["X-Response-Time-Ms"] = str(duration_ms)
        return response

    # ── Exception handlers ────────────────────────────────────────────────────

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error("internal_server_error", error=repr(exc), path=str(request.url))
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": "internal_server_error",
                "detail": "An unexpected error occurred. The issue has been logged.",
            },
        )

    # ── Routers ───────────────────────────────────────────────────────────────

    app.include_router(health.router)
    app.include_router(retell.router, prefix="/v1")
    app.include_router(webhooks.router, prefix="/v1")
    app.include_router(admin.router, prefix="/v1")
    app.include_router(chat.router, prefix="/v1")
    app.include_router(whatsapp.router, prefix="/v1")
    app.include_router(preview_chat.router)  # già ha prefix interno /v1/public

    return app


# Module-level app instance (used by uvicorn)
app = create_app()
