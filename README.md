# Garmin MCP – add-on per Home Assistant

Add-on che collega l'integrazione **Garmin Connect** di Home Assistant
([cyberjunky/home-assistant-garmin_connect](https://github.com/cyberjunky/home-assistant-garmin_connect))
a Claude tramite un **server MCP dedicato**, separato da quello di Home Assistant che espone tutte le entità:

- **Garmin → Claude:** elenco attività, riepilogo, **lap** e serie temporale lette dal **file FIT**,
  dati salute giornalieri (HRV, sonno, Body Battery…) e il loro andamento.
- **Claude → Garmin:** creazione, modifica, pianificazione e cancellazione di **allenamenti strutturati**
  in calendario su Garmin Connect, quindi sull'orologio.
- **Storico completo:** importa l'export dati di Garmin (zip) e ti permette di cercare tutte le attività,
  vedere i volumi per settimana/mese/anno, i migliori tempi e i lap anche delle attività di anni fa.
  Le attività nuove si aggiungono da sole. Vedi *Storico delle attività* nella Documentazione.
- **Percorsi:** crea tracce GPX su strade e sentieri reali (da A a B o ad anello di N km, partendo da casa o dalle zone di Home Assistant),
  con mappa di anteprima, e le carica tra i Percorsi di Garmin Connect inviandole all'orologio.
- **Nomi e descrizioni delle attività:** rinomina le attività svolte e scrive nella descrizione il confronto con l'allenamento pianificato,
  anche su Strava se lo colleghi (API ufficiali).

Percorsi su Garmin e rinomina usano un accesso diretto a Garmin Connect, facoltativo: tutto il resto passa
dall'integrazione. Vedi *Accesso diretto a Garmin* nella Documentazione.

Include **Tailscale con Funnel**: il server diventa raggiungibile da claude.ai con un indirizzo HTTPS
`https://garmin-mcp.<tua-tailnet>.ts.net/...`, senza aprire porte e senza esporre Home Assistant.

## Requisiti

- Integrazione Garmin Connect (HACS) installata e funzionante.
- Per claude.ai (web e app): un account Tailscale (gratuito) con Funnel abilitato, oppure un tunnel HTTPS tuo.
  Da Claude Code o Claude Desktop in rete locale basta l'indirizzo di casa.

## Installazione

1. In Home Assistant: **Impostazioni → Add-on → Store → ⋮ → Repository** e aggiungi
   `https://github.com/federicotallone/ha_addon_garminmcp`.
2. **⋮ → Controlla aggiornamenti**, poi installa **Garmin MCP** (la prima volta viene compilato: qualche minuto).

## Configurazione

### Dove trovare i parametri

| Opzione | Cosa inserire | Dove lo trovi |
|---|---|---|
| `access_token` | stringa casuale di almeno 16 caratteri (lettere, numeri, `-`, `_`) | **La crei tu**: `openssl rand -hex 24`, `python3 -c "import secrets; print(secrets.token_hex(24))"` o il generatore del password manager. Vuoto = generato al primo avvio e scritto una volta nel **Log**. |
| `allow_workout_write` | attivo / disattivo | Disattivo = solo lettura. |
| `tailscale_enabled` | attivo | — |
| `tailscale_authkey` | `tskey-auth-…` | [login.tailscale.com/admin/settings/keys](https://login.tailscale.com/admin/settings/keys) → **Generate auth key**: non *Ephemeral*, nessun tag, *Pre-approved* se usi l'approvazione dei dispositivi. |
| `tailscale_hostname` | `garmin-mcp` | Nome a scelta: diventa `https://<nome>.<tua-tailnet>.ts.net`. |
| `tailscale_funnel` | attivo | Necessario per claude.ai. |
| `garmin_email` / `garmin_password` | credenziali Garmin Connect | Facoltative: solo per rinominare attività e caricare percorsi. |
| `ors_api_key` | chiave OpenRouteService | Facoltativa, per i percorsi: gratuita su [account.heigit.org](https://account.heigit.org) (account OpenRouteService), chiave *Standard* nella dashboard. |
| `home_location` | indirizzo o `lat,lon` | Di solito vuoto: "casa" è la zona Home di Home Assistant. |
| `strava_client_id` / `strava_client_secret` | codici dell'app Strava | Facoltativi: [strava.com/settings/api](https://www.strava.com/settings/api), *Authorization Callback Domain* = `garmin-mcp.<tua-tailnet>.ts.net`. |

Il nome della tua tailnet (`<tua-tailnet>.ts.net`) è in
[login.tailscale.com/admin/dns](https://login.tailscale.com/admin/dns), voce *Tailnet name*.

### In breve

1. Crea la chiave Tailscale e compila le opzioni come nella tabella. **Salva**.
2. Scheda **Info**: attiva **Avvio all'accensione** e **Watchdog**, poi **Avvia**.
3. Scheda **Log**: copia l'indirizzo `https://garmin-mcp.<tua-tailnet>.ts.net/<access_token>/mcp`
   e metti il tuo token al posto di `<access_token>`.
4. In [login.tailscale.com/admin/machines](https://login.tailscale.com/admin/machines):
   `garmin-mcp` → **⋯** → **Disable key expiry**. Poi puoi svuotare `tailscale_authkey`.
5. Su claude.ai: **Impostazioni → Connettori → Aggiungi connettore personalizzato**, con l'indirizzo completo.

La guida completa, con i problemi più comuni e il formato degli allenamenti, è nella scheda
**Documentazione** dell'add-on ([DOCS.md](garmin_mcp/DOCS.md)). Ogni opzione ha anche una breve
descrizione direttamente nella scheda **Configurazione**.

**L'indirizzo completo contiene il token: trattalo come una password.** Chi lo conosce legge i tuoi dati
di salute e, con `allow_workout_write`, scrive nel tuo calendario Garmin.

## Note

L'integrazione Garmin Connect non usa API ufficiali di Garmin: se Garmin cambia qualcosa,
alcune funzioni possono smettere di funzionare finché l'integrazione non viene aggiornata.
