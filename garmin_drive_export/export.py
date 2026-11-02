"""Garmin Drive Export: Home Assistant add-on.

Reads the entities of the Garmin Connect custom integration (cyberjunky),
downloads every new activity through the garmin_connect.download_activity
action, writes a daily health snapshot, and uploads everything to a Google
Drive folder (by id) with the user's own OAuth client. Standard library only.
"""
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

import gdrive
from plan import PlanImporter

HA_URL = os.environ.get("HA_URL", "http://supervisor/core/api")


def _supervisor_token():
    tok = os.environ.get("HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN")
    if tok:
        return tok
    # s6-overlay keeps the container environment here even when it is not exported
    try:
        with open("/run/s6/container_environment/SUPERVISOR_TOKEN") as f:
            return f.read().strip()
    except OSError:
        return ""


HA_TOKEN = _supervisor_token()
OPTIONS_PATH = os.environ.get("OPTIONS_PATH", "/data/options.json")
ADDON_CONFIG = os.environ.get("ADDON_CONFIG", "/config")          # /addon_configs/<slug>
HA_CONFIG_DIR = os.environ.get("HA_CONFIG_DIR", "/homeassistant")  # HA's /config, read-only
TOKEN_PATH = os.path.join(ADDON_CONFIG, "google_token.json")
STATE_PATH = os.path.join(ADDON_CONFIG, "state.json")

EXT = {"fit": "fit", "csv": "csv", "gpx": "gpx", "tcx": "tcx", "original": "zip"}
log = logging.getLogger("garmin_drive_export")


# ---------- Home Assistant API ----------
def ha_request(method, path, body=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(HA_URL + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {HA_TOKEN}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise PermissionError(
                "Home Assistant ha rifiutato il token dell'add-on (401). "
                + ("SUPERVISOR_TOKEN è vuoto: ricompila l'add-on." if not HA_TOKEN else
                   "Controlla che nel config.yaml ci sia homeassistant_api: true e ricompila.")) from None
        raise
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def garmin_entities():
    tpl = "{{ integration_entities('garmin_connect') | list | tojson }}"
    out = ha_request("POST", "/template", {"template": tpl})
    return json.loads(out) if isinstance(out, str) else out


def all_states():
    return {s["entity_id"]: s for s in ha_request("GET", "/states")}


# ---------- activities ----------
def find_activities(obj, found):
    """Collect every dict that carries an activityId, anywhere in the attributes."""
    if isinstance(obj, dict):
        if "activityId" in obj:
            aid = str(obj["activityId"])
            found[aid] = {**found.get(aid, {}), **obj}
        for v in obj.values():
            find_activities(v, found)
    elif isinstance(obj, list):
        for v in obj:
            find_activities(v, found)


def start_of(act):
    for k in ("startTimeLocal", "startTime", "startTimeGMT", "beginTimestamp"):
        v = act.get(k)
        if v is None:
            continue
        if isinstance(v, (int, float)):  # epoch ms
            return datetime.fromtimestamp(v / 1000)
        m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})", str(v))
        if m:
            return datetime.strptime(f"{m[1]} {m[2]}:{m[3]}", "%Y-%m-%d %H:%M")
    return None


def type_of(act):
    t = act.get("activityType")
    if isinstance(t, dict):
        t = t.get("typeKey") or t.get("typeId")
    return re.sub(r"[^a-z0-9_]+", "_", str(t or "activity").lower()).strip("_")


def base_name(aid, act):
    ts = start_of(act)
    stamp = ts.strftime("%Y-%m-%d_%H%M") if ts else "unknown-date"
    return f"{stamp}_{type_of(act)}_{aid}"


def paths_in(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from paths_in(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from paths_in(v)


def download(aid, fmt):
    """Call garmin_connect.download_activity and return the local path of the file."""
    resp = ha_request("POST", "/services/garmin_connect/download_activity?return_response",
                      {"activity_id": int(aid) if aid.isdigit() else aid, "file_format": fmt})
    ext = EXT[fmt]
    candidates = [p for p in paths_in(resp.get("service_response", resp) if isinstance(resp, dict) else resp)
                  if p.endswith("." + ext)]
    candidates.append(f"/config/garmin_activities/activity_{aid}.{ext}")
    for p in candidates:
        local = HA_CONFIG_DIR + p[len("/config"):] if p.startswith("/config/") else p
        if os.path.isfile(local):
            return local
    raise FileNotFoundError(f"file {fmt} dell'attività {aid} non trovato (risposta: {resp})")


def export_activities(found, opts, state, out_dir):
    done = state.setdefault("done", {})
    todo = [a for a in found if a not in done]
    todo.sort(key=lambda a: start_of(found[a]) or datetime.min, reverse=True)
    if not done and opts["backfill_limit"] >= 0:
        todo = todo[: opts["backfill_limit"]]
    os.makedirs(os.path.join(out_dir, "activities"), exist_ok=True)
    new = 0
    for aid in todo:
        act = found[aid]
        name = base_name(aid, act)
        try:
            files = []
            for fmt in opts["formats"]:
                src = download(aid, fmt)
                dst = os.path.join(out_dir, "activities", f"{name}.{EXT[fmt]}")
                shutil.copyfile(src, dst)
                files.append(os.path.basename(dst))
            with open(os.path.join(out_dir, "activities", f"{name}.json"), "w") as f:
                json.dump(act, f, ensure_ascii=False, indent=1, default=str)
            done[aid] = {"name": name, "files": files, "exported_at": datetime.now().isoformat(timespec="seconds")}
            new += 1
            log.info("Attività %s esportata (%s)", name, ", ".join(files))
        except (urllib.error.URLError, FileNotFoundError, OSError, ValueError) as e:
            log.warning("Attività %s non esportata, riprovo al prossimo giro: %s", aid, e)
    # cumulative index, newest first
    index = []
    for aid, info in done.items():
        act = found.get(aid) or state.setdefault("meta", {}).get(aid, {})
        if act:
            state.setdefault("meta", {})[aid] = {k: act.get(k) for k in
                ("activityName", "activityType", "startTimeLocal", "distance", "duration", "averageHR")}
        index.append({"id": aid, **info, **state["meta"].get(aid, {})})
    index.sort(key=lambda r: r["name"], reverse=True)
    with open(os.path.join(out_dir, "index.json"), "w") as f:
        json.dump(index, f, ensure_ascii=False, indent=1, default=str)
    return new


# ---------- health ----------
def export_health(entities, states, out_dir):
    snap = {}
    for eid in entities:
        s = states.get(eid)
        if not s:
            continue
        acts = {}
        find_activities(s.get("attributes", {}), acts)
        attrs = {} if acts else s.get("attributes", {})  # activity lists live in activities/
        snap[eid] = {"state": s.get("state"), "unit": s.get("attributes", {}).get("unit_of_measurement"),
                     "last_changed": s.get("last_changed"), "attributes": attrs}
    os.makedirs(os.path.join(out_dir, "health"), exist_ok=True)
    day = datetime.now().strftime("%Y-%m-%d")
    with open(os.path.join(out_dir, "health", f"{day}.json"), "w") as f:
        json.dump({"date": day, "taken_at": datetime.now().isoformat(timespec="seconds"), "entities": snap},
                  f, ensure_ascii=False, indent=1, default=str)


# ---------- Drive ----------
NOTIFY_ID = "garmin_drive_export_auth"


def notify(title, message):
    try:
        ha_request("POST", "/services/persistent_notification/create",
                   {"notification_id": NOTIFY_ID, "title": title, "message": message})
    except (urllib.error.URLError, OSError) as e:
        log.debug("Notifica non inviata: %s", e)


def dismiss():
    try:
        ha_request("POST", "/services/persistent_notification/dismiss", {"notification_id": NOTIFY_ID})
    except (urllib.error.URLError, OSError):
        pass


def ask_authorization(opts, reason):
    link = gdrive.auth_link(opts["google_client_id"])
    log.warning("Autorizzazione Google necessaria (%s). Apri questo link, autorizza e incolla nell'opzione "
                "'auth_code' l'indirizzo http://localhost/?code=... su cui finisci, poi riavvia l'add-on:\n%s", reason, link)
    notify("Garmin Drive Export: autorizza Google Drive",
           f"Motivo: {reason}.\n\n1. [Apri questo link]({link}) e autorizza l'accesso.\n"
           "2. Il browser finisce su una pagina `http://localhost/?code=...` che non si carica: è normale.\n"
           "3. Copia quell'indirizzo nell'opzione **auth_code** dell'add-on e riavvialo.")


def drive_client(opts):
    """Return a ready Drive client, or None if the user still has to authorize."""
    if not opts.get("google_client_id") or not opts.get("google_client_secret") or not opts.get("drive_folder_id"):
        log.error("Compila google_client_id, google_client_secret e drive_folder_id nelle opzioni dell'add-on.")
        return None
    drive = gdrive.Drive(opts["google_client_id"], opts["google_client_secret"], TOKEN_PATH)
    code = gdrive.parse_code(opts.get("auth_code"))
    if code and not drive.code_already_used(code):
        try:
            drive.exchange_code(code)
            log.info("Autorizzazione Google completata: token salvato. Puoi svuotare l'opzione auth_code.")
            dismiss()
        except gdrive.AuthRequired as e:
            if not drive.has_token():
                ask_authorization(opts, str(e))
                return None
            log.warning("Codice in auth_code non valido (%s): uso il token già salvato.", e)
    if not drive.has_token():
        ask_authorization(opts, "primo avvio")
        return None
    return drive


def sync(opts, out_dir):
    drive = drive_client(opts)
    if not drive:
        return False
    try:
        folder = drive.folder_info(opts["drive_folder_id"])
        state = load_state()
        if opts.get("import_plan", True):
            try:
                PlanImporter(ha_request, drive, out_dir).run(folder["id"], state)
            finally:
                save_state(state)
        sent = drive.sync(out_dir, folder["id"], state.setdefault("drive", {}))
        save_state(state)
        log.info("Drive: %d file caricati o aggiornati nella cartella '%s'", sent, folder.get("name"))
        return True
    except gdrive.AuthRequired as e:
        ask_authorization(opts, str(e))
    except (gdrive.DriveError, urllib.error.URLError, OSError) as e:
        log.error("Sincronizzazione con Drive non riuscita, riprovo al prossimo giro: %s", e)
    return False


# ---------- main loop ----------
def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, default=str)
    os.replace(tmp, STATE_PATH)


def run_once(opts):
    out_dir = opts["local_folder"]
    os.makedirs(out_dir, exist_ok=True)
    entities = garmin_entities()
    if not entities:
        log.warning("Nessuna entità dell'integrazione garmin_connect: è installata e configurata?")
        return
    states = all_states()
    found = {}
    for eid in entities:
        if eid in states:
            find_activities(states[eid].get("attributes", {}), found)
    state = load_state()
    new = export_activities(found, opts, state, out_dir)
    save_state(state)
    if opts.get("health_snapshot", True):
        export_health(entities, states, out_dir)
    log.info("%d entità lette, %d attività visibili, %d nuove esportate", len(entities), len(found), new)
    sync(opts, out_dir)


def main():
    with open(OPTIONS_PATH) as f:
        opts = json.load(f)
    logging.basicConfig(level=getattr(logging, opts.get("log_level", "info").upper()),
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    log.info("Token Supervisor %s", "presente" if HA_TOKEN else "ASSENTE: le chiamate a Home Assistant falliranno")
    once = "--once" in sys.argv
    while True:
        try:
            run_once(opts)
        except PermissionError as e:
            log.error("%s", e)
        except Exception:  # keep the add-on alive; next cycle retries
            log.exception("Ciclo non riuscito")
        if once:
            break
        time.sleep(opts["interval_minutes"] * 60)


if __name__ == "__main__":
    main()
