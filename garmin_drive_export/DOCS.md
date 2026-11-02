# Garmin Drive Export

Esporta su Google Drive le attività e i dati salute letti dall'integrazione
**Garmin Connect** (cyberjunky) e importa da Drive gli allenamenti pianificati.
Ogni `interval_minutes` l'add-on:

1. trova le entità dell'integrazione `garmin_connect`;
2. per ogni attività nuova chiama `garmin_connect.download_activity` nei formati scelti;
3. salva un'istantanea giornaliera dei sensori (HRV, sonno, Body Battery, readiness…);
4. importa in Garmin Connect gli allenamenti dei file in `plan/` (vedi sotto);
5. carica nella cartella Drive indicata i file nuovi e quelli cambiati. Su Drive non cancella mai niente.

## Struttura nella cartella Drive

```
<la tua cartella>/
  index.json                                   elenco attività, dalla più recente
  activities/2026-11-03_1830_running_123.csv   lap/split
  activities/2026-11-03_1830_running_123.fit   file originale dell'orologio
  activities/2026-11-03_1830_running_123.json  riepilogo dell'attività
  health/2026-11-03.json                       sensori del giorno (aggiornato a ogni giro)
  plan/2026-W45.json                           allenamenti da caricare su Garmin (li scrivi tu)
  plan_status/2026-W45.json                    esito dell'importazione
```

Una copia locale resta in `/share/garmin_export`.

## 1. Credenziali Google (una volta, circa 10 minuti)

Su https://console.cloud.google.com:

1. **Crea un progetto**, per esempio "HA Garmin".
2. **API e servizi → Libreria →** cerca *Google Drive API* → **Abilita**.
3. **Google Auth Platform → Branding / Panoramica → Inizia**:
   - nome app (es. "HA Garmin Export") ed email;
   - pubblico **Esterno**;
   - salva.
4. **Pubblico → Pubblica app → In produzione.** È importante: in modalità "Test" Google
   fa scadere l'autorizzazione dopo 7 giorni. Per uso personale non serve la verifica di Google.
5. **Client → Crea client →** tipo **App desktop** → crea.
   Copia **ID client** e **Client secret**.

## 2. ID della cartella Drive

Apri la cartella in Drive: l'ID è l'ultima parte dell'indirizzo.
`https://drive.google.com/drive/folders/`**`1AbCdEf...`**

## 3. Opzioni dell'add-on e autorizzazione

1. Inserisci `google_client_id`, `google_client_secret` e `drive_folder_id`, poi avvia l'add-on.
2. Arriva una **notifica in Home Assistant** con il link di autorizzazione (lo trovi anche nel log).
   Aprilo e accedi con il tuo account Google.
3. Google avvisa che l'app non è verificata, perché è la tua: clicca **Avanzate → Vai a … (non sicura)**
   e consenti.
4. Il browser finisce su `http://localhost/?code=...` e la pagina non si carica: è normale.
   **Copia l'intero indirizzo** nell'opzione `auth_code`, salva e riavvia l'add-on.
5. Nel log compare "Autorizzazione Google completata". Puoi svuotare `auth_code`.

L'autorizzazione dà accesso a Drive (scope `drive`), perché Google non permette di scrivere
in una cartella scelta da te con permessi più ristretti. L'add-on scrive solo nella cartella
indicata. Il token è salvato in `/addon_configs/<slug>_garmin_drive_export/google_token.json`.
Per revocarlo: https://myaccount.google.com/permissions

## Allenamenti pianificati (Drive → Garmin Connect)

Con `import_plan: true` l'add-on legge la sottocartella **`plan/`** della cartella Drive
(la crea lui al primo avvio). Ogni file `.json` descrive alcuni allenamenti:

```json
{
  "title": "Settimana R1",
  "workouts": [
    {
      "key": "r1-mar",
      "date": "2026-11-03",
      "workout": {
        "workoutName": "R1 · Facile 6 km + allunghi",
        "sportType": { "sportTypeId": 1, "sportTypeKey": "running" },
        "workoutSegments": [ { "segmentOrder": 1, "sportType": { "sportTypeId": 1, "sportTypeKey": "running" },
                               "workoutSteps": [ ... ] } ]
      }
    }
  ]
}
```

`workout` è il JSON degli allenamenti di Garmin Connect, lo stesso usato dall'azione
`garmin_connect.create_workout`. Quando un file è nuovo o cambia, l'add-on:

1. cancella da Garmin Connect gli allenamenti creati dalla versione precedente di quel file
   (solo quelli di oggi o futuri);
2. crea e mette in calendario quelli nuovi; gli allenamenti con data passata vengono saltati;
3. scrive l'esito in `plan_status/<nome file>` su Drive.

Se cancelli il file da Drive, vengono cancellati anche i suoi allenamenti futuri.
Se Garmin rifiuta un allenamento, l'errore finisce nell'esito e il file viene rielaborato
al giro successivo, senza creare doppioni.

## Opzioni

| Opzione | Default | Significato |
|---|---|---|
| `google_client_id` | | ID client OAuth (tipo App desktop) |
| `google_client_secret` | | client secret |
| `drive_folder_id` | | ID della cartella Drive di destinazione |
| `auth_code` | | indirizzo `http://localhost/?code=...` (serve solo per autorizzare) |
| `interval_minutes` | 30 | ogni quanto controllare |
| `formats` | csv, fit | formati da scaricare (`csv`, `fit`, `gpx`, `tcx`, `original`) |
| `health_snapshot` | true | salva i sensori del giorno |
| `import_plan` | true | importa gli allenamenti da `plan/` su Drive |
| `local_folder` | /share/garmin_export | copia locale |
| `backfill_limit` | 10 | al primo avvio esporta solo le N attività più recenti |

## Note

- Se cambi `drive_folder_id`, al giro successivo l'add-on ricarica tutto nella nuova cartella.
- `state.json` tiene traccia di attività e file già caricati: se lo cancelli, l'add-on riesporta
  senza creare doppioni (aggiorna i file con lo stesso nome).
- Se l'autorizzazione viene revocata, ricompare la notifica con il link.
