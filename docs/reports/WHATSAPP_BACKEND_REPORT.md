# WhatsApp Multi-Mode Backend — Implementation Report

**Date:** 2026-05-07  
**Baseline tests before work:** 83 passed  
**Tests after all FASI:** 157 passed, 0 failed  
**Coverage:** 37.5% (above the 25% project threshold)

---

## FASI Completed

### FASE 0 — Audit
Reviewed existing codebase. Identified:
- `meta_phone_number_id` already existed on `Client` (migration 012)
- `outbound_messages` table exists for reminder/feedback queue (separate from conversation log)
- `whatsapp.py` had a single-mode implementation using `to_number` lookup

### FASE 1 — DB Schema (migration 016)

**File:** `migrations/versions/016_whatsapp_multi_mode.py`

New columns added to `clients`:
| Column | Type | Default |
|---|---|---|
| `whatsapp_enabled` | BOOLEAN | false |
| `whatsapp_mode` | VARCHAR(20) | NULL |
| `whatsapp_owned_by` | VARCHAR(20) | NULL |
| `whatsapp_display_name` | VARCHAR(100) | NULL |
| `sofia_whatsapp_active` | BOOLEAN | true |
| `sofia_whatsapp_active_hours` | JSONB | NULL |
| `sofia_whatsapp_off_message` | TEXT | 'Buongiorno! La nostra assistente...' |
| `sofia_whatsapp_snooze_until` | TIMESTAMPTZ | NULL |

CHECK constraints on `whatsapp_mode` (`coexistence | owned_by_voxora`) and `whatsapp_owned_by` (`client | voxora`).  
UNIQUE partial index on `meta_phone_number_id` (where NOT NULL).

All 8 new ORM fields added to `app/models/tenant.py` → `Client` and to `app/services/tenant.py` → `TenantWithServices`.

### FASE 2 — Webhook Handler (whatsapp.py)

**Business logic branching:**

```
Incoming webhook
  └── lookup tenant by meta_phone_number_id (60s in-process cache)
        └── is_sofia_active_now()
              ├── active   → enqueue to arq (existing flow)
              └── inactive → check whatsapp_owned_by
                    ├── "voxora"  → send auto-reply (off_message or DEFAULT_OFF_MESSAGE)
                    └── "client"  → silent drop (client's own app handles it)
```

New helpers:
- `_lookup_tenant_by_wa_phone_id()` — in-process dict cache keyed by `phone_number_id`, 60s TTL
- `_invalidate_wa_phone_cache()` — called on connect/disconnect admin endpoints
- `_log_wa_message()` — fire-and-forget async write to `whatsapp_messages`; uses ON CONFLICT DO NOTHING for wamid dedup

`_send_whatsapp()` extended with `tenant_id` and `sent_by` params for outbound logging.

### FASE 3 — Admin Endpoints (admin.py)

Six WhatsApp management endpoints under `/v1/admin/tenants/{tenant_id}/whatsapp/`:

| Method | Path | Description |
|---|---|---|
| GET | `/status` | Current WhatsApp state + Sofia status |
| PATCH | `/sofia` | Toggle `sofia_whatsapp_active`, set schedule or off_message |
| POST | `/snooze` | Set `sofia_whatsapp_snooze_until` (1–10080 min) |
| DELETE | `/snooze` | Clear snooze |
| POST | `/connect` | Register `meta_phone_number_id`, set mode + owned_by |
| POST | `/disconnect` | Set `whatsapp_enabled=False` (keeps phone_number_id for reconnect) |

Status values returned by `_wa_current_status()`:
- `active` — Sofia on and no snooze
- `off_manual` — `sofia_whatsapp_active=False`
- `off_snooze` — snooze timestamp in the future
- `off_schedule` — outside active_hours window

### FASE 4 — Pydantic Schedule Validation

**File:** `app/schemas/whatsapp_schedule.py`

- `TimeWindow`: `start` / `end` (HH:MM), `next_day=False`. Validates end>start (same day) or end<start (cross-midnight with `next_day=True`).
- `_windows_overlap()`: handles cross-midnight expansion (+1440 min) for overlap detection.
- `WhatsAppActiveHours`: 7 optional day fields. Field validator rejects overlapping windows per day.

Validation wired into `PATCH /sofia` via `_WhatsAppSofiaUpdate._validate_active_hours()` → raises HTTP 422 on schema violation.

### FASE 5 — Conversation History

**Migration 017:** `whatsapp_messages` table (separate from `outbound_messages`).

Columns: `id`, `tenant_id`, `direction` (inbound|outbound), `from_number`, `to_number`, `body`, `sent_by` (patient|sofia|human), `meta_message_id`, `created_at`.

Indexes:
- `(tenant_id, created_at DESC)` composite — for pagination
- UNIQUE partial on `meta_message_id WHERE NOT NULL` — wamid dedup

Two admin read endpoints:

| Method | Path | Description |
|---|---|---|
| GET | `/conversations` | Grouped by patient phone, cursor paginated, optional `patient_phone` filter |
| GET | `/conversations/{patient_phone}` | Chronological message list (oldest first), limit 100 |

---

## Files Changed

### New files
| File | Purpose |
|---|---|
| `migrations/versions/016_whatsapp_multi_mode.py` | DB schema for multi-mode columns |
| `migrations/versions/017_whatsapp_messages_log.py` | Conversation log table |
| `app/schemas/__init__.py` | Package init |
| `app/schemas/whatsapp_schedule.py` | Pydantic active_hours validation |
| `app/services/sofia_schedule.py` | Schedule evaluation (is_sofia_active_now) |
| `tests/unit/test_sofia_schedule.py` | 14 unit tests for schedule logic |
| `tests/unit/test_whatsapp_schedule_schema.py` | 19 unit tests for schema validation |
| `tests/integration/test_whatsapp_multi_mode.py` | 9 integration tests for webhook branching |
| `tests/integration/test_admin_whatsapp.py` | 20 integration tests for admin endpoints |
| `tests/integration/test_admin_whatsapp_conversations.py` | 13 integration tests for conversation history |

### Modified files
| File | Changes |
|---|---|
| `app/models/tenant.py` | 8 new Client columns + WhatsAppMessage model |
| `app/services/tenant.py` | 8 new fields in TenantWithServices + _load_from_db mappings |
| `app/routers/whatsapp.py` | Multi-mode branching, phone cache, inbound/outbound logging |
| `app/routers/admin.py` | 6 WhatsApp management endpoints + 2 conversation history endpoints |
| `tests/integration/test_whatsapp_multi_mode.py` | Updated fake_send signature (tenant_id kwarg) |

### Pre-existing test fixes (baseline restore)
| File | Fix |
|---|---|
| `tests/unit/test_oauth_state.py` | Wrong mock target (8 occurrences) |
| `tests/integration/test_whatsapp_enqueue.py` | Missing HMAC X-Hub-Signature-256 header |
| `tests/unit/test_chat_from_phone_propagation.py` | Missing X-Voxora-Chat-Secret header |
| `tests/integration/test_chat_agentic_flow.py` | Missing X-Voxora-Chat-Secret header |
| `tests/unit/test_startup_validation.py` | Missing voxora_admin_secret in stub dict |

---

## Architecture Decisions

**Phone cache:** In-process dict (not Redis) with 60s TTL. Rationale: phone_number_id is immutable per connection; Redis adds latency for no gain. Invalidated immediately on connect/disconnect.

**Soft disconnect:** `POST /disconnect` sets `whatsapp_enabled=False` but preserves `meta_phone_number_id`. Reconnecting requires only `POST /connect` — no re-registration.

**Coexistence silent drop:** When `owned_by=client` and Sofia is off, the webhook returns 200 immediately without sending anything. The client's own WhatsApp Business App handles the conversation.

**Wamid dedup:** ON CONFLICT DO NOTHING on the `meta_message_id` unique partial index. The `_log_wa_message` helper catches all errors silently (fire-and-forget) so logging failures never affect the main response path.

**Cross-midnight schedules:** Implemented via `next_day=True` flag on `TimeWindow`. The schedule evaluator checks both the current day's window and any previous day's cross-midnight window that may still be active.
