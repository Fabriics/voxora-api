# Voxora — Runbook operativo

_Ultimo aggiornamento: 21 aprile 2026_

Questo documento risponde a: "Sta succedendo X, cosa faccio?"

## Accesso rapido

- **Repo**: `~/Desktop/voxora-api`
- **API prod**: `https://voxora-api-prod.nicestone-a725c540.italynorth.azurecontainerapps.io`
- **Admin panel**: `file:///Users/fabriziomoro/Desktop/voxora_admin_v3.html`
  (o servito statico dove lo metti)
- **Resource Group Azure**: `voxora-prod-rg` in Italy North
- **ACR**: `voxoraacrprod.azurecr.io`
- **Key Vault**: `voxora-kv-prod`

## Deploy standard (nuova revisione)

```bash
cd ~/Desktop/voxora-api && \
az acr build --registry voxoraacrprod \
  --image voxora-api:latest --file Dockerfile . --no-logs && \
az containerapp update --name voxora-api-prod \
  --resource-group voxora-prod-rg \
  --image voxoraacrprod.azurecr.io/voxora-api:latest \
  --revision-suffix nfXX \
  --query "properties.latestRevisionName" -o tsv && \
az containerapp update --name voxora-worker-prod \
  --resource-group voxora-prod-rg \
  --image voxoraacrprod.azurecr.io/voxora-api:latest \
  --revision-suffix nfYY
```

Incrementa sempre `nfXX` (API) e `nfYY` (worker). Se aggiorni solo codice
applicativo, entrambi prendono la stessa immagine. Se aggiorni solo
configurazione env, basta `az containerapp update` senza rebuild.

## Applicare una migration Alembic

Quando aggiungi una migration nuova in `migrations/versions/`:

```bash
# Dopo aver buildato e deployato l'immagine nuova:
az containerapp exec \
  --name voxora-api-prod \
  --resource-group voxora-prod-rg \
  --command "alembic upgrade head"
```

Se vedi `Running upgrade XXX -> YYY` è andata. Se non vedi righe,
probabilmente il DB è già alla head (verifica con `alembic current`).

## Verificare lo stato del sistema

```bash
# 1. API viva?
curl -s https://voxora-api-prod.nicestone-a725c540.italynorth.azurecontainerapps.io/health

# 2. Quale revisione gira?
az containerapp revision list --name voxora-api-prod \
  --resource-group voxora-prod-rg \
  --query "[?properties.active].{name:name, created:properties.createdTime}" -o table

# 3. Worker attivo? (cerca "worker_started" e "cron:*")
az containerapp logs show --name voxora-worker-prod \
  --resource-group voxora-prod-rg --tail 50 2>&1 | grep -iE "worker|cron|error" | tail -15

# 4. DB a quale migration?
az containerapp exec --name voxora-api-prod \
  --resource-group voxora-prod-rg --command "alembic current"
```

## Scenari comuni

### "Il cliente dice che Sofia non risponde al telefono"

1. Il numero che il cliente pubblica inoltra a un numero Retell? Chiedi al
   cliente di fare una chiamata di prova e controlla il log Retell nella
   dashboard Retell AI.
2. Il tenant è `is_active = true`? Controlla in admin panel > Clienti attivi.
3. Se il tenant usa `voice_number_type = client_forwarding`, il codice GSM
   è stato digitato correttamente sul telefono del cliente? Si può verificare
   chiamando il numero e ascoltando se squilla o dirotta immediatamente.
4. Se Retell riceve la chiamata ma Sofia non parla → problema nei tool call.
   Controlla i log API per errori su `/v1/retell/tool`.

### "Un paziente non riceve reminder WhatsApp"

1. Il tenant ha `feature_reminders = true`? (Admin → Modifica)
2. Il booking ha `patient_phone` valorizzato? Alcuni booking legacy possono
   non averlo.
3. Controlla il log del worker: cerca `reminder_dispatch_found count=N`.
   Se N=0 e c'erano booking da 24h, il filtro non li ha presi (di solito
   perché `reminder_sent_at` era già valorizzato o fuori finestra).
4. Meta API ha limiti: se il paziente non ha mai scritto al numero,
   servono template pre-approvati. Reminder va come template.

### "Ho ruotato un secret, come lo applico?"

I secret sono letti dal container a startup. Dopo aver aggiornato il valore
in Key Vault:

```bash
az containerapp update --name voxora-api-prod \
  --resource-group voxora-prod-rg \
  --revision-suffix rotate-$(date +%H%M%S)
```

Crea una nuova revisione senza rebuild, rileggendo i secret. Lo stesso per
il worker.

### "Serve accedere al DB direttamente"

```bash
# Via exec sul container (più sicuro, credenziali già in env)
az containerapp exec --name voxora-api-prod \
  --resource-group voxora-prod-rg \
  --command "python -c 'import asyncio;from app.db import get_session;from sqlalchemy import text
async def q():
  async with get_session() as s:
    r = await s.execute(text(\"SELECT slug, name FROM clients WHERE is_active LIMIT 10\"))
    for row in r: print(row)
asyncio.run(q())'"
```

Per query più serie, usa Azure Data Studio con la connection string dal
Key Vault. Non committare mai credenziali.

### "Il worker è fermo, niente reminder partono"

```bash
# 1. Revisione attiva del worker?
az containerapp revision list --name voxora-worker-prod \
  --resource-group voxora-prod-rg --query "[?properties.active]" -o table

# 2. Se non c'è, riattiva l'ultima revisione
az containerapp revision activate --name voxora-worker-prod \
  --resource-group voxora-prod-rg --revision <nome>

# 3. Controlla Redis — se è down, il worker si mette in retry
curl -s https://<tuo-upstash-url>/ping  # con auth
```

### "Voglio disattivare temporaneamente un tenant"

Admin panel → Clienti attivi → Modifica → Status = Inattivo → Salva.

Il cache tenant viene invalidato automaticamente. Dalla chiamata successiva
Sofia non risponderà più per quel tenant (risposta: tenant not found =
fallback Retell).

### "Il cliente vuole cambiare una FAQ o una regola senza mia intermediazione"

Per ora no — serve che tu apra l'admin panel. Nel roadmap c'è una
"modalità cliente" (login per tenant) ma non è priorità.

## Creare un tenant nuovo — flusso operativo

**Via wizard pubblico (consigliato):**
1. Il cliente compila `intake_wizard.html` (5 step)
2. Tu apri admin panel → sezione Intake → cliccki "Approva" sulla sua card
3. Tenant creato, verifica in "Clienti attivi"

**Via wizard admin interno (backup):**
1. Admin panel → bottone "Nuovo cliente"
2. Compila tutti gli step manualmente
3. Submit

Dopo la creazione devi ancora:
- Configurare in Retell dashboard il Conversation Flow collegato a questo tenant
  (puoi duplicare quello del demo-cliente e adattare)
- Acquistare/assegnare numero Retell al tenant (se usi Retell-owned) o dare
  al cliente il codice GSM per inoltro condizionale
- Se WhatsApp abilitato: aggiungere il phone_number_id Meta
- Seguire la Checklist auto-generata in admin panel per il tenant

## Emergenze

### "È down tutto"

1. Controlla stato Azure: https://status.azure.com/ (filtro Italy North)
2. Controlla Retell: https://status.retellai.com
3. Controlla Anthropic: https://status.anthropic.com
4. Controlla Meta: https://metastatus.com/whatsapp-business

Se Azure Italy North è down, non c'è nulla da fare se non aspettare o
pianificare in anticipo un failover (non implementato oggi).

### "Ho cancellato qualcosa per sbaglio nel DB"

Azure Postgres Flexible Server ha backup automatico con PITR
(Point-In-Time Restore) di default 7 giorni. Non farlo da solo senza
coordinamento: genera un altro server, ripristina a T-5min, confronta
i dati, fai manualmente le UPDATE/INSERT necessarie sul server live.

### "Qualcuno ha accesso al mio Key Vault"

Ruota TUTTI i secret. In particolare:
- `ANTHROPIC_API_KEY` (rigeneralo su console.anthropic.com)
- `VOXORA_ADMIN_SECRET` e `VOXORA_CHAT_SECRET`
- `RETELL_API_KEY` e `RETELL_WEBHOOK_SECRET`
- `META_APP_SECRET`
- Password DB (`az postgres flexible-server update --admin-password`)

Poi revisione nuova: `az containerapp update ... --revision-suffix emergency-<date>`.

## Backup e ripristino

- **Postgres**: backup automatico 7 giorni, PITR attivo
- **Key Vault**: soft-delete attivo, secret recuperabili per 90 giorni
- **Codice**: repo git (assicurati di pushare su GitHub, non solo locale)
- **Immagini ACR**: le ultime 10 revisioni conservate, più quella taggata `latest`

Non c'è backup cross-region. Se Italy North crolla a lungo, RTO è ore, non minuti.
