# Garmin MCP – add-on per Home Assistant

Add-on che collega l'integrazione **Garmin Connect** di Home Assistant
([cyberjunky/home-assistant-garmin_connect](https://github.com/cyberjunky/home-assistant-garmin_connect))
a un client AI (Claude) tramite un **server MCP dedicato**, separato da quello di Home Assistant
che espone tutte le entità:

- **Garmin → Claude:** elenco attività, riepilogo, **lap** e serie temporale lette dal **file FIT**, dati salute giornalieri (HRV, sonno, Body Battery…) e il loro andamento.
- **Claude → Garmin:** creazione, modifica, pianificazione e cancellazione di **allenamenti strutturati**
  in calendario su Garmin Connect, quindi sull'orologio.

## Installazione

1. In Home Assistant: **Impostazioni → Add-on → Store → ⋮ → Repository** e aggiungi
   `https://github.com/federicotallone/ha_addon_garminmcp`.
2. Installa **Garmin MCP**.
3. Segui la scheda **Documentazione** dell'add-on ([DOCS.md](garmin_mcp/DOCS.md)):
   token di accesso, esposizione dell'endpoint e collegamento a Claude.

## Requisiti

- Integrazione Garmin Connect (HACS) installata e funzionante.
- Per usarlo da Claude web/mobile: un indirizzo HTTPS raggiungibile da internet. L'add-on include
  Tailscale con Funnel (basta una chiave di autenticazione Tailscale); in alternativa un tunnel tuo.
  Da Claude Code o Claude Desktop in rete locale basta l'indirizzo di casa.

L'integrazione Garmin Connect non usa API ufficiali di Garmin: se Garmin cambia qualcosa,
alcune funzioni possono smettere di funzionare finché l'integrazione non viene aggiornata.
