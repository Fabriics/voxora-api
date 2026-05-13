# Calendar Integration Report
**Date:** 2026-05-06  
**Scope:** Security fixes (CSO findings) + Google Calendar hardening + Microsoft Calendar integration

---

## Part A — Security Fixes (CSO Findings)

### A1 — Separate admin secret (CSO Finding #4, MEDIUM)
| | |
|---|---|
| **File** | `app/core/config.py`, `app/routers/admin.py`, `app/main.py` |
| **Change** | Added `voxora_admin_secret: str = ""` field. `_require_admin()` now uses `settings.voxora_admin_secret` instead of `settings.voxora_chat_secret`. Added `voxora_admin_secret` to `REQUIRED_PRODUCTION_SECRETS`. |
| **Action required** | Set `VOXORA_ADMIN_SECRET` in Azure Key Vault (prod) and `.env` (dev). Use a value distinct from `VOXORA_CHAT_SECRET`. |

### A2 — Google OAuth CSRF protection (CSO Finding #3, HIGH)
| | |
|---|---|
| **File** | `app/services/oauth_state.py` *(new)*, `app/routers/admin.py` |
| **Change** | Created Redis-backed one-shot CSRF nonce helper. `google_auth_url` generates a nonce via `generate_oauth_state(tenant_id, "google")`. `google_oauth_callback` verifies and consumes it via `verify_oauth_state(state)` before any token exchange. |
| **Properties** | TTL 10 min · one-shot (DEL after read) · 256-bit entropy |

### A3 — Stale credentials cleaned from `.env` (CSO Findings #1, #2)
| | |
|---|---|
| **File** | `.env` |
| **Change** | Twilio credentials commented out with `<revoked>` placeholder. Cal.com key commented out with `<revoked>` placeholder. Added `VOXORA_CHAT_SECRET=` and `VOXORA_ADMIN_SECRET=` entries. |
| **Action required** | **Manually revoke** in Twilio Console and Cal.com dashboard if not already done. |

### A4 — PII in seed script (CSO Finding #6, MEDIUM / GDPR)
| | |
|---|---|
| **File** | `app/scripts/seed_prod.py`, `.env` |
| **Change** | Real Italian mobile `+393383085837` replaced with obviously fake `+39000000000`. Duplicate `TEST_TO_NUMBER` entry removed from `.env`. |

### A5 — Pinned CI actions + gitleaks (CSO Findings #5, #7)
| | |
|---|---|
| **File** | `.github/workflows/ci.yml`, `.github/workflows/deploy.yml` |
| **Change** | All third-party actions pinned to commit SHA. Added `gitleaks/gitleaks-action` job (`secret-scan`) that runs on every push and PR. |

---

## B0 — Schema (no migration needed)

`calendar_integrations.provider` is `VARCHAR(32)` — accepts `"microsoft"` without schema change. Updated column comment from `"google \| outlook"` to `"google \| microsoft"`.

---

## B1 — OAuth State Service

**File:** `app/services/oauth_state.py`

| Function | Description |
|---|---|
| `generate_oauth_state(tenant_id, provider)` | Creates a 256-bit URL-safe nonce, stores `{tenant_id, provider}` in Redis with 600s TTL. Returns nonce. |
| `verify_oauth_state(nonce)` → `(UUID, str)` | Atomically reads and deletes the key (`GETDEL`). Raises `HTTPException(400)` if missing, expired, or malformed. |

**Tests:** `tests/unit/test_oauth_state.py` — 8 test cases covering happy path, expired nonce, one-shot consumption, malformed payload, missing fields, invalid UUID.

---

## B2 — Calendar Sync CRON

**Files:** `app/workers/calendar_sync.py` *(new)*, `app/workers/registry.py`

- `sync_all_calendars(ctx)` iterates all `CalendarIntegration` rows where `is_active=True`, dispatches to `sync_google_calendar` or `sync_microsoft_calendar` per provider, logs per-tenant results.
- Registered in `WorkerSettings.functions` and `cron_jobs` (every 5 minutes, same schedule as `reminder_dispatch`).

**New admin endpoint:**
- `POST /v1/admin/tenants/{id}/calendar/sync` — body `{"provider": "google"|"microsoft"}` — triggers immediate sync
- `GET /v1/admin/tenants/{id}/calendar/status` — returns connected state for all providers

---

## B3 — Microsoft Calendar Integration

### New files
| File | Purpose |
|---|---|
| `app/services/microsoft_calendar.py` | Microsoft Graph API helpers: `get_auth_url`, `exchange_code_for_tokens`, `refresh_access_token`, `get_primary_calendar_id`, `list_events`, `create_event`, `delete_event` |

### Config additions (`app/core/config.py`)
```
microsoft_oauth_client_id: str = ""
microsoft_oauth_client_secret: str = ""
microsoft_oauth_redirect_uri: str = ""
microsoft_oauth_scopes: str = "https://graph.microsoft.com/Calendars.ReadWrite offline_access"
```

### Scheduler functions added (`app/services/scheduler.py`)
| Function | Description |
|---|---|
| `_get_valid_microsoft_token(integration, session)` | Token refresh via `microsoft_calendar.refresh_access_token`. Persists rotated refresh tokens. |
| `sync_microsoft_calendar(tenant_id)` | Fetches events for next 60 days, upserts into `blocked_slots` (source=`"microsoft"`), purges stale entries, updates `last_sync_at`. |
| `write_booking_to_microsoft_calendar(tenant_id, booking_id)` | Creates Graph event, stores event ID in `booking.external_booking_uid`. |
| `delete_booking_from_microsoft_calendar(tenant_id, ms_event_id)` | Deletes Graph event; 404 is silently ignored. |

### Admin endpoints added (`app/routers/admin.py`)
| Endpoint | Description |
|---|---|
| `GET /v1/admin/tenants/{id}/microsoft/auth-url` | Generates OAuth URL with CSRF nonce |
| `GET /v1/admin/microsoft-callback` | Verifies CSRF nonce, exchanges code, upserts `CalendarIntegration` |
| `GET /v1/admin/tenants/{id}/microsoft/status` | Token validity + last sync |
| `POST /v1/admin/tenants/{id}/microsoft/sync` | Immediate sync trigger |
| `DELETE /v1/admin/tenants/{id}/microsoft` | Removes integration row |

### Booking create/cancel paths updated
Both `retell.py` and `chat.py` now try Google then Microsoft calendar write on booking creation, and try both deletes on cancellation. Both are fire-and-forget with independent error handling.

---

## B4 — Intake Wizard

**Files:** `app/routers/admin.py` (`IntakeRequest`), `~/Desktop/intake_wizard.html`  
**Backup:** `~/Desktop/intake_wizard.html.bak.preB4`

- `IntakeRequest` gains `calendar_provider: str = "none"` field.
- `approve_intake_create_tenant` (step 6): if `calendar_provider` is `"google"` or `"microsoft"`, creates a `CalendarIntegration` row with `is_active=False` (pending OAuth). The tenant admin connects the calendar in the admin panel after activation.
- Step 2 of the intake wizard now shows three radio options: **Nessuno** / **Google Calendar** / **Outlook / Microsoft 365**, with styled labels and a note that OAuth connection happens post-activation.

---

## B5 — Admin Panel

**File:** `~/Desktop/voxora_admin_v3.html`  
**Backup:** `~/Desktop/voxora_admin_v3.html.bak.preB5`

The Edit tenant modal "Calendari" section replaces the old "Google Calendar" section:

- Two provider cards: **Google Calendar** and **Outlook / Microsoft 365**
- Each card shows a status badge (Connesso / Non collegato / Token scaduto), last sync time, and three buttons: Collega / Sync / Disconnetti
- "Collega" opens the OAuth popup window; polling detects when the window closes and auto-refreshes status
- Status auto-loads when the modal opens (`loadAllCalendarStatus` called in `openEditModal`)
- Uses `GET /v1/admin/tenants/{id}/calendar/status` (provider-agnostic) for a single status call

---

## Action Required (manual steps)

| Priority | Action |
|---|---|
| **URGENT** | Revoke Twilio Auth Token in Twilio Console → Account → API Keys |
| **URGENT** | Revoke Cal.com API key in Cal.com → Settings → API Keys |
| **HIGH** | Set `VOXORA_ADMIN_SECRET` in Azure Key Vault and `.env` (different value from `VOXORA_CHAT_SECRET`) |
| **HIGH** | Register Microsoft Entra app, set `MICROSOFT_OAUTH_CLIENT_ID/SECRET/REDIRECT_URI` in Key Vault |
| **HIGH** | Set `GOOGLE_OAUTH_REDIRECT_URI` to `https://api.voxora.ai/v1/admin/google-callback` in Key Vault |
| **MEDIUM** | Set `MICROSOFT_OAUTH_REDIRECT_URI` to `https://api.voxora.ai/v1/admin/microsoft-callback` in Key Vault |
| **MEDIUM** | Add `GITLEAKS_LICENSE` secret in GitHub repo settings (required by gitleaks-action for private repos) |

---

## Files Created / Modified

### New files
- `app/services/oauth_state.py`
- `app/services/microsoft_calendar.py`
- `app/workers/calendar_sync.py`
- `tests/unit/test_oauth_state.py`
- `CALENDAR_INTEGRATION_REPORT.md`

### Modified files
- `app/core/config.py` — `voxora_admin_secret`, Microsoft OAuth fields
- `app/main.py` — `voxora_admin_secret` in `REQUIRED_PRODUCTION_SECRETS`
- `app/routers/admin.py` — `_require_admin`, Google OAuth (CSRF), Microsoft OAuth endpoints, `IntakeRequest`, `approve_intake_create_tenant`, `CalendarSyncRequest`, `/calendar/sync`, `/calendar/status`
- `app/routers/retell.py` — Microsoft calendar write/delete on booking create/cancel
- `app/routers/chat.py` — Microsoft calendar write/delete on booking create/cancel
- `app/services/scheduler.py` — Microsoft calendar functions appended
- `app/models/scheduler.py` — provider comment updated to `"google | microsoft"`
- `app/workers/registry.py` — `sync_all_calendars` registered
- `.env` — credentials cleaned, fake phone, new secret placeholders, calendar vars
- `.env.example` — updated to reflect all new vars
- `app/scripts/seed_prod.py` — fake phone number
- `.github/workflows/ci.yml` — SHA-pinned actions, gitleaks job
- `.github/workflows/deploy.yml` — SHA-pinned actions
- `~/Desktop/intake_wizard.html` — calendar provider radio in Step 2
- `~/Desktop/voxora_admin_v3.html` — Calendari section in Edit modal
