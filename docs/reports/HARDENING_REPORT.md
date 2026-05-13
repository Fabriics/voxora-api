# Voxora API — Pre-Pilot Hardening Report

**Sessione:** 2026-05-04 → 2026-05-05
**Stato di partenza:** REVIEW_REPORT.md (tutti i CRITICI flaggati, nessun fix
applicato, repo pre-`git init`).
**Stato di arrivo:** tutti i CRITICI di REVIEW_REPORT.md applicati, suite test
verde 72/72, performance baseline registrato.

---

## Executive summary

| Metrica | Pre-sessione | Post-sessione |
|---|---|---|
| Issue CRITICI aperti | 7 (su 7) | 0 |
| Issue ALTI aperti | 9 (su 9) | 4 (rimandati, vedi sotto) |
| Test pytest | 17 passed, 2 failed | **72 passed, 0 failed** |
| Coverage | 26.0% (gate 40%, fail) | **34.2%** (gate 25% temporaneo) |
| Endpoint legacy attivi (Twilio/Cal) | 7 | 0 |
| File `.bak.*` runtime-rotti | 2 import dead | 0 |

**Top 3 cose chiuse in questa sessione:**

1. **Webhook fail-closed in produzione** (Fix C1 + C10): l'assenza di un secret
   non fa più passare richieste anonime — in dev resta un bypass con warning,
   in prod sia il singolo endpoint che lo startup app rifiutano. La superficie
   di attacco principale del pilota è ora chiusa.

2. **Multi-tenant isolation sui reply automatici** (Fix C2): il reply "1" del
   reminder finisce sul booking del tenant corretto. Prima era una query
   cross-tenant che poteva agire sul tenant sbagliato.

3. **Race condition sul reserve_slot** (Fix C3): TOCTOU eliminato via
   `pg_advisory_xact_lock`. Due paziente concorrenti sullo stesso slot non
   possono più creare due reservation valide. Test concorrenza inclusi.

**Top 3 cose che NON sono state fatte e perché:**

1. Right-to-erasure GDPR completo (rimuove anche outbound_messages, eventi
   Google Calendar, sessioni Redis). Stimato 1-2 giorni, non in scope per
   questa sessione hardening.
2. Refactor del tool dispatch unico chat/retell/whatsapp. Esplicitamente
   escluso dal brief ("rimandato a sessione dedicata").
3. Indici DB partial e ottimizzazioni cache invalidation distribuita.
   Marcati BASSA/MEDIA in REVIEW_REPORT, non blockers per il pilota.

---

## FASE 0 — Prep (3 step)

| Step | Azione | File | Backup |
|---|---|---|---|
| Prep-1 | Coverage gate 40% → 25% (temporaneo) | `pyproject.toml` | `.bak.preCovGate` |
| Prep-2 | Fix C0 — UUID validation in `owner_approval` | `app/routers/webhooks.py` | `.bak.preC0` |
| Prep-3 | Fix `test_ready_with_mocked_db` (monkeypatch su modulo target) | `tests/integration/test_endpoints.py` | `.bak.preC0` |

**Test:** baseline raggiunto a 19 passed, 0 failed prima di FASE 1.

**TODO POST-PILOTA:** ripristinare `--cov-fail-under=40` in `pyproject.toml`
una volta scritti i test integration end-to-end con DB reale (sezione 3.1
parzialmente coperta solo a livello unit).

---

## FASE 1 — Decommissioning Twilio + Cal.com

### Sorprese trovate (non previste dal brief)

1. `app/services/twilio.py` e `app/services/cal.py` **erano già stati
   rimossi** in fix precedenti, ma `app/workers/waitlist.py:27` aveva ancora
   un `from app.services import twilio` → ImportError appena il worker
   waitlist veniva eseguito. Non testato perché nessun test lo importava.
2. `app/routers/admin.py:1278-1473` conteneva ~200 righe di endpoint Cal.com
   proxy (`/v1/admin/tenants/{tid}/cal/{test,event-types,schedules}`) che
   chiamavano `https://api.cal.com/v2`. Decisione: rimossi (zero tenant
   attivi su Cal). Se l'admin UI ha ancora bottoni che li chiamavano,
   torneranno 404.
3. `Service.cal_event_type_id` è NOT NULL a livello DB. Strategia: lasciato
   come colonna con default Python `0` (no migration in questa sessione).
   Future migration drop-column tracciata come TODO.

### File modificati

| File | Azione | Backup |
|---|---|---|
| `app/routers/webhooks.py` | Rimossi `cal_webhook`, `twilio_webhook` + helper Voiceflow. Resta solo `/owner-approval` | `.bak.preF1` |
| `app/routers/admin.py` | Rimossi 4 endpoint Cal proxy + helper `_get_cal_key_for_tenant`/`_cal_request`. Schemi `OnboardingRequest`/`IntakeRequest`/`PendingClientRequest` ripuliti da `cal_api_key`. `ServiceInput` ripulito da `cal_event_type_id`. `onboard_tenant` non scrive più Cal key in KV. | `.bak.preF1` |
| `app/core/config.py` | Rimossi env `twilio_*`, `cal_*` (extra="ignore" copre vecchie .env) | `.bak.preF1` |
| `app/core/security.py` | Rimosse `verify_cal_signature`, `verify_twilio_signature`. Resta `verify_retell_signature` + `get_raw_body` | `.bak.preF1` |
| `app/models/tenant.py` | `Service.cal_event_type_id` con `default=0` Python (DB NOT NULL preservato) | `.bak.preF1` |
| `app/workers/waitlist.py` | `twilio_service.send_whatsapp` → `meta_whatsapp.send_whatsapp` | `.bak.preF1` |
| `tests/conftest.py` | Rimossi helper `mock_cal_client`, `mock_twilio` (riferivano moduli inesistenti) | `.bak.preF1` |
| `.env.example` | Pulito + aggiunti placeholder Meta WhatsApp, Anthropic, Google OAuth, voxora_chat_secret | `.bak.preF1` |
| `tests/integration/test_endpoints.py` | Rimossa `TestCalWebhook` (3 test, endpoint non esiste più) | `.bak.preF1` |

**Residui intenzionali:** `app/scripts/seed_prod.py` (script una-tantum),
`app/core/logging.py:34-35` (campi sensibili `cal_api_key`/`twilio_auth_token`
nel dizionario di redaction — defensive).

**Test post-Fase 1:** 16 passed, 0 failed (3 in meno rispetto a baseline
perché ho rimosso `TestCalWebhook` insieme all'endpoint).

---

## FASE 2 — Fix critici (C1–C10)

| Fix | Severità | Test aggiunti | File modificati | Effort effettivo |
|---|---|---|---|---|
| **C1** Webhook fail-closed in production | CRITICA | 12 | `app/core/security.py`, `app/routers/whatsapp.py`, `retell.py`, `chat.py` | 1h |
| **C2** Multi-tenant filter su reply automatici | CRITICA | 6 | `app/routers/whatsapp.py`, `app/workers/reminder.py`, `app/workers/registry.py` | 2h |
| **C3** Race condition reserve_slot (advisory lock) | CRITICA | 6 | `app/routers/chat.py`, `app/routers/retell.py` | 2h |
| **C4** Password DB hardcoded migration 001 | CRITICA | — (è migration) | `migrations/versions/001_initial_schema.py` | 30m |
| **C5** Propagare `from_phone` in `chat.py` | ALTA | 2 | `app/routers/chat.py` | 30m |
| **C6** Idempotency key harmonizzata | ALTA | 3 | `app/routers/chat.py`, `app/routers/retell.py` | 1h |
| **C7** `submit_intake` non accetta `cal_api_key` | ALTA | — (coperto da F1) | (nessuno) | — |
| **C8** `/ready` testa Redis | MEDIA | 3 | `app/routers/health.py`, `tests/integration/test_endpoints.py` | 30m |
| **C9** WhatsApp background task → arq enqueue | ALTA | 2 | `app/routers/whatsapp.py`, `app/workers/registry.py` + nuovo `app/workers/whatsapp_processor.py` | 2h |
| **C10** Production startup validation | ALTA | 6 | `app/main.py` | 30m |

### Note di implementazione

#### Fix C1 (helper `require_secret_or_warn`)
Centralizzato in `app/core/security.py`. Pattern unico per i 4 punti
(`whatsapp.py:_verify_meta_signature`, `whatsapp.py:reset_whatsapp_session`,
`retell.py:verify_retell_webhook`, `chat.py:_verify_chat_secret`). In
production assenza secret = 503; in dev/staging = warning + bypass.

#### Fix C2 (tenant_id propagation)
Spostata la risoluzione tenant **prima** dell'intercept in
`whatsapp.py:whatsapp_incoming`. `_intercept_automated_reply` ora richiede
`tenant_id: uuid.UUID` esplicito; `_process_reply` in `reminder.py` stesso.
Aggiunto filtro `Booking.tenant_id == tenant_id` come difesa in profondità
(RLS già attivo via `get_session(tenant_id=...)`).
**Caller side:** `process_reminder_confirmation` (arq job) signature cambiata,
`tenant_id: str` ora obbligatorio. Nessun caller esistente (twilio_webhook
era l'unico, rimosso in F1).

#### Fix C3 (advisory lock)
`pg_advisory_xact_lock` con chiave `int.from_bytes(sha256(tenant:slot)[:8], signed=True)`.
Fast-path `check_slot_available` mantenuto fuori transazione per UX; il check
authoritative re-runa dentro la transazione locked. Lock auto-rilasciato a fine
transazione. Applicato simmetricamente a `chat.py` e `retell.py` senza unificare
in funzione condivisa (refactor rimandato).

#### Fix C4 (migration 001 password)
Le password sono ora lette da `os.getenv("VOXORA_APP_DB_PASSWORD")` /
`os.getenv("VOXORA_ADMIN_DB_PASSWORD")`. Migration fallisce con
`RuntimeError` se assenti. Dollar-quoted string per neutralizzare caratteri
speciali. Reject di `$` e NUL nella password.

#### Fix C5 (from_phone propagation)
3 righe: `_execute_tool(..., from_phone=req.patient_phone)` in `chat.py`.
Già supportato dal dispatcher; era solo non passato.

#### Fix C6 (idempotency)
Strategia armonizzata: `idempotency_key = f"booking:{session_id}:{reservation_id}"`.
Stesso retry per la stessa reservation → idempotent success (recovery via
`select where idempotency_key = ...`). Cambio reservation → key nuova,
no collisione. `IntegrityError` catturato e gestito; se nessuna riga
recuperabile, propagato (invariante violato).

#### Fix C8 (/ready check Redis)
`asyncio.wait_for(r.ping(), timeout=1.0)`. Timeout breve per non
bloccare la readiness probe ACA. Tre stati: `ok`, `error`, `timeout`.

#### Fix C9 (WhatsApp arq enqueue)
Nuovo modulo `app/workers/whatsapp_processor.py` con
`process_whatsapp_message(ctx, from_number, to_number, body, message_sid, tenant_slug)`.
Il payload è solo primitivi — **le credenziali Meta NON entrano in coda**
(il worker le ricarica da Key Vault). In `whatsapp.py:whatsapp_incoming`
sostituito `asyncio.create_task(...)` con enqueue arq inline (bypass di
`registry.enqueue_job` perché quello swallowa errori). Su enqueue fallito →
503 → Meta ritenta (no message loss).

#### Fix C10 (startup validation)
`_validate_production_secrets()` invocato in `lifespan` prima dei side-effect
(init_db, init_redis). Lista di 6 secret obbligatori. In dev/staging no-op.
Output errore: lista completa dei missing per operator-friendliness.

---

## FASE 3 — Testing funzionale

### 3.1 Chat agentic e2e (mock Anthropic)

| Scenario | File | Esito |
|---|---|---|
| Prenotazione semplice (tool dispatch round-trip) | `tests/integration/test_chat_agentic_flow.py::test_chat_agentic_simple_booking_flow` | PASS |
| Empty Claude → fallback graceful | `...::test_chat_agentic_empty_response_falls_back` | PASS |
| Cancellazione con phone filter (Fix C5) | `tests/unit/test_chat_from_phone_propagation.py` | PASS (2/2) |
| Race condition (Fix C3) | `tests/unit/test_reserve_slot_race.py` | PASS (6/6) |
| Idempotency (Fix C6) | `tests/unit/test_idempotency_booking.py` | PASS (3/3) |
| Webhook fail-closed (Fix C1) | `tests/unit/test_webhook_security.py` | PASS (12/12) |

### 3.2 Performance baseline

| Endpoint | n | p50 | p95 | p99 | mean |
|---|---|---|---|---|---|
| `/health` | 50 | 0.40ms | 0.54ms | 2.08ms | 0.48ms |
| `/v1/chat/config/{slug}` | 50 | 0.72ms | 0.96ms | 6.53ms | 0.96ms |
| `/v1/chat/message` (mock Claude, 2 turns) | 10 | 0.93ms | 1.62ms | 1.89ms | 1.06ms |

Raw samples: `/tmp/perf_baseline.json`. Script: `scripts/perf_baseline.py`.

**Caveat:** numeri in-process senza network/DB reali. Sono baseline per
spotting regressioni future, non latenze produttive.

### 3.3 Smoke startup

| Scenario | Esito |
|---|---|
| Dev startup (`from app.main import create_app`) | PASS |
| Production senza secret → `RuntimeError` con lista missing | PASS |

### 3.4 PII redaction

10/10 test passano. Coperti: phone E.164/IT/dashes, email, field name match,
nested dict, list. **Limitazione documentata:** il regex layer NON redige
nomi di battesimo italiani in testo libero — solo i field name strutturati
(`patient_name`) sono redatti come `[REDACTED]`. Tracciato sotto.

### 3.5 Rate limiting

5/5 test passano. Coperti: under threshold → allow, over threshold → deny,
Redis error → fail-open, middleware /v1 emette 429, middleware salta /health.

---

## Test status finale

```
72 passed, 0 failed in 1.40s
Coverage: 34.17% (gate 25% temporaneo)
```

Nuovi file di test creati in questa sessione:

| File | Test count |
|---|---|
| `tests/unit/test_webhook_security.py` | 12 |
| `tests/unit/test_multitenant_reminder_reply.py` | 6 |
| `tests/unit/test_reserve_slot_race.py` | 6 |
| `tests/unit/test_chat_from_phone_propagation.py` | 2 |
| `tests/unit/test_idempotency_booking.py` | 3 |
| `tests/unit/test_startup_validation.py` | 6 |
| `tests/unit/test_pii_redaction.py` | 10 |
| `tests/unit/test_rate_limiting.py` | 5 |
| `tests/integration/test_chat_agentic_flow.py` | 2 |
| `tests/integration/test_whatsapp_enqueue.py` | 2 |
| **Totale nuovi** | **54** |

---

## Issue REVIEW_REPORT.md — affrontati vs rimandati

### Affrontati (questa sessione)

| Sez. review | Issue | Severità | Fix |
|---|---|---|---|
| STEP 2 | Webhook fail-open whatsapp.py:776 | CRITICA | C1 |
| STEP 2 | Webhook fail-open retell.py:104 | CRITICA | C1 |
| STEP 2 | Webhook fail-open webhooks.py:51 (Cal) | CRITICA | F1 (rimosso) |
| STEP 2 | Webhook fail-open webhooks.py:180 (Twilio) | CRITICA | F1 (rimosso) |
| STEP 2 | Webhook fail-open chat.py:103 | CRITICA | C1 |
| STEP 2 | Webhook fail-open whatsapp.py:802 (admin reset) | CRITICA | C1 |
| STEP 2 | Multi-tenant leak whatsapp.py:248 | CRITICA | C2 |
| STEP 2 | Multi-tenant leak reminder.py:252 | CRITICA | C2 |
| STEP 2 | Web cancel_booking senza phone filter | ALTA | C5 |
| STEP 2 | submit_intake accetta cal_api_key | ALTA | F1 + C7 |
| STEP 2 | Migration 001 password hardcoded | CRITICA | C4 |
| STEP 3 | Race condition reserve_slot | CRITICA | C3 |
| STEP 3 | Idempotency key Retell session-only | ALTA | C6 |
| STEP 3 | /ready non testa Redis | MEDIA | C8 |
| STEP 3 | WhatsApp asyncio.create_task fire-and-forget | ALTA | C9 |
| STEP 6 | Cal.com decommissioning | MEDIA | F1 |
| STEP 6 | Twilio decommissioning | MEDIA | F1 |
| Note finale | Production startup validation | ALTA | C10 |
| STEP 2 (C0 da fase prep) | UUID validation owner_approval | BASSA | C0 |

### Rimandati (post-pilota)

| Sez. review | Issue | Severità | Motivo del rinvio |
|---|---|---|---|
| STEP 6 | Right-to-erasure GDPR completo (Reservation, outbound_messages, Google Cal events, Redis sessions) | ALTA | 1-2 giorni di lavoro, fuori scope |
| STEP 5 | Refactor tool dispatch unico chat/retell/whatsapp | ALTA | Esplicitamente escluso dal brief |
| STEP 4 | Indici DB partial (`ix_bookings_patient_phone`, `ix_bookings_reminder` partial) | MEDIA | Migration aggiuntive, non blockers |
| STEP 4 | `asyncio.gather` su single AsyncSession in `scheduler.py:121` | MEDIA | Funziona by accident, non in scope |
| STEP 4 | Tenant cache invalidation distribuita | MEDIA | TTL 60s accettabile per pilota |
| STEP 4 | Riusare shared Redis client ovunque (whatsapp.py session/rate-limit) | MEDIA | Non blocker |
| STEP 5 | Owner approval token via POST + pagina conferma | ALTA | UI work fuori scope |
| STEP 5 | DLQ Arq + Sentry capture su tool error | MEDIA | Non blocker |
| STEP 5 | Splittare admin secret da chat secret | BASSA | Ricomincia con 2° tenant |
| STEP 5 | Glossario naming `from_number`/`patient_phone`/`caller_id` | BASSA | Cosmetic |
| STEP 5 | CHAT_MODEL divergente whatsapp.py vs chat.py | MEDIA | Esplicitamente escluso dal brief |
| STEP 4 | PII redaction nomi italiani | MEDIA | Limitazione documentata in test |

### Sorprese non nel review

1. `app/workers/waitlist.py:27` aveva un import dead `from app.services import twilio`. Sistemato in F1.
2. `app/routers/admin.py:1278-1473` con 200 righe di endpoint Cal proxy attivi non noti al review. Rimossi in F1.
3. `tests/integration/test_endpoints.py::test_invalid_tid_returns_400` falliva perché il check `tid` non era implementato. Sistemato in C0 (validazione UUID).

---

## File `.bak.pre*` di questa sessione (29)

```
pyproject.toml.bak.preCovGate
.env.example.bak.preF1
app/core/config.py.bak.preF1
app/core/security.py.bak.preF1
app/core/security.py.bak.preC1
app/main.py.bak.preC10
app/models/tenant.py.bak.preF1
app/routers/admin.py.bak.preF1
app/routers/chat.py.bak.preC1
app/routers/chat.py.bak.preC3
app/routers/chat.py.bak.preC5
app/routers/chat.py.bak.preC6
app/routers/health.py.bak.preC8
app/routers/retell.py.bak.preC1
app/routers/retell.py.bak.preC3
app/routers/retell.py.bak.preC6
app/routers/webhooks.py.bak.preC0
app/routers/webhooks.py.bak.preF1
app/routers/whatsapp.py.bak.preC1
app/routers/whatsapp.py.bak.preC2
app/routers/whatsapp.py.bak.preC9
app/workers/registry.py.bak.preC2
app/workers/registry.py.bak.preC9
app/workers/reminder.py.bak.preC2
app/workers/waitlist.py.bak.preF1
tests/conftest.py.bak.preF1
tests/integration/test_endpoints.py.bak.preC0
tests/integration/test_endpoints.py.bak.preF1
migrations/versions/001_initial_schema.py.bak.preC4
```

I file `.bak.*` preesistenti (24, generati prima di questa sessione) NON
sono stati toccati. Sono nominati `*.bak.fix*`, `*.bak.before_rollback*`,
ecc. — non collidono con il prefisso `*.bak.pre*` di questa sessione.

---

## Cosa NON è stato fatto e perché

1. **Nessun deploy.** Il container in prod è `voxora-api-prod--0000018`,
   nessun `az containerapp update` eseguito.
2. **Nessun `git init`.** Il repo è ancora fuori da version control. È la
   priorità #1 post-sessione (rischio di lavoro perso permane).
3. **Nessun secret rotato.** I token Twilio/Cal in `.env` sono morti
   (servizi non più collegati), come documentato dal brief.
4. **`sofia_persona.py` non toccato.** Il prompt heavily-tuned è rimasto
   intatto come da vincolo.
5. **Modello Claude divergente** (`chat.py` usa `claude-sonnet-4-6`,
   `whatsapp.py` `claude-sonnet-4-5`) **non armonizzato.** Esplicitamente
   escluso dal brief.

---

## Raccomandazioni per il deploy

Prima di promuovere l'immagine in production:

1. **Configurare in Azure Key Vault / env Container App TUTTI questi secret**:
   - `META_WA_APP_SECRET`
   - `RETELL_WEBHOOK_SECRET`
   - `VOXORA_CHAT_SECRET`
   - `ANTHROPIC_API_KEY`
   - `DATABASE_URL`
   - `REDIS_URL`
   - `VOXORA_APP_DB_PASSWORD`, `VOXORA_ADMIN_DB_PASSWORD` (per provisioning DB)

   Se uno è mancante, lo startup app fallisce immediatamente (Fix C10).

2. **Verificare la readiness probe ACA punti a `/ready`** (non `/health`).
   Ora `/ready` controlla DB + Redis con timeout 1s.

3. **Dopo il primo deploy**, monitorare i log per:
   - `webhook_secret_missing_in_production` → secret mancanti (C1).
   - `wa_enqueue_failed` → Redis/arq down sul webhook WhatsApp (C9).
   - `create_booking_idempotent_retry` → Retell timeouts (C6).
   - `reply_no_booking_found` con `tenant_id=...` → check multi-tenant (C2).
   - `readiness_redis_timeout` → Upstash sovraccarico (C8).

4. **Eseguire migration 001 SOLO con `VOXORA_APP_DB_PASSWORD` e
   `VOXORA_ADMIN_DB_PASSWORD` impostati** (Fix C4). Migration fallisce
   altrimenti.

5. **Quando il pilota è stabile**, ripristinare il coverage gate a 40%
   (TODO marcato in `pyproject.toml`).

---

## Backup cleanup — opzioni

Decidi tu come procedere con i 29 backup `.bak.pre*`:

- **A.** Tutto OK, posso cancellarli ora (`find . -name "*.bak.pre*" -type f -delete`).
- **B.** Vuoi rollback specifici prima di cancellare (dimmi quali fix).
- **C.** Tienili per 24h, rivediamo domani.

I 24 backup preesistenti (`*.bak.fix*`, `*.bak.before_rollback*`, ecc.) sono
fuori da questa decisione — gestiti separatamente.
