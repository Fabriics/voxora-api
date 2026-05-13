# Voxora API — Pre-Production Code Review

**Data review:** 2026-05-04
**Branch / commit:** N/A (repo non ancora inizializzato)
**Reviewer:** Senior Staff Engineer (review pre-pilota)
**Scope:** identificare problemi che rischiano disservizio, breach, costi imprevisti
o violazioni GDPR al primo cliente reale. NON è una review di stile.

---

## ⚠️  STOP-SHIP — Da fixare PRIMA di accendere il primo cliente

Tre cose, in ordine. Se non risolvete questi tre punti il pilota è una bomba a orologeria.

1. **`.env` contiene segreti VIVI** (`TWILIO_AUTH_TOKEN=894fff…`, `CAL_API_KEY_DEFAULT=cal_live_…`).
   Sono token reali, in chiaro su disco, in una cartella `~/Desktop/`. Vanno **ruotati
   immediatamente sul provider** e poi rimossi dal file prima di `git init`. Anche se
   `.gitignore` esclude `.env`, il file sta in plaintext per chiunque acceda al Mac.
   `cal_live_` è il prefisso production di Cal.com — assumiamo siano spendibili oggi.

2. **Tutti i webhook fail-open se il secret manca.** Pattern ricorrente in
   `whatsapp.py:776-779`, `retell.py:104-107`, `webhooks.py:51-53` (Cal),
   `webhooks.py:180-181` (Twilio), `chat.py:103`, `whatsapp.py:802-803` (admin reset),
   `admin.py` no — quello fail-closed correttamente. Se accendete il pilota con
   `META_WA_APP_SECRET=""` nel container, **chiunque conosca l'URL del webhook può
   spoofare messaggi WhatsApp**, creare prenotazioni, drenare il budget Anthropic.
   Va invertita la logica: in production l'assenza del secret deve essere
   `503 Service Unavailable`, non un bypass silenzioso.

3. **Multi-tenant data leak nei reply automatici.** `whatsapp.py:248-256` e
   `reminder.py:252-262` cercano `Booking` filtrando solo per `patient_phone` —
   **senza `tenant_id`**. Se un paziente ha un appuntamento allo Studio A e
   per caso scrive `1` su WhatsApp dello Studio B (stesso numero, due tenant), la
   conferma/cancellazione cade sulla prenotazione sbagliata. Stessa cosa per
   `_process_reply`: la sessione di reminder non sa a quale tenant appartiene il
   "1" di risposta. Bug silenzioso, difficile da diagnosticare in prod.

Tutto il resto può aspettare la settimana 2 del pilota.

---

## Executive Summary

| Area | Stato | Top issue |
|---|---|---|
| Sicurezza webhook / auth | 🔴 Da fixare | 6 endpoint fail-open senza secret |
| Multi-tenant isolation | 🟡 Buona ma incrinata | 2 query senza tenant filter, 1 leak su web cancel |
| Race condition prenotazioni | 🔴 Reale | TOCTOU su `reserve_slot`, niente lock DB |
| GDPR / Erasure | 🟡 Parziale | Erasure non tocca Google Calendar, outbound_messages, Reservation, Redis |
| Performance / costi Claude | 🟢 Decente | Prompt caching attivo correttamente |
| Test coverage | 🔴 Assente sui path critici | Solo HMAC + health testati |
| Operatività | 🟡 OK con buchi | `/ready` non verifica Redis, no DLQ Arq, password hardcoded in migration 001 |
| Debito tecnico | 🟡 Visibile | 24 file `.bak.*`, duplicazione chat/retell, modello Claude divergente |

**Verdetto onesto:** il sistema è "quasi pronto" — l'architettura è solida, la
separazione dei livelli è pulita, RLS è configurato. Ma ci sono almeno **6
problemi che con un singolo cliente attivo possono produrre incidenti
non recuperabili**: data leak cross-tenant, doppia prenotazione sullo stesso slot,
secret production rubato, webhook spoofato. Tutti fixabili in 2-3 giorni di lavoro
focalizzato — non sono riprogettazioni, sono toppe.

**NON da rifare da capo.** Il design (FastAPI + Claude function calling diretto + RLS +
internal scheduler) è giusto. Il lavoro fatto su `sofia_persona`, su prompt caching e
sul `claude_api_call` log strutturato è notevole. Il debito è di "ultimo miglio".

---

## STEP 1 — Inventario

### Stack & metriche

| Voce | Valore |
|---|---|
| File Python (escluso .venv) | 58 |
| Linee codice file principali | admin.py 2025, chat.py 1203, retell.py 971, whatsapp.py 807, sofia_persona.py 652, scheduler.py 585 |
| Stack runtime | FastAPI 0.115.6, Python 3.12, SQLAlchemy 2.0.36 + asyncpg 0.30, arq 0.26.1, httpx 0.28.1, structlog 24.4 |
| Anthropic SDK | **NON in `pyproject.toml`** — chiamate fatte via `httpx` raw (chat.py:516-526). OK ma esplicitarlo |
| Migrazioni Alembic | 15 files, head = `015_context_rules`. Tutte hanno `def downgrade` ✅ |
| Test | 3 file: `test_security.py` (155 LOC, HMAC), `test_endpoints.py` (125 LOC, health+webhook), `conftest.py` (254 LOC). **Nessun test per chat, whatsapp, scheduler, race condition, erasure.** |
| Backup file `.bak.*` | **24 file** sparsi in `app/routers/` e `app/services/`. Da pulire prima di `git init`. |
| Docker | Multi-stage ✅, non-root user ✅, healthcheck `/health` ✅ |

### Env vars richiesti / opzionali

Lette da `app/core/config.py`. Sono **TUTTE** opzionali (default stringa vuota), il che
è la radice del problema #2 sopra: nessuna validazione fail-fast all'avvio.

```
ENVIRONMENT, LOG_LEVEL, DEBUG
DATABASE_URL (validato startswith "postgresql"), DATABASE_POOL_SIZE, …
REDIS_URL
RETELL_WEBHOOK_SECRET           ⚠ default "", fail-open se vuoto
META_WA_APP_SECRET              ⚠ default "", fail-open se vuoto
META_WA_VERIFY_TOKEN, META_WA_PHONE_NUMBER_ID, META_WA_ACCESS_TOKEN, META_WA_WABA_ID
TWILIO_*                        (legacy, ancora presente nel codice)
CAL_API_KEY_DEFAULT, CAL_BASE_URL, CAL_WEBHOOK_SECRET   (legacy, fail-open)
VOXORA_CHAT_SECRET              ⚠ default "", auth bypass se vuoto (riusato come admin secret)
ANTHROPIC_API_KEY               ✅ raise se vuoto al chiamarlo
CHAT_MODEL                      default "claude-sonnet-4-6" — ma whatsapp.py ignora!
GOOGLE_OAUTH_*
SENTRY_DSN, SENTRY_TRACES_SAMPLE_RATE
KEY_VAULT_URL
API_BASE_URL                    default localhost — usato per costruire approve/reject URL
CORS_ORIGINS                    default localhost
TEST_TO_NUMBER                  ⚠ usato come fallback in retell.py:148 — pericoloso se in prod
```

---

## STEP 2 — Sicurezza

### CRITICA

- **`whatsapp.py:776-779` — Meta signature verification fail-open**
  Se `META_WA_APP_SECRET` è vuoto, `_verify_meta_signature` ritorna senza verificare.
  Logga `meta_signature_skipped` e accetta qualsiasi payload.
  *Fix:* `if not app_secret: raise HTTPException(503, "Webhook security not configured")`
  in `is_production`. In dev può rimanere bypass con avviso.
  *Effort:* 30 min (replicare anche su retell, webhook cal, twilio).

- **`retell.py:104-107` — Retell signature fail-open in dev e prod**
  Commento esplicito: «Allow in both dev and prod if secret not yet configured».
  *Fix:* idem sopra.
  *Effort:* incluso nel precedente.

- **`webhooks.py:51-53` — Cal.com signature opzionale**
  `if cal_secret: verify_cal_signature(...)` — se assente, accetta qualsiasi payload
  che cambi `Booking.status`. Permette a chiunque, conoscendo un `external_booking_uid`
  (visibile nei link ower-approval), di forzare confirm/cancel.
  *Fix:* idem sopra. Se Cal.com è in via di rimozione, **rimuovere il router**.
  *Effort:* 30 min.

- **`webhooks.py:180-181` — Twilio signature opzionale**
  Stessa storia. Twilio è marcato LEGACY in `config.py:75-78`. Se non più in uso,
  rimuovere il router e la dipendenza.
  *Effort:* 1 h (decommissioning).

- **`chat.py:101-104` — `_verify_chat_secret` bypass se `voxora_chat_secret=""`**
  ```python
  if expected and not hmac.compare_digest(x_chat_secret, expected): raise 401
  ```
  L'`if expected and …` significa: se `expected` è stringa vuota, **nessun check**.
  Cliente attivo con secret non configurato = chat aperta a chiunque conosca lo slug
  e sappia inviare un POST. *Stessa logica anche in* `whatsapp.py:802-803` (reset session).
  *Fix:* invertire — `if not expected: raise 503`.
  *Effort:* 15 min.

- **`migrations/versions/001_initial_schema.py:27-30` — Password DB hardcoded**
  ```sql
  CREATE ROLE voxora_app LOGIN PASSWORD 'change_in_production';
  ```
  Se la migration gira su un DB nuovo (es. ricreare prod, recovery), si finisce
  con la password letterale `'change_in_production'`. È in chiaro nel sorgente — appena
  fate `git init` finisce su GitHub.
  *Fix:* prendere la password da env var (`os.getenv("VOXORA_APP_DB_PASSWORD")`) e
  far fallire la migration se assente. Oppure spostare la creazione ruoli fuori da
  Alembic, dentro un job di provisioning Terraform/Bicep.
  *Effort:* 2 h (con test).

- **`.env` in repo locale contiene segreti production-grade** (Twilio token + Cal.com
  live key, vedi sopra). `.gitignore` lo esclude correttamente, ma:
  1. Token sono comunque vivi sul filesystem;
  2. Un singolo `git add -f` accidentale è sufficiente.
  *Fix:* (a) ruotare ora i 2 secret sui rispettivi provider; (b) verificare che
  nessun macro/IDE faccia auto-staging di `.env`; (c) prima di `git init` rimuovere
  i valori e tenere solo placeholder.
  *Effort:* 1 h (rotazione + verifica).

### ALTA

- **`whatsapp.py:248-256` — `_intercept_automated_reply` senza filtro `tenant_id`**
  Query: `Booking.patient_phone == from_number` AND `reminder_sent_at` AND
  `status==confirmed` AND `start_iso_utc > now`. Cross-tenant. Se lo stesso
  paziente ha 2 tenant attivi e risponde "1" su WhatsApp B, conferma il booking
  di A. Inoltre `get_session()` non passa `tenant_id` ⇒ **RLS non attiva**.
  *Fix:* derivare il tenant dal `phone_number_id` Meta (già fatto poco dopo nel
  codice) **prima** di intercettare, e filtrare anche per `tenant_id`.
  *Effort:* 1 h.

- **`reminder.py:252-262` — `_process_reply` stesso problema**
  Filtra solo per `patient_phone` e `status=confirmed`. Multi-tenant non isolato.
  *Fix:* aggiungere `tenant_id` al filtro. Ma il job è chiamato senza tenant
  context; bisogna propagarlo dal webhook che ha già risolto il tenant.
  *Effort:* 2 h (cambia anche signature di `process_reminder_confirmation`).

- **`chat.py:333-464` — Web cancel_booking senza filtro phone**
  L'endpoint `/v1/chat/message` accetta `patient_phone` opzionale nel body
  (`ChatRequest.patient_phone`). Tuttavia in `chat.py:433` si chiama
  `_execute_tool(tool_name, tool_input, tenant, req.session_id)` —
  **`from_phone` non viene passato**. In `_execute_tool` (line 609) il parametro
  `from_phone` arriva quindi `None`, e in `_tool_cancel_booking` (line 970-971) il
  filtro `Booking.patient_phone == from_phone` viene **saltato**: chiunque può
  cancellare il booking di chiunque conoscendone il nome.
  *Fix:* in `chat_message` passare `from_phone=req.patient_phone` a
  `_execute_tool`. Tre righe di codice, prevenzione di un bug grosso.
  *Effort:* 30 min + test.

- **`db.py:117-118` — SQL injection teorica su `tenant_id`**
  ```python
  await session.execute(text(f"SET LOCAL app.tenant_id = '{tenant_id}'"))
  ```
  Il commento giustifica con «UUID dal nostro DB, sicuro». Vero finché
  `tenant_id` è un `uuid.UUID`. Ma il type hint è `uuid.UUID | None` non runtime
  enforcing — se mai dovesse arrivarci una stringa user-controlled (regression
  futura, test che passano `str` invece di `UUID`), è SQL injection diretta in
  ogni chiamata RLS-aware.
  *Fix:* validare esplicitamente `if not isinstance(tenant_id, uuid.UUID): raise`.
  Costa nulla.
  *Effort:* 10 min.

- **`admin.py:769-789` — `submit_intake` PUBLIC, scrive in DB e accetta `cal_api_key`**
  Endpoint pubblico (no auth, solo rate limit IP) che inserisce in `admin_intakes`
  un record JSONB **contenente `cal_api_key`**. Il segreto Cal.com finisce in chiaro
  in PostgreSQL, non in Key Vault, e ci resta finché un admin non clicca "approva".
  Inoltre `list_intakes` (line 791-804) e `list_pending_clients` lo restituiscono
  via JSON al frontend admin.
  *Fix:* (a) **mai accettare `cal_api_key` in form pubblico**: chiedere al cliente di
  fornirlo via canale autenticato (call con commerciale, paste in admin); (b)
  introdurre un honeypot field e/o rate-limit più stretto sull'IP per questo path
  specifico (oggi 100 req/min sono molti).
  *Effort:* 2 h.

- **`retell.py:148` — `TEST_TO_NUMBER` come fallback in produzione**
  Se `req.call.to_number` è vuoto (web test call), si usa `settings.test_to_number`.
  In `.env` è `+393383085837`. Se questa env var rimane settata in prod, qualsiasi
  web test call instrada al tenant associato a quel numero. Backdoor implicita.
  *Fix:* rifiutare hard se in `is_production` e mandare 400.
  *Effort:* 15 min.

- **`webhooks.py:132-161` — Owner approval token in URL GET**
  Token URL-friendly (32 byte b64) viene loggato in: access log Azure Container
  Apps, eventuale Sentry breadcrumb, browser history del titolare. Un attaccante
  con accesso ai log può approvare/rifiutare prenotazioni nel finestra di 2h.
  *Fix:* singolo POST con token in body + page intermedia. Per ora accettabile
  ma flaggato.
  *Effort:* 4 h (richiede pagina di conferma HTML).

- **`chat.py:1164-1203` — `/v1/chat/config/{slug}` pubblico, niente auth**
  Espone tenant name, business_type, services, greeting per qualsiasi slug.
  Permette enumeration ed scraping concorrenza.
  *Fix:* bastava limitare via CORS strict + secret X-Voxora-Chat-Secret. Per
  pilota: aggiungere check origin Referer.
  *Effort:* 30 min.

### MEDIA

- **CORS**: `main.py:107-113` — `allow_credentials=False`, OK. Default origins
  `localhost:3000/8080` (`config.py:112`). In prod va popolato `CORS_ORIGINS` env
  con dominio reale del widget. Mancato override = widget bloccato.
  *Fix:* aggiungere check fail-fast in lifespan: «if is_production and not cors_origins → raise».

- **Rate limit middleware**: `main.py:132-138` estrae `to_number` da
  `data.get("call", {}).get("to_number")`. È payload Retell-specific. **WhatsApp
  webhook non passa di lì** (payload è `{entry: [{changes: [{value: {messages…}}]}]}`).
  Risultato: tenant rate-limit (30/min) **non si applica al canale WhatsApp**.
  Solo il rate IP (100/min) lo protegge, ma WhatsApp arriva da IP Meta condivisi
  ⇒ shared bucket inutile. Su WhatsApp esiste solo il rate limit per `from_number`
  (60/h, `whatsapp.py:67`).
  *Fix:* rate-limit per `phone_number_id` (= tenant) anche su `/v1/whatsapp/webhook`.

- **PII in messaggio owner approval**: `reminder.py:218-219` aggiunge
  `\n📞 Tel. paziente: {patient_phone}` al messaggio inviato all'owner. Se
  `tenant.owner_phone` è errato (typo onboarding), leak verso terzo. Accettabile
  se onboarding è verificato.

- **PII su Google Calendar**: `scheduler.py:452-457` scrive
  `summary: "Prenotazione: {patient_name}"`. PII in Google. Da menzionare in
  privacy policy + tenant deve avere DPA con Google. Erasure non rimuove (vedi STEP 6).

### BASSA

- **Risposte 500 generiche**: `main.py:222-232` ritorna `{"detail": "An unexpected
  error occurred. The issue has been logged."}`. OK. `repr(exc)` viene loggato — se
  un'eccezione include un secret nel messaggio, lo logghiamo. La PII redaction copre
  i pattern comuni ma non, ad esempio, una chiave Anthropic concatenata a stringhe.

- **`admin.py:34-43` — admin secret == chat secret**: comodo per v1 ma mescola due
  domini di trust. Se chat secret leaka (sta dentro un widget JS pubblico) leakate
  anche admin. Splittare prima del 2° tenant.

---

## STEP 3 — Bug architetturali e race condition

### CRITICA

- **TOCTOU race su `reserve_slot`** (`chat.py:746-779`, `retell.py:535-558`)
  Sequenza: (1) `check_slot_available()` query SELECT, (2) IF free THEN
  INSERT Reservation. **Niente lock DB tra le due fasi.**
  Due chiamate concorrenti per lo stesso slot superano entrambe il check
  prima che una delle due faccia commit. Risultato: due Reservation attive
  sullo stesso slot, e poi due Booking confermati. Reale, riproducibile in load test.
  *Fix:* opzioni — (a) `INSERT … ON CONFLICT DO NOTHING` con UNIQUE constraint
  su `(tenant_id, start_iso_utc)` parziale `WHERE status='active' AND expires_at>now`;
  (b) `SELECT … FOR UPDATE` sulla riga di `tenant_schedules` come advisory lock;
  (c) `pg_advisory_xact_lock(hash(tenant_id, slot_start))`.
  Personalmente sceglierei (c): zero schema change, una riga di SQL.
  *Effort:* 3 h con test di concorrenza.

- **Idempotency key collisione su retell create_booking** (`retell.py:650`)
  `idempotency_key = f"booking:{session_id}"` con `UNIQUE` constraint a DB. Se
  Retell ritenta la stessa tool call per timeout (10s), il secondo INSERT fallisce
  con `IntegrityError`, propagato come 500 generico, e Sofia dice al paziente
  "errore tecnico". *In `chat.py:856` il problema è risolto* aggiungendo un
  suffisso UUID — ma allora **non è più idempotente**, è solo unique. Decidere
  un comportamento e applicarlo a entrambi.
  *Fix consigliato:* idempotency key derivato da `(session_id, reservation_id)`
  e gestire l'`IntegrityError` come "booking già creato, recuperalo e ritorna".
  *Effort:* 2 h.

### ALTA

- **Tool dispatch duplicato chat ↔ retell** (`chat.py:584-624` vs `retell.py:185-205`)
  Stessi tool, due implementazioni divergenti per: idempotency_key, propagazione
  `from_phone`, gestione errori. WhatsApp riusa l'engine di chat
  (`whatsapp.py:427`). Quindi **due strade**: chat+whatsapp insieme, retell da
  solo. Bug fix da applicare due volte.
  *Fix:* estrarre `app/services/sofia_tools.py` con un dispatcher unico parametrizzato
  per canale. Refactor importante (1-2 giorni) ma riduce i bug del 50%.
  *Effort:* 2 giorni.

- **`asyncio.create_task` fire-and-forget non tracciati** (`whatsapp.py:200-210`)
  Per ogni messaggio in arrivo si fa `asyncio.create_task(_process_and_reply(...))`
  senza salvare il task, senza limite di concorrenza, senza shutdown handling.
  Se al deploy il container cade durante una task pendente: messaggio perso
  silenzioso. Se arriva un burst di 1000 messaggi: 1000 task, 1000 chiamate Claude
  in volo, costo amplificato.
  *Fix:* usare arq `enqueue_job("process_whatsapp_message", payload)` per
  processare nel worker. Già esiste l'infrastruttura. Bonus: retry e DLQ gratis.
  *Effort:* 4 h.

- **Loop agentivo Claude con `max_iterations` ma senza guard di tipo end_turn**
  (`chat.py:413` cap=6, `whatsapp.py:442` cap=5). Se Claude continua a generare
  tool_use loop dopo le N iterazioni, esce con messaggio "errore tecnico"
  (`chat.py:455-456`). Cap fa il suo lavoro. Ma: nessun monitoraggio
  "iterazioni medie per turno" → se arriva un cliente con prompt complesso e
  tutti i turni saturano il cap, costa il triplo del normale e nessun alert.
  *Fix:* loggare `iter_count` nel log `claude_api_call` (già esiste line 533-545)
  e alertare se p95 > 3.
  *Effort:* 30 min.

- **`asyncio.gather` su SQLAlchemy AsyncSession singola** (`scheduler.py:121-123`)
  Le 4 query (`sched_q, booking_q, block_q, reservation_q`) sono `session.execute(...)`
  raccolti senza await e poi `gather`. SQLAlchemy AsyncSession **non è safe per
  concurrent execution** — la doc esplicitamente dice "one async task at a time".
  In pratica oggi funziona perché asyncpg serializza le query sulla stessa
  connessione, ma è UB. Errore tipico al primo upgrade SQLAlchemy.
  *Fix:* o `await` sequenziale (probabilmente la differenza è < 5ms), o aprire
  4 sessioni separate con `gather`.
  *Effort:* 30 min.

### MEDIA

- **Health/Ready non testa Redis** (`health.py:43-66`)
  `/ready` controlla solo `SELECT 1` su DB. Se Redis è giù: rate limiting
  fallisce-open silenziosamente (`redis_client.py:85-88`), idempotency
  rotta, sessioni WhatsApp perse — ma `/ready` ritorna 200 e ACA continua a
  inviare traffico.
  *Fix:* aggiungere `r.ping()` con timeout 1s.
  *Effort:* 15 min.

- **Tenant cache in-process non distribuita** (`services/tenant.py:79`)
  `_cache: dict` per worker. Con 3 worker ACA, dopo `invalidate_tenant_cache`
  via PATCH admin, **2 worker su 3 continuano a leggere config vecchia per 60s**.
  Nuova prenotazione su tenant aggiornato può andare al business_type vecchio.
  *Fix:* (a) ridurre TTL a 10s (semplice); (b) Redis pub/sub per invalidation
  (corretto). Per pilota basta (a).
  *Effort:* 5 min vs 4 h.

- **Connessione Redis usa-e-getta in `whatsapp.py`** (riga 649-652, 700-703,
  711-715, 733-739) e `admin.py` (650, 679). Ogni operazione apre una nuova
  connessione TCP. Su Upstash con TLS handshake: ~50ms latency aggiuntiva.
  Esiste già `app/core/redis_client.py:get_redis()` shared. Va riusato ovunque.
  *Effort:* 1 h.

- **Tool error swallowing**: `chat.py:622-624` e `retell.py:171-178` catturano
  *qualsiasi* eccezione e rispondono "errore tecnico". OK come UX, ma niente
  Sentry capture. Se Anthropic ritorna `400 invalid_request` per tool schema
  malformato, lo perdiamo nel rumore.
  *Fix:* `sentry_sdk.capture_exception(exc)` prima del return. Il decoratore
  Sentry FastAPI lo fa per le HTTPException ma non per le tool errors interne.
  *Effort:* 30 min.

---

## STEP 4 — Performance e costi

### Anthropic / Claude

- **Prompt caching configurato correttamente** (`chat.py:485-503`):
  `cache_control: ephemeral` su system + sull'ultimo tool. ✅
  Cache hit dal 2° turno della stessa sessione (TTL 5 min Anthropic).
  Il log strutturato `claude_api_call` (line 533-545) traccia
  `cache_read_input_tokens` e `cache_creation_input_tokens` — buono per
  monitoring. **Verificare in prod che `cache_read_tokens / input_tokens > 0.7`
  dopo il 1° turno.** Se no, indagare TTL o instabilità system prompt.

- **WhatsApp usa modello DIVERSO da chat** (`whatsapp.py:63`):
  `CHAT_MODEL = "claude-sonnet-4-5"` hardcoded. `chat.py:52` usa
  `settings.chat_model` (default `claude-sonnet-4-6`). Se settate
  `CHAT_MODEL=…` in env, **WhatsApp lo ignora**. Operativamente confondente.
  *Fix:* whatsapp.py importa `from app.routers.chat import CHAT_MODEL`.
  *Effort:* 5 min.

- **Tool description verbose**: `TOOLS` in chat.py contiene description italiane
  lunghe (~80 token l'una × 6 tool = ~500 token costanti per turno). Cacheati,
  ma il primo turno paga. Acceptable se il caching funziona.

### Database

- **N+1 in `admin.py:list_tenants`** (line 941-945):
  ```python
  for c in clients:
      svcs = (await session.execute(select(Service)…
  ```
  `for client in clients: SELECT services WHERE tenant_id=client.id`. Con 50
  tenant, 51 query. Per ora innocuo (admin endpoint, basso traffico) ma quando
  i tenant crescono si nota.
  *Fix:* `selectinload(Client.services)` o singola query con outerjoin.
  *Effort:* 30 min.

- **Indice mancante su `Booking.patient_phone`**:
  Query usate cross-tenant in: `admin.py:120-127` (erasure), `reminder.py:255`,
  `whatsapp.py:250`, `chat.py:1121`. Tutte filtrano `patient_phone == X` senza
  `tenant_id` (e quando c'è, è in indice composito `ix_bookings_status`).
  Su Booking di 100k+ righe → seq scan.
  *Fix:* `CREATE INDEX CONCURRENTLY ix_bookings_patient_phone ON bookings(patient_phone) WHERE patient_phone IS NOT NULL;`
  *Effort:* 30 min (migration).

- **`ix_bookings_reminder` `(reminder_sent_at, status, start_iso_utc)`**:
  Il reminder dispatch query filtra `reminder_sent_at IS NULL`. Postgres
  usa l'indice solo se prima colonna è non-null o partial. **Indice
  parziale** `WHERE reminder_sent_at IS NULL` sarebbe ~100× più piccolo.
  *Effort:* 30 min.

- **In-memory rate cache su funzione**: `chat.py:347-359` salva
  `chat_message._rate_cache` come attributo della funzione. Funziona ma:
  (1) per worker; (2) al restart si perde; (3) growht non garbage-collected
  (la pulizia `_cache = {k: v for k, v if …}` va in O(N) per ogni request).
  *Fix:* affidarsi al rate limit Redis nel middleware, eliminare questo cache.
  *Effort:* 30 min.

### Workers Arq

- **No DLQ**: `registry.py:167` `max_tries=3`. Dopo 3 fallimenti, il job sparisce.
  Per `outbound_dispatch` esiste retry custom in DB (status=failed) che è OK.
  Ma per `waitlist_check`, `process_reminder_confirmation`, ecc. — failure silenzioso.
  *Fix:* `on_job_failure` callback che logga su Sentry + tabella `failed_jobs`.
  *Effort:* 2 h.

- **`outbound_dispatch` cron ogni 2 min**: query `LIMIT 50`. Se accumulano > 50
  msg/2min (es. waitlist trigger massiccio), si forma una coda crescente.
  Probabilmente non un problema con 1 cliente, ma da rivedere a 10 tenant.

- **`enqueue_job` apre Redis pool nuovo ogni volta** (`registry.py:191-195`):
  Una `arq.create_pool()` + `aclose()` per ogni job enqueued. Anti-pattern.
  *Fix:* singola pool al startup app.
  *Effort:* 1 h.

---

## STEP 5 — Disomogeneità e debito tecnico

- **24 file `.bak.*`** in `app/routers/` e `app/services/`. Es:
  ```
  chat.py.bak.fix123, chat.py.bak.fixh, chat.py.bak.fixp, chat.py.bak.fixqr, chat.py.bak.fixs
  whatsapp.py.bak (×7 versioni)
  sofia_persona.py.bak (×9 versioni!)
  main.py.bak.fixu
  ```
  Sintomo di un workflow di edit "salva-prima-di-toccare" senza version control.
  Vanno eliminati prima di `git init` altrimenti finiscono nel primo commit.
  *Fix:* `find . -name "*.bak*" -delete` (dopo `git init` per averli almeno in stash).
  *Effort:* 5 min.

- **Codice duplicato chat/retell/whatsapp**: vedi STEP 3. WhatsApp importa
  `_call_claude` e `_execute_tool` da chat.py (`whatsapp.py:427`). Buon riuso
  parziale, ma il dispatch retell è sua copia indipendente.

- **Naming inconsistente**:
  - `from_number` (Retell), `patient_phone` (Chat, Booking, WhatsApp), `caller_id`
    (in commento). Ogni canale chiama il numero del paziente diversamente.
  - `to_number` vs `display_number` vs `phone_number_id` (Meta) vs `whatsapp_number`
    (Client model) — riferiti tutti a numeri tenant, in 4 modi diversi.
  *Fix:* glossario documentato + helper `Client.tenant_phone()` astratto.
  *Effort:* 4 h refactor.

- **Twilio LEGACY ma ancora cablato**: `app/core/security.py:101-136`
  `verify_twilio_signature`, `webhooks.py:166-223` `twilio_webhook`,
  `services/twilio.py` (referenziato da conftest.py:175). Se Twilio non si usa
  più, decommissionare. Costa entropy.

- **Cal.com LEGACY ma ancora cablato**: `webhooks.py:38-127` riceve eventi Cal.
  `services/cal.py` (referenziato in conftest.py:144). `services/cal_event_type_id`
  ancora richiesto in `OnboardingRequest`. Migration 011 dichiara `internal_scheduler`
  che lo sostituisce. Confusione operativa.
  *Fix:* file plan migrations + rimozione codice Cal nel pilota+1.

- **`.env.example` riferisce ancora Twilio + Cal.com** come setup attivi
  (line 33-50). Va aggiornato con Meta WhatsApp Cloud, Anthropic, Google OAuth.

- **Funzioni lunghe candidate a refactor**:
  - `sofia_persona.build_system_prompt` (~330 righe) — accettabile come prompt
    template ma andrebbe in template file `.txt`/`.j2`.
  - `admin.py:_handle_get_client_config` (`retell.py:281-405`, ~125 righe).
  - `retell.py:_handle_create_booking` (~160 righe) — split notification logic.
  - `whatsapp.py:whatsapp_incoming` (~110 righe nested for loops) — estrarre
    handler per evento.

- **`TEST_TO_NUMBER` duplicato in `.env`** (riga 23 e 24). Cosmetic ma sintomo.

- **`__init__.py` di `app/` contiene solo `# noqa: D104` (13 byte)** — OK.

---

## STEP 6 — Operatività e GDPR

### Docker / deploy

- **Multi-stage build con uv** ✅, **non-root user** ✅ (`Dockerfile:30-32`),
  **healthcheck** ✅ (`Dockerfile:65-66`), **versioni dep pinnate** ✅
  (`pyproject.toml:6-31`). Buon livello.

- **Healthcheck Dockerfile usa `curl -f /health`** (`Dockerfile:66`). OK ma
  `/health` non testa nulla di reale. Per ACA liveness probe va bene; per
  readiness ACA dovrebbe puntare a `/ready` — verificare la config Container Apps.

- **`apt-get upgrade -y` nello stage runtime** (`Dockerfile:32-37`). Fa un
  re-build dell'immagine reproducibile? Dipende dalla versione `python:3.12-slim`
  pullata. Se volete bit-exact, sostituite con `--no-upgrade` e gestite CVE
  con scheduled rebuilds. Per ora OK.

### Migrations

- **Tutte hanno `def downgrade`** ✅. Verificato con grep (15/15).

- **Migration 001 password hardcoded**: vedi STEP 2.

- **Migration 006 è `seed_demo`**: verificare che NON giri in produzione
  (presumibilmente dipende da `revision`). Se è incluso nel chain `head`
  per default, in prod create demo data → flaggare.

### Backup / DR

- **Non documentato nel codice** (atteso, infra fuori dal codice). RUNBOOK.md
  esiste — non ispezionato. Con il pilota va validato:
  1. Azure Postgres Flexible Server PITR enabled (default 7 giorni)?
  2. Test di restore mai fatto?
  3. Redis Upstash è ephemeral — perdere Redis significa: sessioni WA perse,
     idempotency rotta, rate limit reset. Accettabile? Se sì, documentarlo.

### GDPR — Right to erasure

- **`/v1/admin/erasure` (admin.py:78-170) è incompleto**. Anonimizza
  `Booking.patient_name` + `patient_phone` (SHA256) e cancella `WaitlistEntry`.
  **NON tocca:**
  | Tabella / sistema | Stato dopo erasure | Impatto |
  |---|---|---|
  | `reservations` | Restano session_id e tempistica | Orfani harmless ma PII residuale via session_id |
  | `outbound_messages` | `body` contiene nome/data, `to_phone` chiaro | Leak diretto in DB |
  | Eventi Google Calendar | Rimangono con `summary: "Prenotazione: {nome}"` | PII su Google indefinita |
  | Sessioni WhatsApp Redis (`wa:session:*`) | Hash del numero come key, ma history JSON ha messaggi del paziente | Leak per 30 min finché TTL |
  | Log structlog | PII redaction regex copre numeri/email; nomi di battesimo NO | `patient_name="Mario Rossi"` può essere stato loggato in eccezioni |
  | `admin_intakes` | Contiene `referente_telefono`, `studio_telefono` (titolare!) | Erasure di un titolare non implementata |
  | `pending_clients` Redis | Stesso payload | TTL 30 giorni |

  *Fix:* l'endpoint deve diventare un workflow:
  1. Anonimizza Booking (già fatto)
  2. DELETE FROM reservations WHERE session_id IN (subquery)
  3. UPDATE outbound_messages SET body='[ERASED]', to_phone='[ERASED]'
  4. Per ogni booking con `external_booking_uid` non-VX: chiamare
     `delete_booking_from_google_calendar`
  5. Pulizia Redis: `SCAN MATCH wa:session:*` filtrato per hash del numero
  6. Per i log: documentare che la PII redaction è best-effort e che logs > N giorni
     sono purgati da `data_retention` job (verificare).

  *Effort:* 1-2 giorni con test end-to-end.

- **`data_retention` cron** (`workers/data_retention.py`, `registry.py:108-121`)
  Esiste e gira ogni notte 03:30 UTC. Anonimizza booking > 2 anni.
  *Da verificare:* tocca anche `outbound_messages`? Reservation > 7 giorni?
  Log Azure?

### Rate limit su `/v1/whatsapp/webhook`

- È applicato solo per IP (100/min, condiviso Meta). Tenant rate non si applica
  (vedi STEP 2). Endpoint pubblico. Spam vector.
  *Fix:* prima di ogni `asyncio.create_task`, verificare un rate limit per
  `phone_number_id` (= tenant). 60 messaggi/ora già esiste in
  `_check_rate_limit` ma è per `from_number` (paziente).

---

## Tabella priorità di intervento

### Da fare PRIMA di accendere il primo cliente (settimana di review)

| # | Issue | Severità | File | Effort |
|---|---|---|---|---|
| 1 | Rotare Twilio + Cal.com secret in `.env` | CRITICA | `.env` | 1 h |
| 2 | Webhook fail-open → fail-closed in prod | CRITICA | whatsapp.py:776, retell.py:104, webhooks.py:51,180, chat.py:103 | 1 h |
| 3 | Filtro `tenant_id` in `_intercept_automated_reply` e `_process_reply` | CRITICA | whatsapp.py:248, reminder.py:252 | 3 h |
| 4 | Race condition slot reservation con advisory lock | CRITICA | scheduler.py + chat.py + retell.py | 3 h |
| 5 | Rimuovere password hardcoded da migration 001 | CRITICA | migrations/001 | 2 h |
| 6 | Propagare `from_phone` in chat.py `_execute_tool` | ALTA | chat.py:433 | 30 min |
| 7 | Idempotency key retell.py — gestire IntegrityError | ALTA | retell.py:650 | 2 h |
| 8 | Rimuovere 24 file `.bak.*` PRIMA di `git init` | ALTA | varie | 5 min |
| 9 | `git init` con `.gitignore` verificato + commit iniziale | ALTA | repo | 30 min |
| 10 | `submit_intake` non accetta più `cal_api_key` in payload | ALTA | admin.py:769 | 2 h |
| 11 | `/ready` testa Redis | MEDIA | health.py | 15 min |
| 12 | Background task WhatsApp → arq enqueue | ALTA | whatsapp.py:200 | 4 h |
| 13 | Verificare test base passino (oggi non gira CI) | MEDIA | tests/ | 1 h |
| 14 | Rate limit per `phone_number_id` su WhatsApp webhook | MEDIA | main.py o whatsapp.py | 1 h |

**Totale: ~20-25h di lavoro = 2-3 giorni focused.**

### Da fare nelle prime 2 settimane di pilota

| # | Issue | Severità | Effort |
|---|---|---|---|
| 15 | Erasure GDPR completo (Reservation, outbound, Google Cal, Redis) | ALTA | 1-2 gg |
| 16 | Refactor tool dispatch unico chat/retell/whatsapp | ALTA | 2 gg |
| 17 | Owner approval token via POST + pagina conferma | ALTA | 4 h |
| 18 | DLQ Arq + Sentry capture su tool error | MEDIA | 4 h |
| 19 | Tenant cache invalidation distribuita (TTL 10s o pubsub) | MEDIA | 30 min |
| 20 | Riusare shared Redis client ovunque | MEDIA | 2 h |
| 21 | `asyncio.gather` su sessions separate in scheduler | MEDIA | 1 h |
| 22 | Validare UUID type in `db.get_session` | MEDIA | 10 min |
| 23 | Indice `bookings.patient_phone` partial | MEDIA | 30 min |
| 24 | Indice partial su `bookings.reminder_sent_at IS NULL` | MEDIA | 30 min |
| 25 | Test integrazione: chat agentic loop, race reserve, erasure | ALTA | 2 gg |
| 26 | Decommissioning Twilio + Cal.com (router e service) | MEDIA | 1 gg |

### Da fare prima del 2° cliente

| # | Issue | Effort |
|---|---|---|
| 27 | Splittare admin secret da chat secret | 1 h |
| 28 | Glossario naming + helper Client.tenant_phone | 4 h |
| 29 | `chat_config` con check origin/secret | 30 min |
| 30 | Logging iter_count Claude + alert p95 > 3 | 30 min |
| 31 | Aggiornare `.env.example` + togliere riferimenti legacy | 1 h |

---

## Cosa è fatto bene — da preservare

Lista non esaustiva, ma sono i pattern solidi su cui si appoggia il sistema:

- **HMAC verification function (`core/security.py:verify_retell_signature`)** —
  fatta correttamente: timestamp tolerance, `compare_digest`, hex case-insensitive.
  Coperta da 8 unit test (`tests/unit/test_security.py`). Quando estendete agli
  altri provider, replicate questo pattern.

- **PII redaction processor (`core/logging.py:24-57`)** — regex per phone E.164 +
  italiani, email, e set esplicito di campi sensibili (`token`, `secret`,
  `patient_name`, `patient_phone`, `cal_api_key`…). Buon design defensivo.
  Va esteso con nomi di battesimo italiani comuni come prossimo step.

- **RLS PostgreSQL** abilitato e forzato (`migrations/001:81-82, 110-111, 158-159`)
  su `services`, `reservations`, `bookings`. Policy `tenant_isolation` corretta.
  Ruoli `voxora_app` (con RLS) e `voxora_admin` (bypass per migrations) ben
  separati. Architettura giusta — solo password va sistemata.

- **Prompt caching Anthropic configurato giusto** (`chat.py:485-503`):
  cache_control sia su system che su ultimo tool, header
  `anthropic-beta: prompt-caching-2024-07-31`. Log strutturato `claude_api_call`
  con `cache_read_input_tokens` e `duration_ms`. Pronto per analisi costi.

- **Internal scheduler** (`services/scheduler.py`) ben strutturato: weekly
  `tenant_schedules` + busy intervals (bookings + reservations + blocked) +
  generazione slot. Sostituisce Cal.com con logica pulita. Phase 2 Google
  Calendar sync già abbozzato.

- **Stack async coerente**: FastAPI + asyncpg + httpx + arq + redis.asyncio. Niente
  blocking I/O sparso. NullPool con PgBouncer in prod (`db.py:52`).

- **Migrations Alembic ordinate**: 15 migrations, naming sensato `NNN_what.py`,
  ognuna con downgrade. Indici composti ragionati su `bookings`. Estensioni
  pgcrypto + uuid-ossp + pg_trgm.

- **Sofia persona engine** (`services/sofia_persona.py`): 21 settori con regole,
  vocabolario, alias. Channel-aware (voce/chat/whatsapp). Centralizzato in un
  modulo. Quando aggiungerete settori, il pattern è già pronto.

- **Tenant resolver con cache 2-livelli**: in-process L1 + DB L2. TTL configurabile.
  Funzione `invalidate_tenant_cache` esposta agli endpoint admin. (Manca solo
  invalidation distribuita.)

- **Owner approval tokens random URL-safe** (`secrets.token_urlsafe(32)` in
  retell.py:632 e chat.py:834) e con scadenza configurabile per tenant. Mai
  riusati post-cancellazione (`webhooks.py:158`).

- **Idempotency su create_booking**: anche se chat.py e retell.py hanno
  approcci diversi, entrambi hanno una strategia. Va solo armonizzato.

- **Logging strutturato** con correlation_id propagato (`main.py:189-192`),
  `X-Correlation-ID` echo header, request duration tracking. Pronto per
  Application Insights / Sentry breadcrumbs.

- **Multi-stage Docker** con uv + non-root user + pinned versions. Niente
  buildkit hack o COPY ricorsivi pericolosi. Healthcheck integrato.

- **Sentry init non-fatale** se DSN vuoto (`main.py:51-58`). `send_default_pii=False`.

- **Rate limit middleware** (`main.py:117-183`) con sliding window Redis,
  tenant-level + IP-level, retry-after header. Solido come base — va solo
  esteso al canale WhatsApp.

- **Modello dati pulito**: `Booking` con campi minimi (GDPR data minimization),
  `Reservation` separata da `Booking`, status enum semantici, timestamp
  consistenti `start_iso_utc`/`end_iso_utc`, channel tracking.

---

## Note finali

Il rischio più alto al pilota **non è tecnico** ma operativo: il pattern
"fail-open se secret manca" combinato con "tutte le env var sono opzionali con
default vuoto" significa che basta una env var dimenticata nel deploy ACA per
aprire un buco. Aggiungete una validazione startup-time:

```python
# app/main.py lifespan, prima di yield
if settings.is_production:
    required = ["meta_wa_app_secret", "retell_webhook_secret",
                "voxora_chat_secret", "anthropic_api_key", "database_url"]
    missing = [k for k in required if not getattr(settings, k)]
    if missing:
        raise RuntimeError(f"Production missing secrets: {missing}")
```

15 minuti di codice, vi salva da 15 categorie diverse di incidenti.

— *Review chiusa. Buon pilota.*
