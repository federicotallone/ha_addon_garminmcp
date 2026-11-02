# Garmin Drive Export – add-on per Home Assistant

Add-on che collega l'integrazione **Garmin Connect** di Home Assistant
([cyberjunky/home-assistant-garmin_connect](https://github.com/cyberjunky/home-assistant-garmin_connect))
a una cartella **Google Drive**:

- **Garmin → Drive:** ogni nuova attività in CSV (lap/split) e FIT, più un'istantanea giornaliera
  dei sensori (HRV, sonno, Body Battery, readiness…).
- **Drive → Garmin:** i file JSON messi nella sottocartella `plan/` diventano allenamenti
  strutturati in calendario su Garmin Connect, quindi sull'orologio.

## Installazione

1. In Home Assistant: **Impostazioni → Add-on → Store → ⋮ → Repository** e aggiungi
   `https://github.com/federicotallone/ha_addon_garmindriveexport`.
2. Installa **Garmin Drive Export**.
3. Segui la scheda **Documentazione** dell'add-on ([DOCS.md](garmin_drive_export/DOCS.md)):
   credenziali OAuth di Google, ID della cartella Drive e autorizzazione.

## Requisiti

- Integrazione Garmin Connect (HACS) installata e funzionante.
- Un progetto Google Cloud con Google Drive API abilitata e un client OAuth di tipo *App desktop*.

L'integrazione Garmin Connect non usa API ufficiali di Garmin: se Garmin cambia qualcosa,
alcune funzioni possono smettere di funzionare finché l'integrazione non viene aggiornata.
