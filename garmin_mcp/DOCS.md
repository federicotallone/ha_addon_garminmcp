# Garmin MCP

Server **MCP** dedicato all'integrazione **Garmin Connect** (cyberjunky), separato dal server MCP
di Home Assistant che espone tutte le entità. Permette a Claude di:

1. **leggere** attività, **lap** e serie temporale (dal file **FIT**), i **dati salute** giornalieri e
   tutto lo **storico** importato da un export Garmin (volumi, gare, migliori tempi);
2. **salvare** allenamenti strutturati su Garmin Connect, metterli in calendario, modificarli e cancellarli;
3. cambiare **nome e descrizione** delle attività svolte e creare **percorsi** (tracce GPX) da inviare all'orologio.

Letture e allenamenti passano dall'integrazione. Solo rinomina attività e percorsi, che l'integrazione
non offre, usano un accesso diretto a Garmin Connect, facoltativo (vedi *Accesso diretto a Garmin*).

- elenco attività → entità dell'integrazione (stesso metodo dell'add-on *Garmin Drive Export*);
- FIT → azione `garmin_connect.download_activity`; lap e record si leggono dal file;
- allenamenti → azioni `garmin_connect.create_workout`, `update_workout`, `schedule_workout`,
  `unschedule_workout`, `delete_workout`.

## Configurazione passo passo

Configurazione tipica per usare l'add-on da **claude.ai** (web e app) tramite il Tailscale integrato.

### Dove trovare ogni parametro

| Opzione | Cosa inserire | Dove lo trovi |
|---|---|---|
| `access_token` | una stringa casuale lunga (almeno 16 caratteri: lettere, numeri, `-`, `_`) | **La crei tu**: da terminale `openssl rand -hex 24`, oppure `python3 -c "import secrets; print(secrets.token_hex(24))"`, oppure il generatore del tuo password manager. Se lasci il campo vuoto, l'add-on la genera al primo avvio e la scrive **una volta** nel **Log**; resta salvata nel file `/addon_configs/<codice>_garmin_mcp/access_token`. |
| `allow_workout_write` | attivo / disattivo | Scelta tua: disattivo = Claude può solo leggere. |
| `tailscale_enabled` | attivo | — |
| `tailscale_authkey` | chiave che inizia con `tskey-auth-` | Console Tailscale: [login.tailscale.com/admin/settings/keys](https://login.tailscale.com/admin/settings/keys) → **Generate auth key** (vedi sotto). |
| `tailscale_hostname` | `garmin-mcp` (o altro nome) | Scelta tua: diventa la prima parte dell'indirizzo. |
| `tailscale_funnel` | attivo | Attivo = raggiungibile da internet (serve per claude.ai). |
| `log_level` | `info` | `debug` solo per diagnosticare problemi. |
| `garmin_email` / `garmin_password` | le credenziali del tuo account Garmin Connect | Facoltative: servono solo per rinominare le attività e per i percorsi. Vedi *Accesso diretto a Garmin*. |
| `ors_api_key` | chiave OpenRouteService | Facoltativa, per creare percorsi: registrazione gratuita su [account.heigit.org](https://account.heigit.org) (il nuovo sistema di account di OpenRouteService): la chiave *Standard* è nella dashboard. |
| `home_location` | indirizzo o `lat,lon` | Di solito vuoto: "casa" è la zona **Home** di Home Assistant. Serve solo se quella zona non c'è. |
| `strava_client_id` / `strava_client_secret` | codici dell'app Strava | Facoltativi, per aggiornare anche Strava: [strava.com/settings/api](https://www.strava.com/settings/api). Vedi *Strava*. |

### Passo 1 – Crea la chiave Tailscale

Su [login.tailscale.com/admin/settings/keys](https://login.tailscale.com/admin/settings/keys) premi
**Generate auth key** e imposta:

- **Reusable**: no (serve una volta sola);
- **Expiration**: va bene il default, la chiave serve solo per il primo accesso;
- **Ephemeral**: **no**, altrimenti il dispositivo sparisce quando l'add-on si ferma;
- **Pre-approved**: sì, se nella tailnet hai attivo l'approvazione dei dispositivi;
- **Tags**: nessuno, così il dispositivo è tuo e può usare Funnel come gli altri tuoi dispositivi.

Copia la chiave e incollala in `tailscale_authkey`.

### Passo 2 – Compila le opzioni e avvia

Nella scheda **Configurazione** compila `access_token` (o lascialo vuoto), attiva `tailscale_enabled`,
incolla `tailscale_authkey`, lascia `tailscale_hostname: garmin-mcp` e `tailscale_funnel` attivo, poi **Salva**.
Nella scheda **Info** attiva **Avvio all'accensione** e **Watchdog**, poi **Avvia**.

### Passo 3 – Leggi l'indirizzo nel log

Nella scheda **Log** devono comparire:

```
Tailscale Funnel attivo. Indirizzo per il connettore di claude.ai:
  https://garmin-mcp.<la-tua-tailnet>.ts.net/<access_token>/mcp
Token Supervisor presente
```

`<la-tua-tailnet>` è il nome della tua tailnet (lo vedi anche in
[login.tailscale.com/admin/dns](https://login.tailscale.com/admin/dns) alla voce *Tailnet name*).
Sostituisci `<access_token>` con il tuo token: quello è l'**indirizzo completo** del server.

### Passo 4 – Disattiva la scadenza del dispositivo

In [login.tailscale.com/admin/machines](https://login.tailscale.com/admin/machines) trova `garmin-mcp`,
menu **⋯** → **Disable key expiry**. Altrimenti dopo qualche mese il dispositivo si scollega.
Da qui in poi puoi svuotare `tailscale_authkey`: l'accesso resta salvato nell'add-on.

### Passo 5 – Collega Claude

Su claude.ai: **Impostazioni → Connettori → Aggiungi connettore personalizzato**, nome `Garmin`,
URL = l'indirizzo completo del passo 3. Poi attiva il connettore nelle chat in cui ti serve.
(I nomi dei menu di claude.ai possono cambiare; serve un piano che supporti i connettori personalizzati.)

**L'indirizzo completo contiene il token: trattalo come una password.** Chi lo conosce legge i tuoi dati
di salute e, con `allow_workout_write`, scrive nel tuo calendario Garmin. Se pensi che sia stato visto
da altri, cambia `access_token` e aggiorna il connettore.

## Strumenti MCP

| Strumento | Cosa fa |
|---|---|
| `list_activities` | attività recenti (filtro per tipo), con `activityId` |
| `refresh_activities` | forza il polling dell'integrazione |
| `get_activity_summary` | riepilogo dal FIT: tempi, FC, cadenza, potenza, training effect… |
| `get_activity_laps` | lap con passo, FC, cadenza, potenza, dislivello, step dell'allenamento |
| `get_activity_records` | serie temporale sottocampionata (opzionale GPS) |
| `history_status` | stato dello storico: attività, periodo coperto, quante hanno il FIT, importazioni |
| `search_activities` | cerca nello **storico completo** per date, tipo, distanza, nome/luogo; ordina per data, distanza o passo |
| `training_volume` | km, uscite, ore, uscita più lunga, passo e FC per settimana, mese o anno (anche i periodi vuoti) |
| `best_efforts` | migliori tempi su 5K, 10K, mezza e maratona, in assoluto o per anno |
| `get_daily_health` | valori attuali dei sensori salute: HRV, sonno, Body Battery, stress, FC a riposo, readiness… |
| `get_health_history` | andamento giorno per giorno degli stessi sensori (cronologia di Home Assistant, 1–60 giorni) |
| `workout_format_help` | formato JSON degli allenamenti, ID e un esempio completo |
| `list_workouts` / `list_scheduled_workouts` | allenamenti salvati (`workout_id`) e in calendario (`schedule_id`) |
| `create_workout` | valida e salva un allenamento, con data opzionale; `dry_run` per sola validazione |
| `update_workout` | sostituisce il contenuto di un allenamento esistente |
| `schedule_workout` / `unschedule_workout` | mette o toglie dal calendario |
| `delete_workout` | cancella definitivamente |
| `rename_activity` | cambia nome e/o descrizione di un'attività svolta (accesso diretto), anche su Strava se collegato |
| `list_places` | luoghi salvati come zone in Home Assistant, usabili per nome nei percorsi |
| `geocode` | coordinate di un indirizzo o luogo |
| `plan_route` | percorso su strade e sentieri reali, da A a B (con tappe) o ad anello di N km; salva il GPX |
| `save_gpx` | salva una traccia GPX data come testo |
| `list_routes` / `delete_route` | percorsi salvati nell'add-on, con link al GPX e alla mappa |
| `upload_course` | carica un percorso tra i Percorsi di Garmin Connect e lo invia all'orologio (accesso diretto) |
| `list_courses` / `delete_course` | percorsi su Garmin Connect (accesso diretto) |
| `strava_status` | stato del collegamento a Strava e link per autorizzarlo |
| `garmin_account_status` / `garmin_login_code` | stato dell'accesso diretto; codice di verifica in due passaggi |

Prima di salvare, il server controlla la struttura (ID e nomi coerenti, passo in m/s, target completi,
date non passate) e completa i campi ovvi (`stepOrder`, condizione dei gruppi di ripetute, target assente).
`create_workout` rifiuta un secondo allenamento con lo stesso nome e la stessa data creato da qui,
salvo `allow_duplicate`. Gli allenamenti creati sono annotati in
`/addon_configs/<slug>_garmin_mcp/workouts_created.json`.

## 1. Token di accesso

L'accesso è protetto da un token che fa parte dell'indirizzo:
`http://<ip-ha>:8099/<access_token>/mcp`

Imposta `access_token` (almeno 16 caratteri tra lettere, numeri, `-` e `_`, per esempio `openssl rand -hex 24`).
Se lo lasci vuoto, l'add-on ne genera uno, lo salva e lo scrive **una volta** nel log.
Chi ha l'indirizzo completo legge i tuoi dati di salute e, con `allow_workout_write`, scrive sul tuo
calendario: trattalo come una password. L'add-on non stampa il token nei log di accesso.

## 2. Raggiungere il server da Claude

- **Claude Code / Claude Desktop in rete locale:** basta l'indirizzo di casa, per esempio
  `claude mcp add --transport http garmin http://homeassistant.local:8099/<token>/mcp`.
- **Claude web e mobile:** il collegamento parte dai server di Anthropic, quindi serve un indirizzo HTTPS
  pubblico. Il modo più semplice è il **Tailscale integrato** nell'add-on (sotto). In alternativa puoi usare
  un tunnel tuo (per esempio Cloudflare Tunnel) che punti a `http://<ip-ha>:8099`.
  Poi in Claude aggiungi un **connettore personalizzato** con `https://<hostname>/<token>/mcp`
  (serve un piano che li supporti; i nomi dei menu possono cambiare).

### Tailscale integrato (Funnel)

L'add-on può diventare un dispositivo Tailscale a sé (per esempio `garmin-mcp`) e pubblicare con
**Funnel** solo il server MCP. Non tocca l'add-on Tailscale di Home Assistant: quello pubblica solo
Home Assistant stesso e, per gli altri servizi, permette solo Serve (visibile alla sola tailnet).

1. **Chiave di autenticazione.** Nella console Tailscale: *Settings → Keys → Generate auth key*.
   - non *Ephemeral* (il dispositivo deve restare);
   - senza tag, così il dispositivo è tuo e eredita i permessi Funnel dei membri. Se usi un tag,
     la policy deve dare `funnel` a quel tag (vedi il punto 4);
   - *Pre-approved* se nella tailnet hai l'approvazione dei dispositivi.
2. **Opzioni dell'add-on:** `tailscale_enabled: true`, incolla la chiave in `tailscale_authkey`,
   lascia `tailscale_funnel: true`, scegli `tailscale_hostname` (default `garmin-mcp`). Avvia.
3. **Nel log** compare l'indirizzo, per esempio `https://garmin-mcp.<tua-tailnet>.ts.net/<access_token>/mcp`.
   Sostituisci `<access_token>` con il token e usalo nel connettore di Claude.
4. **Se il log dice che il Funnel non è attivo:** nella policy della tailnet (*Access controls*) il dispositivo
   deve avere l'attributo `funnel`, per esempio:
   ```json
   "nodeAttrs": [{"target": ["autogroup:member"], "attr": ["funnel"]}]
   ```
   e in *DNS* devono essere attivi MagicDNS e i certificati HTTPS. Se usi già Funnel per Home Assistant,
   di solito è tutto già a posto.
5. **Scadenza:** nella console, *Machines → garmin-mcp → Disable key expiry*, altrimenti dopo qualche mese
   il dispositivo si scollega. Dopo il primo accesso puoi svuotare `tailscale_authkey`: lo stato resta
   salvato nell'add-on.

Con `tailscale_funnel: false` il server è pubblicato solo con Serve, quindi raggiungibile solo dai tuoi
dispositivi Tailscale (va bene per Claude Desktop o Claude Code, non per claude.ai).
Il log di tailscaled è in `/data/tailscale/tailscaled.log` dentro l'add-on.

Per quanto ne so, i connettori personalizzati di Claude web non permettono header di autenticazione:
per questo il token sta nel percorso. Se esponi l'endpoint su internet usa un token lungo e non condividerlo.

## 3. Formato degli allenamenti

`workout` è il JSON degli allenamenti di Garmin Connect, lo stesso usato dall'azione
`garmin_connect.create_workout` e dai file `plan/` dell'add-on *Garmin Drive Export*.
Claude può leggere formato ed esempio con `workout_format_help`. Riepilogo:

| Campo | ID |
|---|---|
| `sportType` | running = 1, cycling = 2, swimming = 4, strength_training = 5 |
| `stepType` | warmup 1, cooldown 2, interval 3, recovery 4, rest 5, repeat 6 |
| `endCondition` | lap.button 1, time 2 (secondi), distance 3 (metri), iterations 7, reps 10 |
| `targetType` | no.target 1, power.zone 2, heart.rate.zone 4, pace.zone 6 |

Il target usa `zoneNumber` **oppure** `targetValueOne/Two`. Per il passo i valori sono in **metri al secondo**
(`1000 / secondi per km`; 4:15/km = 3.92), con `targetValueOne` il limite più lento.
Le ripetute sono un `RepeatGroupDTO` con `numberOfIterations` e `workoutSteps` annidati.

Il nuoto in piscina richiede anche `"poolLength": 25.0` e `"poolLengthUnit": {"unitId": 1, "unitKey": "meter"}`
al livello del workout. Per la forza basta uno step `interval` a tempo senza target.
Tutti questi tipi (corsa, bici, nuoto, forza; target di passo, FC personalizzata, ripetute, tasto lap)
sono stati verificati creando allenamenti reali su Garmin Connect.

## Storico delle attività (export Garmin)

L'integrazione tiene solo le attività più recenti. Per avere a disposizione tutta la tua storia:

1. Su Garmin richiedi l'export dei dati: [www.garmin.com/account/datamanagement](https://www.garmin.com/account/datamanagement/)
   → **Esporta i tuoi dati**. Arriva per email un link a uno zip (può volerci qualche ora o giorno).
2. Copia lo zip **così com'è** (non estrarlo) nella cartella
   `/addon_configs/<codice>_garmin_mcp/garmin_export/` con Samba o File editor.
   La cartella viene creata al primo avvio dell'add-on.
3. Entro 10 minuti (o al riavvio) l'add-on lo importa. Nel **Log** compare
   `Storico: N attività importate` e `M file FIT di attività indicizzati, K abbinati`.

Cosa viene letto dall'export:

- i **riepiloghi di tutte le attività** (`summarizedActivities`): data, tipo, nome, luogo, distanza, tempi,
  FC, dislivello, cadenza, potenza;
- i **file FIT originali** (`UploadedFiles_*.zip`), abbinati alle attività tramite l'orario di inizio:
  così `get_activity_laps`, `get_activity_summary` e `get_activity_records` funzionano anche per le
  attività vecchie, leggendo il file locale senza chiamare Garmin.

Sonno, salute, profilo e gli altri file dell'export **non vengono letti**.
Le attività nuove che l'integrazione vede vengono aggiunte da sole allo storico (ogni 30 minuti e
a ogni lettura), quindi non serve rifare l'export. Puoi caricare un export più recente quando vuoi:
le attività già presenti vengono aggiornate, non duplicate.

Spazio: lo storico occupa circa quanto i file FIT dell'export (tipicamente 50–200 MB) in
`/addon_configs/<codice>_garmin_mcp/history/`. Dopo l'importazione puoi cancellare lo zip da
`garmin_export/`: non viene reimportato e lo storico resta.

## Dati salute

`get_daily_health` legge i sensori dell'integrazione che non riguardano attività o allenamenti
(HRV, sonno, Body Battery, stress, FC a riposo, training readiness/status, VO2max…).
`get_health_history` ricostruisce l'andamento giorno per giorno dalla cronologia di Home Assistant:
quindi copre il periodo che il recorder di HA conserva (di default 10 giorni, `purge_keep_days`).
Entrambi leggono solo entità dell'integrazione Garmin.

## Accesso diretto a Garmin

L'integrazione non permette di cambiare nome o descrizione delle attività né di creare percorsi. Per queste due cose
l'add-on usa una propria sessione su Garmin Connect, con la libreria
[python-garminconnect](https://github.com/cyberjunky/python-garminconnect) (la stessa famiglia
dell'integrazione). Tutto il resto continua a passare dall'integrazione, quindi le chiamate dirette
sono poche.

- Si attiva compilando `garmin_email` e `garmin_password`. Il primo accesso avviene alla prima
  richiesta; la sessione viene salvata nella cartella privata dell'add-on (`/data`, non visibile da
  Samba o Studio Code Server) e dura a lungo: la password non viene più usata finché Garmin non
  invalida la sessione.
- **Verifica in due passaggi**: se è attiva, al primo accesso Garmin manda un codice per email o SMS.
  Claude te lo chiede e lo passa a `garmin_login_code`; non serve riavviare l'add-on.
- Se Garmin limita gli accessi (troppi tentativi), l'add-on aspetta 15 minuti prima di riprovare.
- Su **armv7** (Raspberry Pi a 32 bit) non è disponibile: manca una libreria per quell'architettura.
- Rinominare su Garmin non cambia da solo il nome su Strava, che riceve l'attività una volta sola:
  per questo c'è il collegamento a Strava (sotto).

## Strava

Facoltativo. Con Strava collegato, `rename_activity` applica gli stessi nome e descrizione anche
all'attività Strava con lo stesso orario di partenza (API ufficiali di Strava).

1. Su [strava.com/settings/api](https://www.strava.com/settings/api) crea un'applicazione: nome a
   piacere, sito web anche il tuo GitHub, **Authorization Callback Domain** = il nome del server
   (`garmin-mcp.<tua-tailnet>.ts.net`, senza `https://`).
2. Copia **Client ID** e **Client Secret** nelle opzioni `strava_client_id` e `strava_client_secret`,
   salva e riavvia.
3. Chiedi a Claude di collegare Strava: `strava_status` restituisce il link di autorizzazione. Aprilo,
   accetta (lascia spuntate tutte le autorizzazioni) e la pagina conferma il collegamento.

Serve Tailscale Funnel attivo: Strava rimanda il browser a `https://<server>/strava/callback`
(indirizzo senza token, protetto da un codice monouso). Il token di accesso a Strava è salvato in
`/data` e si rinnova da solo. Se l'attività non è ancora arrivata su Strava, la rinoma va ripetuta più
tardi.

## Percorsi (GPX)

`plan_route` crea il percorso con [OpenRouteService](https://openrouteservice.org) (dati
OpenStreetMap): da A a B con eventuali tappe, oppure **ad anello** di una lunghezza data partendo da un
punto o da casa.

**Luoghi = zone di Home Assistant.** Le zone che hai in *Impostazioni → Aree, etichette e zone → Zone*
si usano per nome come partenza, arrivo o tappa ("anello di 8 km da Work", "da Casa Mamma alla
Swimming Pool"); bastano anche nomi parziali se non ambigui. "Casa" è la zona **Home**. Per aggiungere
un luogo basta creare una nuova zona in Home Assistant: l'add-on la vede entro 5 minuti. Dalle zone
legge solo nome e coordinate. Valgono sempre anche indirizzi e coordinate `lat,lon`. Profili: corsa/camminata, escursionismo e trail, bici da strada,
MTB, gravel. I nomi dei luoghi si cercano con il geocoder di OpenRouteService (più tollerante con nomi
parziali) e, in mancanza, con Nominatim di OpenStreetMap. Il piano gratuito di OpenRouteService basta
ampiamente per uso personale.

Ogni percorso viene salvato in `/addon_configs/<codice>_garmin_mcp/routes/` con:

- il **GPX**, scaricabile da un link: sul telefono, aprendolo con l'app Garmin Connect diventa un
  percorso, anche senza accesso diretto;
- una **mappa di anteprima** (pagina web con la traccia).

I link contengono il token di accesso, come l'indirizzo del server: non condividerli. Con l'accesso
diretto, `upload_course` carica il percorso su Garmin Connect (privato) e lo mette in coda per l'ultimo
orologio usato, che lo riceve alla sincronizzazione successiva.

## Opzioni

| Opzione | Default | Significato |
|---|---|---|
| `access_token` | | token nell'indirizzo dell'endpoint (vuoto = generato e salvato) |
| `allow_workout_write` | true | se false il server è di sola lettura: nessuna creazione, modifica o cancellazione |
| `tailscale_enabled` | false | avvia Tailscale dentro l'add-on |
| `tailscale_authkey` | | chiave di autenticazione Tailscale (serve solo al primo accesso) |
| `tailscale_hostname` | garmin-mcp | nome del dispositivo, quindi `https://<nome>.<tailnet>.ts.net` |
| `tailscale_funnel` | true | true = Funnel (pubblico, per claude.ai), false = Serve (solo tailnet) |
| `garmin_email` | | email dell'account Garmin, per l'accesso diretto (facoltativa) |
| `garmin_password` | | password dell'account Garmin, per l'accesso diretto (facoltativa) |
| `ors_api_key` | | chiave OpenRouteService per i percorsi (facoltativa) |
| `home_location` | | riserva per "casa" se in Home Assistant manca la zona Home: indirizzo o `lat,lon` (facoltativo) |
| `strava_client_id` | | Client ID dell'app Strava (facoltativo) |
| `strava_client_secret` | | Client Secret dell'app Strava (facoltativo) |
| `log_level` | info | `debug`, `info`, `warning`, `error` |

`allow_workout_write` vale anche per rinomina attività e percorsi su Garmin.

## Note

- Elenco attività: è quello che l'integrazione tiene nelle sue entità (di solito le più recenti), non l'intero storico.
- I FIT scaricati restano in `/config/garmin_activities/` di Home Assistant e vengono riusati.
- Per gli allenamenti il server usa gli ID confermati dal README dell'integrazione e dal formato di
  python-garminconnect; se Garmin rifiuta uno step, l'errore di Home Assistant viene restituito a Claude.
- La cadenza di corsa e camminata nei FIT è per singola gamba: il server la restituisce in passi al minuto (×2).
- Non cancellare e ricreare lo stesso allenamento a ripetizione: ogni creazione passa da Garmin Connect.
