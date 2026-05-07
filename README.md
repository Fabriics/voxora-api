# Voxora API

AI Receptionist platform — multi-tenant voice & chat automation for Italian SMBs.

**Stack:** Python 3.12 · FastAPI · PostgreSQL 16 · Azure Container Apps · Key Vault · Upstash Redis  
**Region:** Azure Italy North (Milan) — GDPR data residency guaranteed  
**Voice:** Retell AI · **Chat:** Voiceflow (v1) → custom widget (v2)  
**Booking:** Cal.com v2 API

---

## Documentation

| Document | Description |
|---|---|
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | Full system architecture, component decisions, data flow |
| [ADR-001](docs/adr/ADR-001-cloud-provider.md) | Cloud provider selection (Azure vs GCP vs Fly) |
| [ADR-002](docs/adr/ADR-002-compute.md) | Compute: Container Apps vs App Service vs AKS |
| [ADR-003](docs/adr/ADR-003-database.md) | Database: PostgreSQL Flexible Server + RLS |
| [ADR-004](docs/adr/ADR-004-queue.md) | Queue: Upstash Redis vs Azure Redis vs Service Bus |
| [ADR-005](docs/adr/ADR-005-secrets.md) | Secrets: Key Vault + Managed Identity |
| [ADR-006](docs/adr/ADR-006-api-gateway.md) | API Gateway: Cloudflare (v1) → APIM (v2) |
| [API.md](docs/api/API.md) | REST API reference — all endpoints, payloads, responses |
| [SECURITY.md](docs/SECURITY.md) | Threat model, defense layers, GDPR compliance |
| [RUNBOOK.md](docs/RUNBOOK.md) | Incident response, common issues, rollback procedures |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development setup, coding standards, PR process |

---

## Quickstart (local)

### Prerequisites

- Docker + Docker Compose
- Python 3.12+ with [uv](https://docs.astral.sh/uv/)
- [Azure CLI](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli) (for deploy)

```bash
# 1. Clone and enter
git clone https://github.com/your-org/voxora-api
cd voxora-api

# 2. Install dependencies
uv sync

# 3. Start local services (postgres + redis)
docker compose up -d

# 4. Copy env template
cp .env.example .env
# Edit .env with your local values

# 5. Run migrations
uv run alembic upgrade head

# 6. Start API
uv run uvicorn app.main:app --reload --port 8000

# 7. Start worker (separate terminal)
uv run python -m app.workers.registry
```

API docs: http://localhost:8000/docs  
Health check: http://localhost:8000/health

---

## Project Structure

```
voxora-api/
│
├── app/
│   ├── main.py                 # FastAPI app, lifespan, middleware
│   ├── core/
│   │   ├── config.py           # Settings (Pydantic BaseSettings → Key Vault)
│   │   ├── security.py         # HMAC verification, token utils
│   │   ├── logging.py          # Structured logging with PII redaction
│   │   └── dependencies.py     # Tenant resolver, DB session, auth
│   │
│   ├── routers/
│   │   ├── retell.py           # POST /v1/retell/tool — voice tool calls
│   │   ├── webhooks.py         # POST /v1/webhook/{cal,twilio,retell-event}
│   │   ├── admin.py            # Tenant CRUD (Entra ID protected)
│   │   └── health.py           # GET /health, /ready, /metrics
│   │
│   ├── models/                 # SQLAlchemy 2.0 ORM
│   │   ├── base.py             # Base model, TimestampMixin, TenantMixin
│   │   ├── tenant.py           # Client, Service, Location
│   │   ├── booking.py          # Booking, Reservation
│   │   ├── outbox.py           # Transactional outbox for messages
│   │   └── audit.py            # AuditLog for GDPR compliance
│   │
│   ├── services/
│   │   ├── tenant.py           # Tenant resolver + in-process cache
│   │   ├── cal.py              # Cal.com v2 async client
│   │   ├── twilio.py           # WhatsApp + SMS client
│   │   └── notifications.py    # Message dispatcher (WA/SMS/email)
│   │
│   └── workers/
│       ├── registry.py         # arq WorkerSettings + CronJobs
│       ├── reminder.py         # Scenario E: reminder dispatch
│       ├── auto_cancel.py      # Scenario H: auto-cancel no-confirm
│       ├── feedback.py         # Scenario I: feedback dispatch
│       └── cleanup.py          # Scenario Z: idempotency key cleanup
│
├── migrations/                 # Alembic
│   ├── env.py
│   └── versions/
│
├── tests/
│   ├── unit/                   # Fast, no external deps
│   ├── integration/            # Requires local docker-compose
│   └── conftest.py             # Fixtures: test DB, mock tenant
│
├── infra/                      # Terraform (OpenTofu)
│   ├── main.tf
│   ├── variables.tf
│   ├── outputs.tf
│   ├── modules/
│   │   ├── container_apps/
│   │   ├── postgres/
│   │   ├── keyvault/
│   │   └── networking/
│   └── environments/
│       ├── dev.tfvars
│       └── prod.tfvars
│
├── .github/workflows/
│   ├── ci.yml                  # test + lint + type-check on every PR
│   └── deploy.yml              # build → ACR → ACA deploy on main merge
│
├── docs/                       # All documentation (see table above)
├── docker-compose.yml          # Local: postgres 16 + redis
├── Dockerfile                  # Multi-stage: builder + runtime
├── pyproject.toml              # uv + ruff + mypy + pytest config
└── .env.example                # Template (no secrets, safe to commit)
```

---

## Environment Variables

All production secrets live in Azure Key Vault. Local development uses `.env`.  
See [.env.example](.env.example) for the full list.

| Variable | Source (prod) | Description |
|---|---|---|
| `DATABASE_URL` | Key Vault | PostgreSQL connection string |
| `REDIS_URL` | Key Vault | Upstash Redis TLS URL |
| `RETELL_WEBHOOK_SECRET` | Key Vault | HMAC secret for Retell webhooks |
| `TWILIO_ACCOUNT_SID` | Key Vault | Twilio account SID |
| `TWILIO_AUTH_TOKEN` | Key Vault | Twilio auth token |
| `CAL_API_KEY_DEFAULT` | Key Vault | Default Cal.com key (overridden per tenant) |
| `ENVIRONMENT` | App Setting | `development` / `staging` / `production` |
| `LOG_LEVEL` | App Setting | `DEBUG` / `INFO` / `WARNING` |

Per-tenant secrets follow the naming convention: `cal-key-{tenant-slug}`, `webhook-secret-{tenant-slug}`.

---

## Key Design Decisions

- **Multi-tenancy key:** `to_number` (E.164 phone number called) — identifies tenant on every inbound request
- **No secrets in Voiceflow/Retell:** all API keys remain in Key Vault, called only from backend
- **Idempotency:** every booking operation carries an `idempotency_key` stored in Redis with 24h TTL
- **Row-Level Security:** PostgreSQL RLS enforced at DB level — tenant isolation survives application bugs
- **Webhook verification:** HMAC-SHA256 + timestamp ±5min + replay protection on all inbound webhooks

---

## License

Proprietary — Voxora S.r.l. All rights reserved.
