# WhatsApp Multi-Mode — Documentazione Delta

> Da integrare in VOXORA_DOCS_v5.docx come nuova sezione "WhatsApp Multi-Mode".
> Generato: 2026-05-08 | Sessioni 1 + 2

---

## 1. Overview canali

Voxora supporta due canali di comunicazione con i pazienti:

| Canale | Tecnologia | Stato |
|---|---|---|
| **Telefonia** | Retell AI (SIP/PSTN) | Disponibile in produzione |
| **WhatsApp** | Meta Cloud API (WABA) | Multi-mode — disponibile in pilot |

---

## 2. Modalità WhatsApp

### 2.1 BYO Coexistence (`whatsapp_mode = "coexistence"`, `owned_by = "client"`)

Il cliente possiede già un numero WhatsApp Business. Sofia co-esiste nell'account tramite **Meta Embedded Signup**.

**Flow di attivazione:**
1. Cliente sceglie "Ho già WhatsApp Business" nel wizard
2. Il team Voxora riceve task admin `wa_send_signup`
3. Cliente riceve link Meta Embedded Signup e collega il numero (≈5 minuti via app)
4. Voxora riceve webhook con `phone_number_id` → admin chiama `POST /whatsapp/connect`
5. `whatsapp_enabled` passa a `true`

**Comportamento Sofia OFF:**
- Sofia non risponde
- Il cliente vede i messaggi nella propria app WhatsApp Business e risponde manualmente
- **Nessun messaggio automatico inviato** (il numero appartiene al cliente)

### 2.2 Voxora-owned (`whatsapp_mode = "owned_by_voxora"`, `owned_by = "voxora"`)

Voxora acquista un numero italiano dedicato su MessageNet e lo registra su Meta Cloud API.

**Flow di attivazione:**
1. Cliente sceglie "Voglio un numero dedicato" nel wizard
2. Il team Voxora riceve task admin `wa_acquire_number`
3. Acquisto numero su MessageNet → registrazione WABA su Meta Business Suite
4. Admin chiama `POST /whatsapp/connect` con il `phone_number_id` ottenuto
5. `whatsapp_enabled` passa a `true`

**Comportamento Sofia OFF:**
- Sofia invia un messaggio automatico configurabile (`sofia_whatsapp_off_message`)
- Default: "Buongiorno! La nostra assistente è momentaneamente non disponibile. Le rispondiamo appena possibile."

---

## 3. Controllo Sofia su WhatsApp

### 3.1 Toggle manuale

| Stato | `sofia_whatsapp_active` | `sofia_whatsapp_snooze_until` | Comportamento |
|---|---|---|---|
| `active` | `true` | null o passato | Sofia risponde normalmente |
| `off_manual` | `false` | — | Sofia silenziata a tempo indeterminato |
| `off_snooze` | `true` | timestamp futuro | Sofia silenziata fino all'orario indicato |
| `off_schedule` | `true` | — | Fuori finestra oraria configurata |

### 3.2 Schedule oraria (active_hours)

Sofia può essere attiva solo in determinate finestre orarie, configurate per giorno della settimana come array di oggetti `TimeWindow`:

```json
{
  "monday": [{"start": "09:00", "end": "18:00", "next_day": false}],
  "friday": [{"start": "18:00", "end": "10:00", "next_day": true}]
}
```

**Regole di validazione (backend, `app/schemas/whatsapp_schedule.py`):**
- `end > start` se `next_day = false` (stessa giornata)
- `end < start` se `next_day = true` (cross-midnight)
- Nessuna finestra sovrapposta nello stesso giorno
- Max 1 finestra cross-midnight per giorno (implicito dalla validazione overlap)

### 3.3 Snooze

Pausa temporanea: `POST /whatsapp/snooze` con `duration_minutes` (1–10080).  
Il frontend offre: 2 ore, fino a domani 9:00, personalizza.  
Cancellabile via `DELETE /whatsapp/snooze`.

---

## 4. Diagramma webhook flow

```
Meta → POST /v1/whatsapp/webhook
         │
         ▼
  Verifica HMAC-SHA256
         │
         ▼
  Lookup tenant by phone_number_id (in-process cache 60s)
         │
         ├─ Non trovato → 200 (silent drop)
         │
         ▼
  is_sofia_active_now(tenant, channel="whatsapp")
         │
         ├─ Attiva → enqueue arq → risposta IA normale
         │
         └─ Inattiva
               │
               ├─ owned_by="voxora" → invia sofia_whatsapp_off_message
               └─ owned_by="client" → silent drop (cliente gestisce)
```

---

## 5. Logging conversazioni

Tutti i messaggi WhatsApp (inbound + outbound) vengono loggati nella tabella `whatsapp_messages`:

| Campo | Descrizione |
|---|---|
| `direction` | `inbound` / `outbound` |
| `sent_by` | `patient` / `sofia` / `human` |
| `meta_message_id` | wamid Meta — dedup ON CONFLICT DO NOTHING |
| `from_number` / `to_number` | E.164 |

Il log è accessibile dal pannello admin: `GET /whatsapp/conversations` e `/conversations/{phone}`.

---

## 6. Task admin operativi

Dopo l'approvazione di un intake con WhatsApp selezionato, il sistema crea automaticamente un task nella tabella `admin_tasks`:

| `task_type` | Trigger | Azione richiesta |
|---|---|---|
| `wa_send_signup` | BYO scelto | Inviare link Meta Embedded Signup al cliente |
| `wa_acquire_number` | Owned scelto | Acquistare numero MessageNet + registrazione Meta |

Task gestibili via `GET /admin/tasks` e `PATCH /admin/tasks/{id}`.

---

## 7. Endpoint di riferimento

| Metodo | Path | Auth | Descrizione |
|---|---|---|---|
| POST | `/v1/whatsapp/webhook` | HMAC | Webhook Meta inbound |
| GET | `/v1/admin/tenants/{id}/whatsapp/status` | Admin | Stato corrente |
| PATCH | `/v1/admin/tenants/{id}/whatsapp/sofia` | Admin | Toggle + schedule + off_message |
| POST | `/v1/admin/tenants/{id}/whatsapp/snooze` | Admin | Imposta pausa temporanea |
| DELETE | `/v1/admin/tenants/{id}/whatsapp/snooze` | Admin | Rimuove pausa |
| POST | `/v1/admin/tenants/{id}/whatsapp/connect` | Admin | Registra phone_number_id |
| POST | `/v1/admin/tenants/{id}/whatsapp/disconnect` | Admin | Disabilita (soft, conserva phone_number_id) |
| GET | `/v1/admin/tenants/{id}/whatsapp/conversations` | Admin | Lista conversazioni (paginata) |
| GET | `/v1/admin/tenants/{id}/whatsapp/conversations/{phone}` | Admin | Thread completo |
| GET | `/v1/admin/tasks` | Admin | Lista task operativi |
| PATCH | `/v1/admin/tasks/{id}` | Admin | Aggiorna status task |

---

## 8. Limiti e note operative

- **Meta rate limit:** 1000 messaggi/numero/giorno (tier standard). Monitorare in fase pilot.
- **Template vs session messages:** il canale outbound usa messaggi di sessione (entro 24h dal contatto del paziente). Promemoria e feedback richiedono template approvati Meta — da richiedere separatamente.
- **Quality rating:** non ancora recuperato automaticamente. Pianificato in V2 tramite Meta Graph API.
- **Embedded Signup:** il flow OAuth Meta deve essere completato direttamente dall'app Meta Business Suite del cliente. Voxora non gestisce questo step in codice — salviamo solo il `phone_number_id` risultante.
