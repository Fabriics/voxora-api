"""
Structured logging with automatic PII redaction.

All log output is JSON in production, human-readable in development.

PII fields never logged (auto-redacted):
- phone numbers (E.164 and Italian formats)
- patient names
- email addresses
- Authorization headers
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

import structlog

# ── PII redaction ─────────────────────────────────────────────────────────────

_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\+?39\d{8,10}"), "[PHONE_REDACTED]"),
    (re.compile(r"\+\d{10,15}"), "[PHONE_REDACTED]"),
    (re.compile(r"\b\d{3}[-.\s]?\d{3,4}[-.\s]?\d{4}\b"), "[PHONE_REDACTED]"),
    (re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"), "[EMAIL_REDACTED]"),
]

_SENSITIVE_FIELDS: frozenset[str] = frozenset(
    {
        "password",
        "token",
        "secret",
        "authorization",
        "x-retell-signature",
        "x-cal-signature-256",
        "x-twilio-signature",
        "patient_name",
        "patient_phone",
        "cal_api_key",
        "twilio_auth_token",
        "database_url",
        "redis_url",
    }
)


def _redact_pii(value: Any) -> Any:
    if isinstance(value, str):
        for pattern, replacement in _PII_PATTERNS:
            value = pattern.sub(replacement, value)
        return value
    if isinstance(value, dict):
        return {
            k: "[REDACTED]" if k.lower() in _SENSITIVE_FIELDS else _redact_pii(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_pii(item) for item in value]
    return value


def pii_redaction_processor(logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    return {k: _redact_pii(v) for k, v in event_dict.items()}


# ── Setup ─────────────────────────────────────────────────────────────────────


def configure_logging(environment: str = "development", log_level: str = "INFO") -> None:
    log_level_int = getattr(logging, log_level.upper(), logging.INFO)

    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        # NOTE: add_logger_name removed — incompatible with PrintLoggerFactory
        structlog.processors.TimeStamper(fmt="iso"),
        pii_redaction_processor,
        structlog.processors.StackInfoRenderer(),
    ]

    if environment == "production":
        processors = shared_processors + [
            structlog.processors.dict_tracebacks,
            structlog.processors.JSONRenderer(),
        ]
    else:
        processors = shared_processors + [
            structlog.dev.ConsoleRenderer(colors=True),
        ]

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(log_level_int),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(sys.stdout),
        cache_logger_on_first_use=True,
    )

    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=log_level_int)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)  # type: ignore[no-any-return]


# ── Context management ────────────────────────────────────────────────────────


def bind_request_context(
    correlation_id: str,
    tenant_id: str | None = None,
    channel: str | None = None,
) -> None:
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(
        correlation_id=correlation_id,
        **({"tenant_id": str(tenant_id)} if tenant_id else {}),
        **({"channel": channel} if channel else {}),
    )
