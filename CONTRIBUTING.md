# Contributing to Voxora API

## Development Setup

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/getting-started/installation/) — fast Python package manager
- Docker + Docker Compose — for local PostgreSQL and Redis
- [Azure CLI](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli) — for deployment

### First-time setup

```bash
# Clone
git clone https://github.com/your-org/voxora-api && cd voxora-api

# Install dependencies (including dev)
uv sync

# Start local services
docker compose up -d

# Copy environment template
cp .env.example .env
# Fill in .env with local values (no real secrets needed for most tests)

# Run migrations
uv run alembic upgrade head

# Verify everything works
uv run pytest tests/unit/  # fast, no DB needed
uv run pytest              # full suite including integration
```

### Running locally

```bash
# API server (hot reload)
uv run uvicorn app.main:app --reload --port 8000

# Worker (separate terminal)
uv run python -m app.workers.registry

# API docs (development only)
open http://localhost:8000/docs
```

---

## Coding Standards

### Python style

- **Formatter:** `ruff format` — run before every commit
- **Linter:** `ruff check` — zero warnings allowed on main
- **Type checker:** `mypy` — strict mode, all functions must be typed
- **Python version:** 3.12+ features welcome (match statements, `X | Y` union syntax, etc.)

```bash
# Run all checks
uv run ruff check app/ tests/
uv run ruff format app/ tests/
uv run mypy app/
```

### Async everywhere

All I/O must be `async`. Never use blocking calls in async functions:

```python
# WRONG — blocks the event loop
import time
time.sleep(1)

# CORRECT
import asyncio
await asyncio.sleep(1)

# WRONG — blocking HTTP
import requests
requests.get("https://api.cal.com/v2/slots")

# CORRECT — async HTTP
import httpx
async with httpx.AsyncClient() as client:
    await client.get("https://api.cal.com/v2/slots")
```

### Logging

Always use structured logging. Never use `print()` or `logging.info()` directly:

```python
from app.core.logging import get_logger
logger = get_logger(__name__)

# CORRECT — structured, searchable, PII-safe
logger.info("booking_created", booking_id=str(booking.id), tenant_id=str(tenant.id))

# WRONG — unstructured, may leak PII
print(f"Booking created for {patient_name}")
logger.info(f"Created booking {booking_id}")
```

### Error handling in tool handlers

Tool handlers must NEVER propagate exceptions to Retell. Always return a friendly Italian message:

```python
# CORRECT
try:
    result = await some_operation()
    return RetellToolResponse(result=format(result))
except SomeSpecificError as e:
    logger.error("operation_failed", error=str(e))
    return RetellToolResponse(result="Mi dispiace, si è verificato un problema.")

# WRONG — caller hears silence/error instead of a friendly message
result = await some_operation()  # may raise, propagates as 500
```

### Database access

Always use `get_session(tenant_id=...)` for tenant-scoped data:

```python
# CORRECT — RLS activated, tenant isolation guaranteed
async with get_session(tenant_id=tenant.id) as session:
    result = await session.execute(select(Booking).where(Booking.id == booking_id))

# WRONG — bypasses RLS (only use for cross-tenant operations like tenant lookup)
async with get_session() as session:
    result = await session.execute(select(Booking).where(Booking.id == booking_id))
```

---

## Testing Standards

### Test categories

- **Unit tests** (`tests/unit/`): no external dependencies. Run in <5 seconds. No DB, no HTTP.
- **Integration tests** (`tests/integration/`): real FastAPI app, mocked external services (Cal.com, Twilio). Require local docker-compose.

### Coverage requirement

Minimum 80% coverage enforced by CI. New features must include tests.

### Test naming

```python
class TestFeatureName:
    def test_action_when_condition_then_expected(self):
        ...
    # Example:
    def test_reserve_slot_when_slot_taken_returns_friendly_message(self):
        ...
```

### What to test

Every new endpoint or service function needs at minimum:
1. Happy path test
2. Missing/invalid input test
3. External service failure test (mock the failure, verify graceful response)

---

## Pull Request Process

### Branch naming

```
feature/short-description
fix/issue-description
docs/what-changed
refactor/what-changed
```

### Commit messages

Follow [Conventional Commits](https://www.conventionalcommits.org/):

```
feat(retell): add waitlist tool handler
fix(cal): convert slot times to UTC before reserve call
docs(security): add GDPR retention policy section
test(webhooks): add Cal.com BOOKING_RESCHEDULED test
refactor(tenant): extract cache invalidation to separate function
```

### PR checklist

- [ ] `uv run ruff check app/ tests/` passes with zero warnings
- [ ] `uv run mypy app/` passes with zero errors
- [ ] `uv run pytest` passes with ≥80% coverage
- [ ] Documentation updated (ARCHITECTURE.md if design changed, API.md if endpoints changed)
- [ ] No secrets in code (verified with `git diff --check`)

### Review process

All PRs require one approval before merge. Reviewer checklist:
- Security: any new input is validated, any new secret is in Key Vault
- Multi-tenancy: any new DB query uses `get_session(tenant_id=...)`
- Logging: no PII in log statements
- Error handling: external calls wrapped in try/except with graceful fallback

---

## Adding a New Tenant

```bash
# Via admin API (when implemented in v1.1)
curl -X POST https://api.voxora.ai/v1/admin/tenants \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -d '{
    "name": "Studio Medico Rossi",
    "slug": "studio-rossi",
    "to_number": "+390612345678",
    "timezone": "Europe/Rome",
    "services": [
      {
        "name": "Visita Generica",
        "slug": "visita-generica",
        "cal_event_type_id": 12345,
        "duration_min": 30
      }
    ]
  }'

# Add Cal.com API key to Key Vault
az keyvault secret set \
  --vault-name voxora-prod-kv \
  --name "cal-key-studio-rossi" \
  --value "cal_live_xxxx"
```

## Adding a New Tool (Retell)

1. Add the handler function in `app/routers/retell.py`
2. Add a `case "new_tool_name":` to the `_dispatch()` match statement
3. Add corresponding Cal.com / service call if needed
4. Write tests in `tests/unit/test_retell.py`
5. Update `docs/api/API.md` with the new tool's arguments
6. Register the tool in the Retell dashboard with the same `name`
