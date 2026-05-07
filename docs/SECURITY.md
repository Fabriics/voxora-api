# Voxora — Security & Privacy

_Ultimo aggiornamento: 21 aprile 2026_

## Modello di minaccia

Voxora processa dati sanitari di pazienti italiani (nome, telefono, motivo
dell'appuntamento, a volte condizioni cliniche accennate in chiamata).
Sono **dati particolari ex art. 9 GDPR**. Non è materia dove si improvvisa.

Le minacce principali:
1. Cross-tenant leak — uno studio A vede dati dello studio B
2. Esfiltrazione via compromissione segreti (admin secret, API keys)
3. Intercettazione in transito
4. Data breach nei provider (Anthropic, Meta, Retell, Azure)
5. Accesso abusivo al panel admin
6. Abuso dell'endpoint preview-chat per enumeration o scraping

## Controlli attivi oggi

### Isolamento multi-tenant

- Postgres con Row-Level Security: ogni connessione applicativa imposta
  `SET app.tenant_id` prima di ogni query. Le policy RLS filtrano
  automaticamente tutte le tabelle principali (`bookings`, `services`,
  `reservations`, `waitlist_entries`, `tenant_schedules`, `blocked_slots`).
- Il risolutore tenant accetta solo un `to_number` E.164 validato o un
  `slug` alfanumerico. Non si passano mai ID grezzi dal client.

### Autenticazione

- Endpoint amministrativi: header `X-Voxora-Admin-Secret` confrontato con
  secret unico dal Key Vault. Niente JWT, niente sessioni. Sufficiente per
  operatore singolo; da evolvere a OAuth/SSO quando ci saranno più
  operatori.
- Endpoint chat: header `X-Voxora-Chat-Secret` unico globale. Limita
  enumeration ma va reso per-tenant prima di dare accesso chat a clienti
  esterni.
- Webhook Retell: HMAC-SHA256 del body con `RETELL_WEBHOOK_SECRET`,
  tolleranza 300 secondi su timestamp per prevenire replay.
- Webhook Meta: signature `x-hub-signature-256` verificato con `META_APP_SECRET`.
- Preview chat pubblico: rate limit 20 messaggi per IP ogni 5 minuti.
- Intake pubblico: nessun secret (deve funzionare senza auth), rate limit
  IP-level applicato da middleware (100 req/min).

### Trasporto

- TLS end-to-end gestito da Azure Container Apps. Cert gratuiti rinnovati
  automaticamente.
- Tutte le chiamate outbound (Anthropic, Meta, Retell, ElevenLabs via Retell)
  vanno su HTTPS.
- Nessuna connessione interna in chiaro.

### Secrets

- Tutti i secret vivono in Azure Key Vault `voxora-kv-prod`.
- Il container li legge via Managed Identity Azure — nessun secret mai
  appare in file di configurazione, env statici o log.
- Logging: structlog censura i campi `api_key`, `authorization`, `secret`,
  `token`. Verifica periodica sui log Log Analytics.
- `grep -r 'Bearer\|sk-\|key-' logs/` non deve mai trovare match.

### Input validation

- Tutti gli endpoint hanno payload Pydantic con validazione di tipo e
  lunghezza massima. Limiti espliciti su stringhe e liste per evitare
  ridimensionamento estremo del prompt.
- Numeri di telefono normalizzati in formato E.164 prima del confronto.
- SQL injection impossibile: SQLAlchemy ORM + text() solo con parametri
  bindati.

### Logging

- Structured JSON, nessun PII nei campi di secondo livello. `patient_name`
  e `patient_phone` loggati solo quando strettamente necessario per debug
  in sviluppo.
- Correlation ID generato per ogni richiesta, propagato end-to-end.

### Retention

Worker `data_retention` gira in CRON e applica:
- Cancellazione messaggi outbound > 90 giorni
- Cancellazione idempotency_keys > 30 giorni
- Bookings cancellati > 180 giorni vengono anonimizzati (nome → "Anon",
  phone → "REDACTED"). Lo schema resta per analitiche aggregate.

## Privacy — posizione GDPR

### Ruolo

Lo studio/cliente finale (es. studio medico) è **titolare del trattamento**
dei dati dei suoi pazienti. Voxora è **responsabile del trattamento** ex
art. 28 GDPR, con contratto DPA che deve essere firmato tra Voxora e ogni
cliente.

I provider tecnici di Voxora (Anthropic, Meta, Retell, ElevenLabs, Microsoft)
sono **sub-responsabili** ex art. 28.4.

### Dati raccolti e per quanto

- Numero di telefono paziente: tutta la durata del rapporto + 5 anni
  (termine prescrizione fatture sanitarie)
- Nome paziente: idem
- Contenuto conversazioni voce: trascrizioni tenute per 30 giorni per
  debugging, poi cancellate. Audio: Retell non registra di default
  (Security → Data Storage → Basic Attributes Only).
- Contenuto conversazioni WhatsApp: 90 giorni
- Booking e metadati: tutta la durata del rapporto
- Log tecnici: 30 giorni in Azure Log Analytics

### Localizzazione

- Postgres, Container Apps, Key Vault: Italy North — dati primari in UE.
- Upstash Redis: si sceglie la region eu-west. Dati transitori (<5 min TTL
  sulle reservation, code job Arq).
- Anthropic Claude: USA. Il DPA Anthropic include clausole SCC standard
  per trasferimento dati UE→USA.
- Retell: USA. Trascrizioni voce transitano. DPA da chiudere.
- Meta WhatsApp Business: USA/Europa (Cloud API). DPA Meta è standard,
  da sottoscrivere.
- ElevenLabs: USA (via Retell). Audio non persistito.

Il fatto che Claude e Retell siano USA è da disclosare nell'informativa
che il cliente finale espone ai suoi pazienti.

### Diritti dell'interessato

Voxora espone l'endpoint amministrativo `POST /v1/admin/erase-patient`
che, dato un numero di telefono E.164 e un tenant, anonimizza tutte le
occorrenze di quel paziente nei booking/reservation/waitlist/outbound.
Il cliente finale attiva la cancellazione tramite email al supporto Voxora
e noi eseguiamo.

### Informativa da far esporre al cliente

Quando il cliente attiva Voxora, dobbiamo fornirgli testo pronto per:
- Informativa aggiornata sul trattamento (con menzione Voxora + sub-responsabili)
- Banner/foglio in studio: "Le chiamate possono essere gestite da un
  assistente virtuale basato su intelligenza artificiale"
- DPA da firmare

La checklist in admin panel include questi punti come "non-spuntati" per
ogni tenant — è responsabilità dell'operatore Voxora verificare che il
cliente abbia fatto il necessario prima del go-live.

## Debito security / TODO prima del primo cliente reale

1. **DPA firmati** con Anthropic, Meta, Retell, ElevenLabs, Microsoft Azure
2. **DPA template Voxora ↔ cliente finale** pronto in PDF
3. **Rotazione tutti i secret** (quelli usati in development/test non vanno
   bene per prod)
4. **CORS** in `main.py` ristretto a domini noti (voxora.ai e sottodomini)
5. **Chat secret per-tenant** — generato all'onboarding, passato al cliente
   solo via canale sicuro
6. **Sentry DSN** per error tracking — ora gli errori applicativi vivono
   solo in Log Analytics, da Sentry è più reattivo
7. **Penetration test** base su endpoint pubblici prima del primo cliente
8. **Policy cookie / privacy policy** sul sito marketing `voxora.ai`
9. **2FA** sull'account Azure (se non già attivo) e sull'admin panel
   quando avrai altri operatori

## In caso di incidente

1. Isolare: sospendi `voxora-api-prod` con `az containerapp update --min-replicas 0`
2. Raccogliere: export Log Analytics dell'ultima ora, screenshot Key Vault
   activity log, Retell & Meta audit log
3. Valutare se è breach art. 33 GDPR: dati personali impattati, numero di
   interessati. Se sì → notifica al Garante entro 72h
4. Comunicare: se breach conferma il cliente finale (titolare), aiutarlo
   nella notifica agli interessati se applicabile
5. Post-mortem: root cause, fix, verifica che non sia riproducibile, update
   questo documento
