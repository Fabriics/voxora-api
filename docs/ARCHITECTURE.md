# Voxora — Architettura

_Ultimo aggiornamento: 21 aprile 2026_

## In una frase

Voxora è un receptionist AI multi-tenant: una FastAPI su Azure Container Apps
che riceve eventi da Retell (voce) e Meta WhatsApp Business (chat), usa Claude
Sonnet 4.6 per ragionare, uno scheduler interno per gestire la disponibilità,
e scrive tutto su Postgres. Un worker Arq gestisce i job in background
(reminder, feedback, approvazioni).

Sofia è il persona name dell'agente — lo stesso stack, stessa pipeline, per
tutti i tenant. In futuro nasceranno altri agent verticali (estetica, ristoranti).

## Topologia

```
                 ┌──────────────┐         ┌──────────────┐
   chiamata ───▶ │  Retell AI   │──webhook─▶│  Voxora API  │
    voce         │  (voice)     │         │  (FastAPI)   │
                 └──────────────┘         │              │
                                          │  Claude 4.6  │───▶ Anthropic
   WhatsApp  ──▶ Meta Cloud API ─webhook─▶│  ElevenLabs  │───▶ via Retell
                                          │              │
                                          └──────┬───────┘
                                                 │
                  ┌──────────────────────────────┼──────────────┐
                  ▼                              ▼              ▼
           Azure Postgres              Redis (Upstash)    Azure Key Vault
           (RLS multi-tenant)          (queue + cache)    (secrets)
                  ▲                              ▲
                  │                              │
                  └───────────┬──────────────────┘
                              │
                       ┌──────┴──────┐
                       │ Arq worker  │  (stesso container, entry-point diverso)
                       │  • reminder │
                       │  • feedback │
                       │  • waitlist │
                       │  • approval │
                       └─────────────┘
```

## Componenti

### API FastAPI (`voxora-api-prod`)

Container Azure in Italy North, Python 3.12. Tutto il codice in `app/`.
Entry point: `app/main.py`. Gira con Uvicorn.

Router attivi:
- `health` — liveness + readiness
- `retell` — tool calls in arrivo da Retell (voice flow)
- `whatsapp` — webhook Meta Cloud API
- `chat` — endpoint autenticato per chat sul sito o test (`/v1/chat/message`)
- `admin` — panel operativo (dashboard, tenant CRUD, intake review, checklist)
- `webhooks` — webhook owner approval (pulsanti sì/no su WhatsApp)
- `preview_chat` — pubblico rate-limited, fa provare Sofia al cliente
   prima dell'attivazione senza creare tenant nel DB

Auth:
- `X-Voxora-Admin-Secret` per `/v1/admin/*`
- `X-Voxora-Chat-Secret` per `/v1/chat/*`
- HMAC Retell verificato su `/v1/retell/tool`
- Meta signature verificato su `/v1/whatsapp/*`

### Worker Arq (`voxora-worker-prod`)

Stessa immagine Docker, entry point diverso. 19 funzioni + 7 CRON.
Non espone HTTP. Consuma da Redis, scrive su Postgres.

CRON attivi:
- `reminder_dispatch` — cerca booking con appuntamento 24h+ e manda WhatsApp
- `auto_cancel_no_confirm` — cancella booking con approvazione titolare scaduta
- `feedback_dispatch` — manda link recensione 2-48h dopo appuntamento confermato
- `cleanup_idempotency` — pulizia chiavi idempotency scadute
- `data_retention` — cancellazione dati oltre retention policy
- `waitlist_expiry` — scadenze offerte waitlist
- `outbound_dispatch` — coda messaggi uscita (WhatsApp, notifiche)

### Database

Azure Database for PostgreSQL Flexible Server, versione 16, Italy North.
Usa Row-Level Security nativo Postgres per isolamento multi-tenant — ogni
query ha `tenant_id` come filtro implicito via `SET app.tenant_id`.

Tabelle principali:
- `clients` — tenant (il nome "client" è storico, è il cliente B2B che compra Voxora)
- `services` — tipi di appuntamento prenotabile per tenant
- `bookings` — appuntamenti reali
- `reservations` — slot tenuti durante la conversazione (TTL 5 min)
- `admin_intakes` — form di onboarding in pending di approvazione
- `tenant_schedules` — orari di disponibilità settimanale
- `blocked_slots` — slot manualmente bloccati
- `calendar_integrations` — Google Calendar OAuth tokens (cifrati)
- `waitlist_entries` — richieste in lista d'attesa
- `outbound_messages` — coda messaggi uscita
- `idempotency_keys` — chiavi anti-duplicato per webhook

Migrations gestite da Alembic, head attuale `015_context_rules`.
Mai toccare una migration applicata — solo aggiungerne di nuove.

### Cache & Queue

Redis su Upstash Pay-as-you-go. Due usi separati:
- Queue Arq (prefisso `arq:`)
- Cache applicativa (prefisso `voxora:`) — risoluzione tenant by phone

### Secrets

Azure Key Vault `voxora-kv-prod`. Ogni secret ruotabile senza redeploy.
Il container li legge via Managed Identity, mai via file.

Secret chiave:
- `ANTHROPIC_API_KEY` — Claude Sonnet 4.6
- `RETELL_API_KEY` e `RETELL_WEBHOOK_SECRET`
- `META_APP_SECRET` e `META_VERIFY_TOKEN` (WhatsApp)
- `DATABASE_URL` — connessione Postgres
- `REDIS_URL` — Upstash
- `VOXORA_ADMIN_SECRET` — auth admin panel
- `VOXORA_CHAT_SECRET` — auth chat endpoint
- `GOOGLE_OAUTH_CLIENT_ID` / `SECRET` — per Calendar

## Flussi operativi

### 1. Chiamata vocale (voice)

1. Il paziente chiama il numero dello studio
2. Il telefono dello studio inoltra a un numero Retell (codice GSM
   configurato sul telefono del cliente o numero Retell-owned)
3. Retell esegue il Conversation Flow del tenant: chiama `get_greeting` per
   avere la frase di benvenuto, legge verbatim via Welcome Node
4. Il paziente parla. Retell trascrive. Il Conversation Flow decide quali
   tool chiamare (get_availability, reserve_slot, create_booking...)
5. Ogni tool chiama `POST /v1/retell/tool` su Voxora con HMAC
6. Voxora risolve il tenant dal numero chiamato, esegue la logica,
   risponde a Retell con il testo che Sofia dovrà pronunciare
7. Se crea un booking, viene inviato subito WhatsApp di conferma al paziente
   e, se attivo, richiesta approvazione al titolare

### 2. Chat WhatsApp

1. Paziente scrive a un numero Meta WhatsApp Business configurato per il tenant
2. Meta Cloud API manda webhook a `POST /v1/whatsapp/webhook`
3. Voxora autentica HMAC, identifica il tenant dal `phone_number_id` Meta
4. Controlla se il messaggio è una risposta automatica a un reminder
   ("1" per confermare, "2" per cancellare) — se sì processa e risponde
5. Altrimenti passa la conversazione a Claude con il system prompt verticalizzato
   per il settore, arricchito con context_rules del tenant e — se il numero
   è noto — blocco "paziente conosciuto" con storico
6. Claude può usare i tool (stessi del voice) ma in modo sincrono nella risposta

### 3. Reminder bidirezionali

- CRON `reminder_dispatch` ogni 10 min cerca booking confermati che si terranno
  tra 23 e 25 ore e non hanno ancora ricevuto reminder
- Manda WhatsApp template "Domani alle X hai [servizio]. Rispondi 1 per
  confermare, 2 per disdire"
- Se il paziente risponde "1" → `reminder_confirmed_at = now()`, nessun'altra azione
- Se "2" → cambia `status` a `cancelled`, notifica al titolare, libera lo slot

### 4. Feedback post-visita (link recensione)

- CRON `feedback_dispatch` ogni 10 min cerca booking terminati tra 2 e 48 ore fa,
  con `feature_feedback = true` e `google_review_url` configurato
- Manda WhatsApp: "Grazie [nome] per essere stato da [studio]! Se si è trovato
  bene, ci lasci una recensione: [link]"
- Nessun parsing lato Voxora: il paziente clicca e va su Google / Trustpilot / sito

### 5. Riconoscimento paziente ricorrente

- `patient_history.lookup_patient_by_phone(tenant_id, phone)` cerca booking
  passati con quel numero (normalizzando varianti italiane +39/senza prefisso)
- Se trova ≥1 booking confermato non cancellato → costruisce un blocco
  "PAZIENTE CONOSCIUTO" con nome, servizio più recente, eventuale appuntamento
  upcoming, no-show count, feedback medio se <3
- Il blocco viene iniettato nel system prompt di Claude (chat e WhatsApp)
- Per la voce, Retell chiama il tool dedicato `get_patient_context`
  nel Welcome Node e usa il risultato compatto per adattare il saluto

### 6. Context rules (personalizzazione per tenant)

Ogni tenant ha un campo JSONB `context_rules` con tre chiavi:
- `note_operative`: array di stringhe — regole generali ("Chiedi SSN ai nuovi")
- `vincoli_servizio`: array di `{servizio, regola}` — cosa portare / come prepararsi
- `faq`: array di `{domanda, risposta}` — Sofia risponde con queste invece
  di rimandare allo studio

Il modulo `sofia_persona.py` rende questi come sezione "REGOLE STUDIO" nel
system prompt di Claude. Sia chat che WhatsApp.

### 7. Onboarding self-service

1. Cliente apre `intake_wizard.html` (5 step: studio, funzioni, regole,
   tono, riepilogo). Può testare Sofia in anteprima nello step finale tramite
   `/v1/public/preview-chat` (Claude chiamato senza tool, senza DB)
2. Al submit: `POST /v1/admin/intake` → riga in `admin_intakes` con status
   pending
3. Operatore Voxora (tu) apre admin panel, vede la card intake
4. Click "Approva" → `POST /v1/admin/intakes/{id}/approve` → legge i dati,
   costruisce `OnboardingRequest`, invoca `onboard_tenant()` → crea Client +
   Service in DB, applica `context_rules`, feedback flag, URL recensione,
   patient_recognition. Marca intake come `approved`.
5. Tempo totale da firma a Sofia live: meno di 30 min.

## Scelte tecniche e perché

- **Claude Sonnet 4.6** — migliore italiano sul mercato, supporta prompt
  caching che taglia i token input del 90% sul system prompt stabile,
  supporta tool use affidabile. La voce è un settore dove "quasi giusto"
  è "inaccettabile", serve un modello tollerante al rumore della trascrizione.
- **Retell per voce** — gestisce STT + TTS + barge-in + conversation flow.
  Non vogliamo reinventarlo. ElevenLabs "Beatrice" per l'italiano femminile
  naturale.
- **Meta WhatsApp Cloud API** direttamente — niente Twilio intermediario.
  Meno costi, meno latenza, più controllo sui template.
- **Scheduler interno** anziché Cal.com — Cal.com era una buona MVP ma
  il cliente medico italiano vuole orari settimanali semplici, slot bloccati
  manualmente, integrazione Google Calendar. Fare tutto internamente ci dà
  controllo sui costi, sull'UX e sulla privacy (nessun dato paziente verso USA).
- **Postgres con RLS** — multi-tenant reale senza rischiare cross-tenant leak.
  Ogni query imposta `SET app.tenant_id` e le policy RLS filtrano automaticamente.
- **Azure Container Apps** — scaling a zero, scale-out per load, niente
  Kubernetes da gestire. Italy North per compliance dati in UE.
- **Upstash Redis** — serverless, pay-per-request, non serve gestire istanze.

## Ambienti

Un solo ambiente live: **prod** su Azure Italy North.
URL API: `https://voxora-api-prod.nicestone-a725c540.italynorth.azurecontainerapps.io`

Per sviluppo locale c'è `docker-compose.yml` che porta su Postgres + Redis
e la app con reload. Tutti i test unit/integration girano senza dipendenze esterne.

## Monitoring e osservabilità

Oggi minimo:
- Structured logging via structlog (JSON) visibile in Azure Log Analytics
- Health endpoint `/health` per liveness
- Endpoint admin con stats basic (worker status, idempotency hits, ecc.)

Da aggiungere prima del primo cliente:
- Sentry per error tracking applicativo
- Alerting su 5xx sustained e worker queue depth

## Costi stimati per tenant attivo (ordini di grandezza)

Assumendo 100 chiamate/mese, 200 messaggi WhatsApp/mese, 1 studio medico:

- Retell voice: ~0.07-0.10 USD/min → 2-4 EUR/mese (chiamate 1-2 min medie)
- Anthropic Claude: con prompt caching ~0.5-1.5 EUR/mese
- Meta WhatsApp: prime 1000 conversazioni/mese gratis (Business Initiated)
- Azure Postgres + Container Apps + Redis: spalmato su tutti i tenant, ~1-2 EUR/tenant a regime
- ElevenLabs via Retell: già incluso nel costo Retell

**Totale COGS per tenant attivo: 4-8 EUR/mese.** Margine lordo alto con
qualsiasi pricing superiore a 30 EUR/mese.

## Limiti noti e debito tecnico

- Wizard admin interno contiene ancora campi Cal.com (resi opzionali ma
  visibili). Andrà rimosso del tutto quando il flusso "Approve intake"
  sarà l'unico path di onboarding
- `VOXORA_CHAT_SECRET` è unico globale — va reso per-tenant prima di aprire
  la chat a clienti esterni
- CORS è ancora `*` in produzione — va ristretto ai domini Voxora
- Nessun DPA firmato con i provider (Anthropic, Meta, Retell, ElevenLabs,
  Azure) — da sistemare prima del primo cliente pagante
- 2 test integration restano rossi (richiedono Postgres+Redis effimeri in CI)
