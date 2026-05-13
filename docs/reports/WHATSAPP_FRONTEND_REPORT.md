# WhatsApp Frontend — Report Sessione 2

**Data:** 2026-05-08  
**Test suite backend:** 170 passed, 0 failed  
**File frontend modificati:** 2  
**File backend modificati:** 2 (admin.py, tenant.py)  
**Nuove migrations:** 1 (018_admin_tasks)

---

## File modificati

### Frontend

| File | Backup | Dimensione finale |
|---|---|---|
| `~/Desktop/intake_wizard.html` | `intake_wizard.html.bak.preWA1` | ~47 KB |
| `~/Desktop/voxora_admin_v3.html` | `voxora_admin_v3.html.bak.preWA3` | ~145 KB |

### Backend

| File | Backup/i | Modifiche principali |
|---|---|---|
| `app/routers/admin.py` | `.bak.preWA1` `.bak.preWA2` | IntakeRequest.channels, approve_intake channels, endpoint tasks |
| `app/models/tenant.py` | `.bak.preWA1` `.bak.preWA5` | AdminTask ORM model |
| `migrations/versions/018_admin_tasks.py` | — | Tabella admin_tasks + 2 indici |

---

## Intake wizard — modifiche (intake_wizard.html)

### Step "Canali" aggiunto come Step 3

- Wizard espanso da 5 a 6 step (`TOTAL_STEPS = 6`)
- Progress bar aggiornata a 6 segmenti
- Tutti i label "Passo X di 5" aggiornati a "Passo X di 6"
- Numerazione step esistenti shiftata: Regole → 4, Tono → 5, Riepilogo → 6

### Contenuto Step 3

```
Card "Telefonia"
  ☐ Checkbox "Attiva Sofia per chiamate vocali"

Card "WhatsApp"
  ☐ Checkbox "Attiva Sofia per WhatsApp"
  └─ (se checked) Sotto-scelta modale:
       ○ Ho già WhatsApp Business → mode = "byo"
       ○ Voglio un numero dedicato → mode = "owned"
```

### Validazione frontend

- Almeno 1 canale selezionato → errore rosso inline
- WhatsApp selezionato senza mode → errore inline
- `validateStep(3)` aggiunto alla funzione di navigazione

### Riepilogo (Step 6)

- Aggiunta sezione "Canali attivati" con pill colorati
- Mostra: "📞 Telefonia" e/o "💬 WhatsApp (tipo)"

### Submit

- Payload arricchito con `channels: wGetChannels()`
- `wGetChannels()` → `{voice: {enabled}, whatsapp: {enabled, mode}}`

---

## Pannello admin — modifiche (voxora_admin_v3.html)

### Sezione "WhatsApp" nel modal Modifica Tenant

Aggiunta in fondo al modal (dopo Calendari), auto-caricata all'apertura.

#### Stato connessione
- Se `whatsapp_enabled = false`: messaggio "non ancora attivo" + pulsante contestuale (link Embedded Signup / vai ai task)
- Se `whatsapp_enabled = true`: info card con modalità, `phone_number_id` (click-to-copy), display name

#### Toggle Sofia (3 stati)
| Pulsante | Azione backend | Visuale |
|---|---|---|
| Attiva | `PATCH /sofia {active: true}` | Verde |
| Disattivata | `PATCH /sofia {active: false}` | Rosso |
| Schedule | Apre editor accordion | Azzurro |

#### Snooze
- Banner giallo quando attivo: "⏸ Sofia in pausa fino alle HH:MM (tra Xmin)" + bottone Riattiva
- Quick snooze: [2 ore] [Fino a domani 9:00] [Personalizza...]
- Riattiva: `DELETE /whatsapp/snooze`

#### Off message (solo Voxora-owned + Sofia off)
- Textarea editabile con `PATCH /sofia {off_message: "..."}`

#### Schedule editor
- Accordion per giorno della settimana (Lun–Dom)
- Ogni finestra: `HH:MM → HH:MM` + checkbox "giorno succ."
- Add/remove finestre dinamico
- Salva → `PATCH /sofia {active_hours: {...}}`

#### Conversazioni recenti
- Lista ultimi 10 contatti con: numero, anteprima ultimo messaggio, sent_by, tempo
- Click → modal thread conversazione (bubble style)

#### Modal conversation thread
- Bubble sinistra = paziente, destra = Sofia/umano
- Timestamp + sent_by per ogni messaggio
- Sola lettura (risposta manuale = V2)
- Chiusura via X o ESC

#### Polling
- Avvio: all'apertura del modal tenant
- Frequenza: ogni 10 secondi (silent, no flash visivo)
- Stop: alla chiusura del modal

---

## Test backend aggiunti (sessione 2)

| File | Test | Tutti verdi |
|---|---|---|
| `tests/integration/test_admin_tasks.py` | 13 | ✅ |

*I test frontend HTML non sono automatizzabili senza Playwright/Cypress — da aggiungere in V2.*

---

## Checklist test manuale

- [ ] Wizard: progress bar mostra 6 segmenti
- [ ] Wizard: Step 3 renderizza card Telefonia e WhatsApp
- [ ] Wizard: selezione WA → sotto-scelta BYO/Owned appare
- [ ] Wizard: avanzare senza selezionare nulla → errore inline
- [ ] Wizard: Step 6 (Riepilogo) mostra sezione "Canali attivati"
- [ ] Wizard: submit invia `channels` nel payload JSON
- [ ] Admin panel: modal tenant mostra sezione WhatsApp
- [ ] Admin panel: stato "non attivo" con pulsante contestuale
- [ ] Admin panel: dopo `POST /connect` via curl → sezione aggiornata
- [ ] Admin panel: toggle Disattivata → banner cambio stato
- [ ] Admin panel: Snooze 2h → banner giallo con countdown
- [ ] Admin panel: Riattiva → snooze rimosso
- [ ] Admin panel: Schedule → aggiungi finestra → salva → 200 OK
- [ ] Admin panel: Conversazioni → lista recenti (se dati presenti)
- [ ] Admin panel: click conversazione → modal thread bubble
- [ ] Admin panel: ESC chiude modal thread
- [ ] Admin panel: polling 10s aggiorna senza flash

---

## TODO operativi pre-pilot

| Item | Responsabile | Priorità |
|---|---|---|
| Link Meta Embedded Signup da costruire per clienti BYO | Voxora team | Alta |
| Acquisto numero MessageNet + WABA registration | Voxora team | Alta |
| Template WhatsApp Meta approvati per reminder/feedback | Voxora team | Alta |
| QR code generator per cliente (link al numero WA dedicato) | Dev V2 | Media |
| Quality rating automatico da Meta Graph API | Dev V2 | Bassa |

---

## Non implementato (rimandato V2)

| Feature | Motivo |
|---|---|
| Risposta manuale dal pannello admin | Richiede take-over conversation + UI chat full |
| Take-over singola conversazione | Dipende da risposta manuale |
| Dashboard analytics WhatsApp (volume, response time) | Dati insufficienti in pilot |
| Embedded Signup OAuth flow in-app | Gestito da Meta UI — Voxora salva solo il risultato |
| Test E2E frontend con Playwright | Out of scope sessione 2 |
| Numero QR code generator | Operativo semplice, bassa urgenza |

---

## Backup .bak.preWA* — entrambe le sessioni

### Sessione 1 (backend)
```
app/models/tenant.py.bak.preWA1
app/models/tenant.py.bak.preWA5
app/routers/admin.py.bak.preWA3
app/routers/admin.py.bak.preWA5
app/routers/whatsapp.py.bak.preWA2
app/routers/whatsapp.py.bak.preWA5
app/services/tenant.py.bak.preWA2
migrations/versions/015_context_rules.py.bak.preWA1
tests/integration/test_chat_agentic_flow.py.bak.preWA1
tests/integration/test_whatsapp_enqueue.py.bak.preWA1
tests/unit/test_chat_from_phone_propagation.py.bak.preWA1
tests/unit/test_oauth_state.py.bak.preWA1
tests/unit/test_startup_validation.py.bak.preWA1
```

### Sessione 2 (frontend + backend)
```
~/Desktop/intake_wizard.html.bak.preWA1
~/Desktop/voxora_admin_v3.html.bak.preWA3
app/routers/admin.py.bak.preWA1   ← intake channels
app/routers/admin.py.bak.preWA2   ← approve_intake + tasks
```

**Per cancellare tutti i backup (da confermare):**
```bash
find ~/Desktop/voxora-api -name "*.bak.preWA*" -delete
find ~/Desktop -maxdepth 1 -name "*.bak.preWA*" -delete
```
