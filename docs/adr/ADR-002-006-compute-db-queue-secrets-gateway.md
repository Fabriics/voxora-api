# ADR-002 — Compute: Azure Container Apps

**Date:** 2026-03-17 | **Status:** Accepted

## Decision: Azure Container Apps (Workload Profile Environment)

Not App Service, not AKS, not Azure Functions.

## Rationale

**vs App Service:** ACA has KEDA-native autoscaling on arbitrary metrics (queue depth, HTTP requests, custom). App Service scales only on CPU/memory — insufficient for scaling workers on Redis queue depth.

**vs AKS:** AKS requires cluster management, node pools, upgrade cycles. A team of 1–3 engineers should not operate Kubernetes. ACA gives 80% of AKS capabilities at 5% of the operational overhead.

**vs Azure Functions:** Functions have a 10-minute execution limit and are designed for short-lived handlers. Our Worker processes jobs that may take 30–60 seconds (retry sequences). Functions would require Durable Functions, which adds significant complexity.

## Key configuration decisions

- **API container:** `min_replicas=1` — eliminates cold start for voice latency. Cost: +€15/mo. Non-negotiable for Retell tool call latency budget.
- **Worker container:** `min_replicas=0` — scales to zero overnight and on weekends when no reminders fire. KEDA trigger: Redis list length > 5.
- **Environment type:** Workload Profile (not Consumption-only) — required for VNet integration. Must be set at environment creation; cannot be changed later.
- **Ingress:** External on API, Internal on Worker (worker never receives HTTP traffic directly).

## References
- [Azure Container Apps documentation](https://learn.microsoft.com/en-us/azure/container-apps/) (verified 2026-03-17)
- [KEDA scalers for Azure Container Apps](https://learn.microsoft.com/en-us/azure/container-apps/scale-app) (verified 2026-03-17)

---

# ADR-003 — Database: PostgreSQL 16 Flexible Server

**Date:** 2026-03-17 | **Status:** Accepted

## Decision: Azure Database for PostgreSQL Flexible Server 16

Not Cosmos DB, not Azure SQL, not Supabase.

## Rationale

**vs Cosmos DB:** Cosmos is optimized for globally-distributed key-value and document workloads. Our data is relational (bookings → services → tenants) with JOIN queries and transactional requirements. Cosmos would require denormalization that hurts maintainability. Cost is also 3–5x higher for our read/write pattern.

**vs Azure SQL:** PostgreSQL has native support for `pgvector` (critical for future semantic search on bookings), `pg_cron` for scheduled cleanup, and `JSONB` for flexible tenant config. SQL Server does not. Additionally, SQLAlchemy + asyncpg is the de-facto standard async stack for Python — better tooling than pyodbc/aiomssql.

**vs Supabase:** Supabase is a hosted PostgreSQL with an API layer on top. We don't need the Supabase API layer (we have our own FastAPI). Using raw Flexible Server gives us direct control over extensions, connection settings, and RLS policies without an intermediary.

## Key configuration decisions

- **PgBouncer:** enabled on port 6432, `pool_mode=transaction`. Allows 500+ application connections with only 60 server connections on B2ms. **Critical:** use port 6432 (not 5432) from application code, and use `NullPool` in SQLAlchemy (transaction mode is incompatible with server-side cursors and persistent connections).
- **Private endpoint:** DB is not reachable from internet. Only ACA VNet can connect. No firewall rules needed.
- **RLS:** enabled with `FORCE ROW LEVEL SECURITY` on all tenant tables. Application role (`voxora_app`) has RLS applied; admin role (`voxora_admin`) bypasses for migrations.
- **Extensions enabled:** `uuid-ossp`, `pgcrypto`, `pg_trgm` (fuzzy search), `pgvector` (future).

## References
- [Azure PostgreSQL Flexible Server docs](https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/) (verified 2026-03-17)
- [PgBouncer with Flexible Server](https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/concepts-pgbouncer) (verified 2026-03-17)
- [PostgreSQL RLS documentation](https://www.postgresql.org/docs/16/ddl-rowsecurity.html) (verified 2026-03-17)

---

# ADR-004 — Queue: Upstash Redis (Serverless)

**Date:** 2026-03-17 | **Status:** Accepted

## Decision: Upstash Redis (EU-West, Frankfurt) via REST/TLS

Not Azure Cache for Redis Standard, not Azure Service Bus.

## Rationale

**vs Azure Redis Standard C1 (€52/mo):** Upstash is serverless — €0 at idle, ~€0.2 per 100k commands. Italian SMB tenants have highly concentrated usage (09:00–18:00 Mon–Fri). Azure Redis Standard runs and charges 24/7 regardless of traffic. At 20 tenants with ~400k Redis commands/month, Upstash costs ~€0.80 vs €52 fixed. Break-even is at ~26 million commands/month — we will never hit that on the async job queue.

**vs Azure Service Bus:** Service Bus is appropriate for enterprise message broker patterns (dead-letter queues, sessions, topics/subscriptions). Our use case is simpler: a job queue with retry and scheduling. `arq` on Redis provides all required features (retry, defer, cron, idempotency) with a fraction of the operational surface.

**vs Azure Redis Basic C0 (€13/mo):** Basic has no SLA, no persistence, no replica. If it restarts, the job queue is lost — pending reminders silently disappear. Not acceptable for a booking system.

## Latency consideration

Upstash EU-West (Frankfurt) to Azure Italy North (Milan): ~10ms RTT. This is only relevant for job enqueue/dequeue operations — all asynchronous. The 10ms overhead is completely acceptable for worker jobs (reminder dispatch, auto-cancel, etc.) since they are non-blocking from the patient's perspective.

For the **tenant config cache** (hot path, synchronous): we use an **in-process Python dict** with 60s TTL as the primary cache, falling back to a Redis GET only on miss. This means Redis latency never appears on the critical path of a voice tool call.

## References
- [Upstash Redis pricing](https://upstash.com/pricing) (verified 2026-03-17)
- [arq documentation](https://arq-docs.helpmanual.io/) (verified 2026-03-17)
- [Azure Cache for Redis tiers](https://learn.microsoft.com/en-us/azure/azure-cache-for-redis/cache-overview#choosing-the-right-tier) (verified 2026-03-17)

---

# ADR-005 — Secrets: Azure Key Vault + Managed Identity

**Date:** 2026-03-17 | **Status:** Accepted

## Decision: Azure Key Vault (Standard) with System-Assigned Managed Identity

No environment variables for secrets in production. No .env files deployed. No secrets in GitHub Actions secrets for runtime values.

## Rationale

The alternative — environment variables in Container Apps settings — is common but has two problems: (1) secrets appear in the Azure portal UI and in ARM template exports, and (2) rotation requires a redeploy. Key Vault solves both.

Managed Identity eliminates the "secret to access secrets" problem. The Container App authenticates to Key Vault using its Azure AD identity — no credential required, no credential to rotate, no credential to leak.

## Implementation pattern

```python
# At application startup (lifespan), load secrets once:
from azure.identity import ManagedIdentityCredential, DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

# DefaultAzureCredential: uses Managed Identity in production,
# falls back to az login / env vars in local development.
# Reference: https://learn.microsoft.com/en-us/python/api/azure-identity/
credential = DefaultAzureCredential()
kv = SecretClient(vault_url=settings.KEY_VAULT_URL, credential=credential)

# Loaded once, cached in Settings object for application lifetime
DATABASE_URL = kv.get_secret("database-url").value
```

## Naming convention for secrets

```
database-url                    → PostgreSQL connection string
redis-url                       → Upstash Redis TLS URL
retell-webhook-secret           → HMAC secret for Retell inbound
twilio-account-sid              → Twilio
twilio-auth-token               → Twilio
cal-key-{tenant-slug}           → Per-tenant Cal.com API key
webhook-secret-{tenant-slug}    → Per-tenant webhook secret (future)
```

## References
- [Azure Key Vault with Container Apps](https://learn.microsoft.com/en-us/azure/container-apps/manage-secrets) (verified 2026-03-17)
- [DefaultAzureCredential reference](https://learn.microsoft.com/en-us/python/api/azure-identity/azure.identity.defaultazurecredential) (verified 2026-03-17)
- [Managed Identity overview](https://learn.microsoft.com/en-us/entra/identity/managed-identities-azure-resources/overview) (verified 2026-03-17)

---

# ADR-006 — API Gateway: Cloudflare (v1) → APIM (v2)

**Date:** 2026-03-17 | **Status:** Accepted

## Decision: Cloudflare Free Tier for v1. Azure API Management Consumption for v2.

## Rationale

Azure API Management Consumption adds **~50ms of gateway latency per request** ([source: Microsoft internal benchmarks, community reports on APIM Consumption cold path](https://learn.microsoft.com/en-us/azure/api-management/api-management-key-concepts)). For voice AI tool calls with a <200ms total budget, spending 50ms on the gateway is 25% of the entire budget. This is not acceptable in v1.

Cloudflare Free provides:
- L3/L4/L7 DDoS protection (same infrastructure as paid)
- WAF with OWASP Core Rule Set (free tier includes managed rules)
- Rate limiting: 100 rules free, sufficient for per-IP limiting
- Automatic TLS certificate management
- Zero latency overhead (anycast edge, cached at nearest PoP)
- Zero cost

APIM Consumption will be added when:
1. First enterprise client with policy requirement for API management layer, OR
2. Need for per-tenant rate limiting (not per-IP), OR  
3. Need for developer portal for third-party integrations

## References
- [Cloudflare WAF free tier](https://developers.cloudflare.com/waf/) (verified 2026-03-17)
- [APIM Consumption tier](https://learn.microsoft.com/en-us/azure/api-management/api-management-features) (verified 2026-03-17)
