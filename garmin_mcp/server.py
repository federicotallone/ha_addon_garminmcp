"""Garmin MCP: Home Assistant add-on.

Dedicated MCP server on top of the Garmin Connect custom integration (cyberjunky).
Reads activities through the integration's entities, laps/records from the FIT file
downloaded with garmin_connect.download_activity, and saves structured workouts with
garmin_connect.create_workout / update / schedule / delete.
What the integration cannot do (renaming activities, courses) goes through a direct Garmin
session (garmin_direct.py); routes are built with Nominatim + OpenRouteService (routing.py).
Access control: the access token is part of the URL path (/<token>/mcp).
"""
import asyncio
import copy
import json
import logging
import math
import os
import re
import secrets
import sys
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
from urllib.parse import quote

import threading
import time

import httpx
from fitparse import FitFile
from mcp.server.fastmcp import FastMCP

from garmin_direct import COURSE_TYPES, DirectError, GarminDirect
from history import History
from routing import PROFILES, Router, RoutingError
from strava import Strava, StravaError

# ---------------------------------------------------------------- config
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
CREATED_PATH = os.path.join(ADDON_CONFIG, "workouts_created.json")
TOKEN_PATH = os.path.join(ADDON_CONFIG, "access_token")
EXT = {"fit": "fit", "csv": "csv", "gpx": "gpx", "tcx": "tcx", "original": "zip"}

try:
    with open(OPTIONS_PATH) as _f:
        OPTS = json.load(_f)
except (OSError, ValueError):
    OPTS = {}

logging.basicConfig(level=getattr(logging, str(OPTS.get("log_level", "info")).upper()),
                    format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("garmin_mcp")
logging.getLogger("httpx").setLevel(logging.WARNING)  # one INFO line per HA call is just noise
ALLOW_WRITE = bool(OPTS.get("allow_workout_write", True))


def _access_token():
    tok = str(OPTS.get("access_token") or "").strip()
    if not tok:
        try:
            with open(TOKEN_PATH) as f:
                tok = f.read().strip()
        except OSError:
            pass
    if not tok:
        tok = secrets.token_urlsafe(24)
        try:
            with open(TOKEN_PATH, "w") as f:
                f.write(tok)
            os.chmod(TOKEN_PATH, 0o600)
        except OSError as e:
            log.warning("Impossibile salvare il token generato: %s", e)
        log.warning("access_token non impostato: ne ho generato uno e salvato in %s.\n"
                    "Endpoint: http://<ip-ha>:8099/%s/mcp", TOKEN_PATH, tok)
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,}", tok):
        raise SystemExit("access_token non valido: servono almeno 16 caratteri tra lettere, numeri, - e _ "
                         "(es. openssl rand -hex 24).")
    return tok


ACCESS_TOKEN = _access_token()
HISTORY = History(ADDON_CONFIG)
DIRECT = GarminDirect(OPTS.get("garmin_email"), OPTS.get("garmin_password"),
                      os.environ.get("GARMIN_TOKEN_DIR", "/data/garmin_tokens"))
async def ha_zones():
    """Zones defined in Home Assistant (name and coordinates only)."""
    tpl = ("{% set ns = namespace(z=[]) %}{% for s in states.zone %}{% set ns.z = ns.z + [{"
           "'id': s.entity_id, 'name': s.name, 'lat': s.attributes.latitude, "
           "'lon': s.attributes.longitude, 'radius': s.attributes.radius}] %}{% endfor %}{{ ns.z | tojson }}")
    out = await ha_request("POST", "/template", {"template": tpl})
    return json.loads(out) if isinstance(out, str) else out


ROUTER = Router(ADDON_CONFIG, OPTS.get("ors_api_key"), OPTS.get("home_location"), ha_zones)
STRAVA = Strava(OPTS.get("strava_client_id"), OPTS.get("strava_client_secret"),
                os.environ.get("STRAVA_TOKEN_PATH", "/data/strava/tokens.json"))

mcp = FastMCP(
    "garmin-activities",
    host="0.0.0.0",
    port=8099,
    stateless_http=True,
    log_level="WARNING",  # uvicorn would log the token (it is in the path) at INFO
    streamable_http_path=f"/{ACCESS_TOKEN}/mcp",
)


# ---------------------------------------------------------------- Home Assistant API
async def ha_request(method, path, body=None, timeout=120):
    async with httpx.AsyncClient(base_url=HA_URL, headers={"Authorization": f"Bearer {HA_TOKEN}"},
                                 timeout=timeout) as c:
        r = await c.request(method, path, json=body)
    if r.status_code == 401:
        raise PermissionError(
            "Home Assistant ha rifiutato il token dell'add-on (401). "
            + ("SUPERVISOR_TOKEN è vuoto: ricompila l'add-on." if not HA_TOKEN else
               "Controlla che nel config.yaml ci sia homeassistant_api: true e ricompila."))
    if r.status_code >= 400:
        raise RuntimeError(f"Home Assistant {r.status_code} su {path}: {r.text[:400]}")
    try:
        return r.json()
    except ValueError:
        return r.text


async def garmin_entities():
    tpl = "{{ integration_entities('garmin_connect') | list | tojson }}"
    out = await ha_request("POST", "/template", {"template": tpl})
    return json.loads(out) if isinstance(out, str) else out


async def garmin_states():
    ents = await garmin_entities()
    if not ents:
        raise RuntimeError("Nessuna entità dell'integrazione garmin_connect: è installata e configurata?")
    states = {s["entity_id"]: s for s in await ha_request("GET", "/states")}
    return {e: states[e] for e in ents if e in states}


def _find_key(obj, keys):
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] not in (None, ""):
                return obj[k]
        for v in obj.values():
            found = _find_key(v, keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_key(v, keys)
            if found is not None:
                return found
    return None


def _resp(resp):
    return resp.get("service_response", resp) if isinstance(resp, dict) else resp


def _id(v):
    return int(v) if str(v).isdigit() else v


# ---------------------------------------------------------------- activities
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


async def all_activities():
    found = {}
    for s in (await garmin_states()).values():
        find_activities(s.get("attributes", {}), found)
    acts = sorted(found.values(), key=lambda a: start_of(a) or datetime.min, reverse=True)
    try:  # keep the local history complete
        await asyncio.to_thread(HISTORY.add_from_ha, acts, type_of)
    except Exception as e:  # noqa: BLE001 - history must never break live reads
        log.warning("Storico: aggiunta attività recenti non riuscita: %s", e)
    return acts


def _start_label(act):
    """Local start time as text; the integration gives startTime in UTC."""
    for k in ("startTimeLocal",):
        if act.get(k):
            return str(act[k])[:16].replace("T", " ")
    for k in ("startTimeGMT", "startTime"):
        v = act.get(k)
        if v:
            try:
                dt = datetime.fromisoformat(str(v).replace("Z", "+00:00").replace(" ", "T"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone().strftime("%Y-%m-%d %H:%M")
            except ValueError:
                continue
    return None


CORE_KEYS = ("activityId", "activityName", "startTimeLocal", "distance", "duration", "movingDuration",
             "averageHR", "maxHR", "calories", "elevationGain", "averageSpeed", "aerobicTrainingEffect",
             "anaerobicTrainingEffect", "vO2MaxValue", "avgPower", "normPower", "steps", "locationName")


def paths_in(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from paths_in(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from paths_in(v)


async def download(aid, fmt="fit"):
    """Call garmin_connect.download_activity and return the local path of the file."""
    ext = EXT[fmt]
    default = f"{HA_CONFIG_DIR}/garmin_activities/activity_{aid}.{ext}"
    if os.path.isfile(default):
        return default
    resp = await ha_request("POST", "/services/garmin_connect/download_activity?return_response",
                            {"activity_id": _id(str(aid)), "file_format": fmt})
    candidates = [p for p in paths_in(_resp(resp)) if p.endswith("." + ext)]
    candidates.append(f"/config/garmin_activities/activity_{aid}.{ext}")
    for p in candidates:
        local = HA_CONFIG_DIR + p[len("/config"):] if p.startswith("/config/") else p
        for _ in range(10):  # the file can show up a moment later
            if os.path.isfile(local):
                return local
            await asyncio.sleep(0.3)
    raise FileNotFoundError(f"file {fmt} dell'attività {aid} non trovato (risposta: {resp})")


# ---------------------------------------------------------------- FIT parsing
def _j(v):
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return [_j(x) for x in v]
    return v


def _first(d, *names):
    for n in names:
        if d.get(n) is not None:
            return d[n]
    return None


def _pace(speed):
    if not speed or speed <= 0:
        return None
    total = round(1000 / speed)
    return f"{total // 60}:{total % 60:02d}/km"


def _cad(v, sport):
    # running/walking cadence is stored per leg in FIT files: x2 = steps per minute
    if v is None:
        return None
    return v * 2 if sport in ("running", "walking", "hiking") else v


def _clean(d):
    return {k: _j(v) for k, v in d.items() if v is not None}


@lru_cache(maxsize=8)
def _parse(path, mtime):
    session, laps, records = {}, [], []
    for m in FitFile(path).get_messages():
        if m.name == "session" and not session:
            session = m.get_values()
        elif m.name == "lap":
            laps.append(m.get_values())
        elif m.name == "record":
            records.append(m.get_values())
    return session, laps, records


async def _load(activity_id):
    """FIT from the imported history if available (no Garmin call), else via the integration."""
    p = await asyncio.to_thread(HISTORY.fit_path, activity_id)
    if not p:
        p = await download(activity_id, "fit")
    return await asyncio.to_thread(_parse, p, os.path.getmtime(p))


def _session_out(s):
    sport = s.get("sport")
    speed = _first(s, "enhanced_avg_speed", "avg_speed")
    return _clean({
        "sport": sport, "sub_sport": s.get("sub_sport"), "start_time": s.get("start_time"),
        "elapsed_s": s.get("total_elapsed_time"), "timer_s": s.get("total_timer_time"),
        "distance_m": s.get("total_distance"), "avg_speed_ms": speed, "avg_pace": _pace(speed),
        "max_speed_ms": _first(s, "enhanced_max_speed", "max_speed"),
        "avg_hr": s.get("avg_heart_rate"), "max_hr": s.get("max_heart_rate"), "min_hr": s.get("min_heart_rate"),
        "avg_cadence": _cad(s.get("avg_cadence"), sport), "max_cadence": _cad(s.get("max_cadence"), sport),
        "avg_power": s.get("avg_power"), "max_power": s.get("max_power"),
        "normalized_power": s.get("normalized_power"), "tss": s.get("training_stress_score"),
        "intensity_factor": s.get("intensity_factor"),
        "ascent_m": s.get("total_ascent"), "descent_m": s.get("total_descent"),
        "calories": s.get("total_calories"), "avg_temp_c": s.get("avg_temperature"),
        "aerobic_training_effect": s.get("total_training_effect"),
        "anaerobic_training_effect": s.get("total_anaerobic_training_effect"),
        "num_laps": s.get("num_laps"),
    })


def _lap_out(i, l, sport):
    speed = _first(l, "enhanced_avg_speed", "avg_speed")
    return _clean({
        "lap": i + 1, "start_time": l.get("start_time"),
        "elapsed_s": l.get("total_elapsed_time"), "timer_s": l.get("total_timer_time"),
        "distance_m": l.get("total_distance"), "avg_speed_ms": speed, "avg_pace": _pace(speed),
        "max_speed_ms": _first(l, "enhanced_max_speed", "max_speed"),
        "avg_hr": l.get("avg_heart_rate"), "max_hr": l.get("max_heart_rate"),
        "avg_cadence": _cad(l.get("avg_cadence"), sport),
        "avg_power": l.get("avg_power"), "max_power": l.get("max_power"),
        "ascent_m": l.get("total_ascent"), "descent_m": l.get("total_descent"),
        "calories": l.get("total_calories"), "avg_temp_c": l.get("avg_temperature"),
        "trigger": l.get("lap_trigger"), "intensity": l.get("intensity"),
        "workout_step": l.get("wkt_step_index"),
    })


# ---------------------------------------------------------------- workout validation
# IDs confirmed by the integration README and the Garmin workout JSON used by python-garminconnect.
STEP_TYPES = {1: "warmup", 2: "cooldown", 3: "interval", 4: "recovery", 5: "rest", 6: "repeat"}
END_CONDITIONS = {1: "lap.button", 2: "time", 3: "distance", 7: "iterations", 10: "reps"}
TARGET_TYPES = {1: "no.target", 2: "power.zone", 4: "heart.rate.zone", 6: "pace.zone"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

WORKOUT_HELP = """\
FORMATO ALLENAMENTO (JSON di Garmin Connect, passato nel campo 'workout')

ID principali (Garmin considera valido l'ID, non il nome):
- sportType: running=1, cycling=2, swimming=4, strength_training=5
  (key: 'running', 'cycling', 'swimming', 'strength_training'; tutti verificati su Garmin Connect)
  Nuoto in piscina: al livello del workout servono anche
  "poolLength": 25.0, "poolLengthUnit": {"unitId": 1, "unitKey": "meter"}
  Forza/palestra: basta uno step 'interval' a tempo senza target (es. 3600 s)
- stepType: warmup=1, cooldown=2, interval=3, recovery=4, rest=5, repeat=6
- endCondition: lap.button=1 (fine col tasto lap), time=2 (secondi), distance=3 (metri), iterations=7, reps=10
- targetType: no.target=1, power.zone=2, heart.rate.zone=4, pace.zone=6
Target: usa 'zoneNumber' (zona 1-5) OPPURE 'targetValueOne'/'targetValueTwo', mai entrambi.
- heart.rate.zone: targetValueOne = bpm minimo, targetValueTwo = bpm massimo
- pace.zone: valori in METRI AL SECONDO, One = limite piu' lento, Two = piu' veloce.
  m/s = 1000 / (minuti*60 + secondi) per km. Es. 4:15/km = 3.9216, 4:00/km = 4.1667
- endConditionValue: secondi per time, metri per distance.
Gruppo di ripetute: type 'RepeatGroupDTO' con numberOfIterations e workoutSteps annidati.
Gli step hanno type 'ExecutableStepDTO'. stepOrder, endCondition dei gruppi e target mancanti
(= no.target) vengono completati dal server.

ESEMPIO (corsa: 10' riscaldamento, 5 x 1 km a 4:15-4:00/km con 2' di recupero, 10' defaticamento)
{
  "workoutName": "5x1000 ritmo 10k",
  "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
  "workoutSegments": [{
    "segmentOrder": 1,
    "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
    "workoutSteps": [
      {"type": "ExecutableStepDTO", "stepOrder": 1,
       "stepType": {"stepTypeId": 1, "stepTypeKey": "warmup"},
       "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"}, "endConditionValue": 600,
       "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"}},
      {"type": "RepeatGroupDTO", "stepOrder": 2, "numberOfIterations": 5,
       "workoutSteps": [
         {"type": "ExecutableStepDTO", "stepOrder": 1,
          "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
          "endCondition": {"conditionTypeId": 3, "conditionTypeKey": "distance"}, "endConditionValue": 1000,
          "targetType": {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone"},
          "targetValueOne": 3.9216, "targetValueTwo": 4.1667},
         {"type": "ExecutableStepDTO", "stepOrder": 2,
          "stepType": {"stepTypeId": 4, "stepTypeKey": "recovery"},
          "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"}, "endConditionValue": 120,
          "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"}}
       ]},
      {"type": "ExecutableStepDTO", "stepOrder": 3,
       "stepType": {"stepTypeId": 2, "stepTypeKey": "cooldown"},
       "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"}, "endConditionValue": 600,
       "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"}}
    ]
  }]
}

CONSIGLIO: chiama prima create_workout con dry_run=true per validare, mostra il riepilogo
all'utente e salva solo dopo la sua conferma.
"""


def _pair(obj, id_key, key_key, table, where, errors):
    if not isinstance(obj, dict) or obj.get(id_key) is None:
        errors.append(f"{where}: manca o senza {id_key}")
        return None
    i = obj[id_key]
    if i in table:
        if obj.get(key_key) is None:
            obj[key_key] = table[i]
        elif obj[key_key] != table[i]:
            errors.append(f"{where}: {id_key}={i} è '{table[i]}', non '{obj[key_key]}' (Garmin considera valido l'ID)")
    return i


def _check_steps(steps, where, errors):
    if not isinstance(steps, list) or not steps:
        errors.append(f"{where}: lista di step mancante o vuota")
        return
    for n, st in enumerate(steps, 1):
        w = f"{where}[{n}]"
        if not isinstance(st, dict):
            errors.append(f"{w}: non è un oggetto")
            continue
        st.setdefault("stepOrder", n)
        t = st.get("type")
        if t == "RepeatGroupDTO":
            it = st.get("numberOfIterations")
            if not isinstance(it, int) or isinstance(it, bool) or it < 1:
                errors.append(f"{w}: numberOfIterations deve essere un intero >= 1")
                continue
            st.setdefault("stepType", {"stepTypeId": 6, "stepTypeKey": "repeat"})
            st.setdefault("endCondition", {"conditionTypeId": 7, "conditionTypeKey": "iterations"})
            st.setdefault("endConditionValue", float(it))
            _pair(st["stepType"], "stepTypeId", "stepTypeKey", STEP_TYPES, w + ".stepType", errors)
            _pair(st["endCondition"], "conditionTypeId", "conditionTypeKey", END_CONDITIONS,
                  w + ".endCondition", errors)
            _check_steps(st.get("workoutSteps"), w + ".workoutSteps", errors)
        elif t == "ExecutableStepDTO":
            _pair(st.get("stepType"), "stepTypeId", "stepTypeKey", STEP_TYPES, w + ".stepType", errors)
            cid = _pair(st.get("endCondition"), "conditionTypeId", "conditionTypeKey", END_CONDITIONS,
                        w + ".endCondition", errors)
            val = st.get("endConditionValue")
            if cid != 1 and cid is not None and (not isinstance(val, (int, float)) or val <= 0):
                errors.append(f"{w}: endConditionValue deve essere un numero > 0")
            tt = st.setdefault("targetType", {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"})
            tid = _pair(tt, "workoutTargetTypeId", "workoutTargetTypeKey", TARGET_TYPES, w + ".targetType", errors)
            one, two, zone = st.get("targetValueOne"), st.get("targetValueTwo"), st.get("zoneNumber")
            if zone is not None and (one is not None or two is not None):
                errors.append(f"{w}: usa zoneNumber oppure targetValueOne/Two, non entrambi")
            if tid in (2, 4, 6) and zone is None and (one is None or two is None):
                errors.append(f"{w}: il target {TARGET_TYPES[tid]} richiede zoneNumber o targetValueOne e targetValueTwo")
            if tid == 6 and one is not None and two is not None:
                if not all(isinstance(x, (int, float)) and 0.5 <= x <= 12 for x in (one, two)):
                    errors.append(f"{w}: pace.zone vuole m/s (es. 4:15/km = 3.92), non min/km o secondi")
        else:
            errors.append(f"{w}: 'type' deve essere ExecutableStepDTO o RepeatGroupDTO")


def validate_workout(workout):
    """Return (normalized_workout, errors)."""
    if isinstance(workout, str):
        try:
            workout = json.loads(workout)
        except ValueError as e:
            return None, [f"JSON non valido: {e}"]
    if not isinstance(workout, dict):
        return None, ["'workout' deve essere un oggetto JSON"]
    wk, errors = copy.deepcopy(workout), []
    if not wk.get("workoutName"):
        errors.append("manca workoutName")
    sp = wk.get("sportType")
    if not isinstance(sp, dict) or sp.get("sportTypeId") is None or not sp.get("sportTypeKey"):
        errors.append("sportType deve avere sportTypeId e sportTypeKey (es. 1 / running)")
    elif sp.get("sportTypeId") == 4 and not wk.get("poolLength"):
        errors.append("nuoto: servono poolLength (es. 25.0) e poolLengthUnit "
                      "({'unitId': 1, 'unitKey': 'meter'}) al livello del workout")
    segs = wk.get("workoutSegments")
    if not isinstance(segs, list) or not segs:
        errors.append("workoutSegments mancante o vuoto")
    else:
        for k, seg in enumerate(segs, 1):
            if not isinstance(seg, dict):
                errors.append(f"workoutSegments[{k}]: non è un oggetto")
                continue
            seg.setdefault("segmentOrder", k)
            if isinstance(sp, dict):
                seg.setdefault("sportType", sp)
            _check_steps(seg.get("workoutSteps"), f"workoutSegments[{k}].workoutSteps", errors)
    return wk, errors


def _check_date(d):
    if not isinstance(d, str) or not DATE_RE.match(d):
        raise ValueError("date deve essere in formato AAAA-MM-GG")
    try:
        parsed = datetime.strptime(d, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"data inesistente: {d}") from None
    if parsed < date.today():
        raise ValueError(f"la data {d} è nel passato")


def _need_write():
    if not ALLOW_WRITE:
        raise PermissionError("Scrittura su Garmin Connect disabilitata (allenamenti, nomi attività, percorsi): "
                              "attiva 'allow_workout_write' nelle opzioni dell'add-on.")


def _load_created():
    try:
        with open(CREATED_PATH) as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_created(items):
    try:
        tmp = CREATED_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(items, f, ensure_ascii=False, indent=1, default=str)
        os.replace(tmp, CREATED_PATH)
    except OSError as e:
        log.warning("Registro allenamenti non aggiornato: %s", e)


def _forget(workout_id):
    items = [e for e in _load_created() if str(e.get("workout_id")) != str(workout_id)]
    _save_created(items)


# ---------------------------------------------------------------- MCP tools: activities
@mcp.tool()
async def list_activities(limit: int = 10, activity_type: str | None = None, full: bool = False) -> dict:
    """Elenca le attività Garmin recenti viste dall'integrazione Home Assistant, dalla più recente.

    activity_type: filtro opzionale, es. 'running', 'cycling'. full=true restituisce tutti i campi.
    Ogni voce ha 'activityId', da usare negli altri tool.
    """
    acts = await all_activities()
    if activity_type:
        acts = [a for a in acts if activity_type.lower() in type_of(a)]
    out = []
    for a in acts[: max(1, limit)]:
        row = a if full else {k: a[k] for k in CORE_KEYS if a.get(k) is not None}
        out.append({"start": _start_label(a), **row, "activityType": type_of(a)})
    return {"count": len(out), "activities": out,
            "note": "Solo le attività recenti tenute dall'integrazione: per lo storico usa search_activities."}


@mcp.tool()
async def refresh_activities() -> dict:
    """Forza il polling dell'integrazione Garmin (utile subito dopo la sincronizzazione dell'orologio)."""
    targets = []
    for eid, s in (await garmin_states()).items():
        found = {}
        find_activities(s.get("attributes", {}), found)
        if found:
            targets.append(eid)
    if targets:
        await ha_request("POST", "/services/homeassistant/update_entity", {"entity_id": targets})
    return {"refreshed": targets}


@mcp.tool()
async def get_activity_summary(activity_id: int) -> dict:
    """Riepilogo completo di un'attività dal file FIT (sessione): distanza, tempi, FC, cadenza,
    potenza, dislivello, training effect... Scarica il FIT tramite l'integrazione se serve."""
    session, laps, records = await _load(activity_id)
    entry = next((a for a in await all_activities() if str(a.get("activityId")) == str(activity_id)), None)
    return {"activity_id": activity_id, "session": _session_out(session),
            "num_laps_in_file": len(laps), "num_records_in_file": len(records),
            "home_assistant_entry": entry}


@mcp.tool()
async def get_activity_laps(activity_id: int) -> dict:
    """Lap di un'attività (dal FIT): distanza, tempo, passo, FC, cadenza, potenza, dislivello,
    trigger del lap e step dell'allenamento strutturato (workout_step)."""
    session, laps, _ = await _load(activity_id)
    sport = session.get("sport")
    return {"activity_id": activity_id, "sport": sport, "lap_count": len(laps),
            "laps": [_lap_out(i, l, sport) for i, l in enumerate(laps)]}


@mcp.tool()
async def get_activity_records(activity_id: int, max_points: int = 300, include_gps: bool = False) -> dict:
    """Serie temporale (FC, passo, altitudine, cadenza, potenza...) dal FIT, sottocampionata a
    max_points punti (10-2000). include_gps aggiunge latitudine/longitudine."""
    session, _, records = await _load(activity_id)
    sport = session.get("sport")
    max_points = max(10, min(max_points, 2000))
    step = max(1, math.ceil(len(records) / max_points))
    t0 = records[0].get("timestamp") if records else None
    out = []
    for r in records[::step]:
        ts, speed = r.get("timestamp"), _first(r, "enhanced_speed", "speed")
        row = {"t_s": int((ts - t0).total_seconds()) if ts and t0 else None,
               "distance_m": r.get("distance"), "hr": r.get("heart_rate"), "speed_ms": speed,
               "pace": _pace(speed), "altitude_m": _first(r, "enhanced_altitude", "altitude"),
               "cadence": _cad(r.get("cadence"), sport), "power": r.get("power"),
               "temp_c": r.get("temperature")}
        if include_gps and r.get("position_lat") is not None:
            row["lat"] = round(r["position_lat"] * 180 / 2**31, 6)
            row["lon"] = round(r["position_long"] * 180 / 2**31, 6)
        out.append(_clean(row))
    return {"activity_id": activity_id, "total_records": len(records), "downsample_step": step, "records": out}


# ---------------------------------------------------------------- MCP tools: history
def _fmt_dur(s):
    if s is None:
        return None
    s = int(round(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _is_foot(t):
    return bool(t) and any(k in t for k in ("running", "walking", "hiking"))


def _hist_row(r):
    km = (r["distance_m"] or 0) / 1000
    t = r["duration_s"]
    out = {"activityId": r["id"], "start": (r["start_local"] or "")[:16] or None, "type": r["type"],
           "name": r["name"], "location": r["location"], "km": round(km, 2) if km else None,
           "time": _fmt_dur(t), "avg_hr": r["avg_hr"], "max_hr": r["max_hr"],
           "elev_gain_m": round(r["elev_gain_m"]) if r["elev_gain_m"] is not None else None,
           "has_fit": bool(r["fit_member"])}
    if km and t:
        out["pace" if _is_foot(r["type"]) else "speed_kmh"] = (
            _pace(km * 1000 / t) if _is_foot(r["type"]) else round(km / (t / 3600), 1))
    return _clean(out)


def _hist_filter(date_from, date_to, activity_type):
    where, args = ["parent = 0", "start_local IS NOT NULL"], []
    if date_from:
        _ = date.fromisoformat(date_from)
        where.append("start_local >= ?"); args.append(date_from)
    if date_to:
        _ = date.fromisoformat(date_to)
        where.append("start_local < date(?, '+1 day')"); args.append(date_to)
    if activity_type:
        where.append("type LIKE ?"); args.append(f"%{activity_type.lower()}%")
    return where, args


def _history_ready():
    if HISTORY.status.get("state") == "importing":
        return {"warning": f"Importazione dello storico in corso: {HISTORY.status.get('message')}. "
                           "I risultati possono essere incompleti."}
    return {}


@mcp.tool()
async def history_status() -> dict:
    """Stato dello storico locale: numero di attività, periodo coperto, quante hanno il file FIT,
    importazioni fatte e file in attesa nella cartella di importazione."""
    return await asyncio.to_thread(HISTORY.info)


@mcp.tool()
async def search_activities(date_from: str | None = None, date_to: str | None = None,
                            activity_type: str | None = None, min_km: float | None = None,
                            max_km: float | None = None, text: str | None = None,
                            sort: str = "date", limit: int = 50) -> dict:
    """Cerca nello STORICO completo delle attività (export Garmin importato + attività nuove viste
    dall'integrazione). Date AAAA-MM-GG. activity_type: es. 'running' (include trail/treadmill),
    'cycling', 'swimming'. text cerca in nome e luogo (es. 'Firenze', 'Maratona').
    sort: 'date' (più recenti prima), 'distance' (più lunghe prima), 'pace' (più veloci prima).
    Ogni voce ha activityId, utilizzabile con get_activity_laps / get_activity_summary."""
    where, args = _hist_filter(date_from, date_to, activity_type)
    if min_km is not None:
        where.append("distance_m >= ?"); args.append(min_km * 1000)
    if max_km is not None:
        where.append("distance_m <= ?"); args.append(max_km * 1000)
    if text:
        where.append("(name LIKE ? OR location LIKE ?)"); args += [f"%{text}%", f"%{text}%"]
    order = {"date": "start_utc DESC", "distance": "distance_m DESC",
             "pace": "distance_m / NULLIF(duration_s, 0) DESC"}.get(sort, "start_utc DESC")
    limit = max(1, min(int(limit), 500))
    sql = f"SELECT * FROM activities WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
    rows = await asyncio.to_thread(HISTORY.query, sql, (*args, limit))
    total = (await asyncio.to_thread(
        HISTORY.query, f"SELECT COUNT(*) n FROM activities WHERE {' AND '.join(where)}", tuple(args)))[0]["n"]
    return {**_history_ready(), "total_matches": total, "returned": len(rows),
            "activities": [_hist_row(r) for r in rows]}


def _period_key(d, period):
    if period == "week":
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"
    return d.strftime("%Y-%m") if period == "month" else d.strftime("%Y")


def _period_starts(start, end, period):
    keys, d = [], start
    while d <= end:
        k = _period_key(d, period)
        if not keys or keys[-1] != k:
            keys.append(k)
        d += timedelta(days=1)
    return keys


@mcp.tool()
async def training_volume(date_from: str | None = None, date_to: str | None = None,
                          period: str = "week", activity_type: str | None = "running") -> dict:
    """Volume di allenamento dallo storico, raggruppato per 'week' (settimana ISO), 'month' o 'year':
    numero di uscite, km, ore, uscita più lunga, passo medio (corsa), dislivello, FC media.
    Include anche i periodi vuoti, così si vedono le pause. Default: ultime 16 settimane / 12 mesi /
    tutto lo storico. activity_type=None per tutti gli sport."""
    if period not in ("week", "month", "year"):
        raise ValueError("period deve essere 'week', 'month' o 'year'")
    end = date.fromisoformat(date_to) if date_to else date.today()
    if date_from:
        start = date.fromisoformat(date_from)
    elif period == "week":
        start = end - timedelta(weeks=16)
    elif period == "month":
        start = (end.replace(day=1) - timedelta(days=330)).replace(day=1)
    else:
        first = (await asyncio.to_thread(HISTORY.query, "SELECT MIN(start_local) d FROM activities"))[0]["d"]
        start = date.fromisoformat(first[:10]) if first else end
    where, args = _hist_filter(start.isoformat(), end.isoformat(), activity_type)
    rows = await asyncio.to_thread(HISTORY.query, f"SELECT * FROM activities WHERE {' AND '.join(where)}",
                                   tuple(args))
    agg = {k: {"period": k, "activities": 0, "km": 0.0, "hours": 0.0, "longest_km": 0.0,
               "elev_gain_m": 0.0, "_hr_t": 0.0, "_hr_sum": 0.0, "_run_m": 0.0, "_run_s": 0.0}
           for k in _period_starts(start, end, period)}
    for r in rows:
        k = _period_key(date.fromisoformat(r["start_local"][:10]), period)
        if k not in agg:
            continue
        a, km, t = agg[k], (r["distance_m"] or 0) / 1000, r["duration_s"] or 0
        a["activities"] += 1; a["km"] += km; a["hours"] += t / 3600
        a["longest_km"] = max(a["longest_km"], km); a["elev_gain_m"] += r["elev_gain_m"] or 0
        if r["avg_hr"] and t:
            a["_hr_t"] += t; a["_hr_sum"] += r["avg_hr"] * t
        if _is_foot(r["type"]) and km and t:
            a["_run_m"] += km * 1000; a["_run_s"] += t
    out = []
    for a in agg.values():
        row = {"period": a["period"], "activities": a["activities"], "km": round(a["km"], 1),
               "hours": round(a["hours"], 1), "longest_km": round(a["longest_km"], 1),
               "elev_gain_m": round(a["elev_gain_m"])}
        if a["_hr_t"]:
            row["avg_hr"] = round(a["_hr_sum"] / a["_hr_t"])
        if a["_run_s"]:
            row["avg_pace"] = _pace(a["_run_m"] / a["_run_s"])
        out.append(row)
    n = len(out) or 1
    return {**_history_ready(), "from": start.isoformat(), "to": end.isoformat(), "period": period,
            "activity_type": activity_type, "totals": {
                "activities": sum(r["activities"] for r in out), "km": round(sum(r["km"] for r in out), 1),
                "avg_km_per_period": round(sum(r["km"] for r in out) / n, 1)},
            "periods": out}


BEST_DISTANCES = {"5K": (5000, 4900, 5300), "10K": (10000, 9800, 10700),
                  "Mezza maratona": (21097.5, 20700, 21800), "Maratona": (42195, 41700, 43800)}


@mcp.tool()
async def best_efforts(activity_type: str = "running", year: int | None = None, top: int = 3) -> dict:
    """Migliori tempi dallo storico su 5K, 10K, mezza e maratona (attività intere con distanza vicina
    a quella standard). time_at_distance: se il GPS ha misurato meno della distanza standard il tempo è
    riportato proporzionalmente, se ha misurato di più resta il tempo reale. year: limita a un anno.
    Nota: considera attività intere, non i migliori tratti dentro un'attività più lunga."""
    top = max(1, min(int(top), 20))
    out = {}
    for label, (target, lo, hi) in BEST_DISTANCES.items():
        where, args = _hist_filter(f"{year}-01-01" if year else None, f"{year}-12-31" if year else None,
                                   activity_type)
        where += ["distance_m BETWEEN ? AND ?", "duration_s > 0"]
        args += [lo, hi]
        # GPS often measures races long: then the real time stands; a short track is scaled up
        rows = await asyncio.to_thread(
            HISTORY.query, f"SELECT * FROM activities WHERE {' AND '.join(where)} "
                           f"ORDER BY duration_s * MAX(1.0, ? / distance_m) LIMIT ?", (*args, target, top))
        out[label] = [{**_hist_row(r),
                       "time_at_distance": _fmt_dur(r["duration_s"] * max(1.0, target / r["distance_m"]))}
                      for r in rows]
    return {**_history_ready(), "activity_type": activity_type, "year": year, "best": out}


# ---------------------------------------------------------------- MCP tools: daily health
# attributes that hold activity/workout lists or routes: those sensors are not "health"
NON_HEALTH_ATTRS = ("last_activities", "last_workouts", "upcoming", "polyline", "workouts")
META_ATTRS = ("friendly_name", "unit_of_measurement", "icon", "device_class", "state_class", "attribution")
HEALTH_KEYWORDS = ("hrv", "sleep", "body_battery", "resting_heart", "stress", "training_readiness",
                   "training_status", "vo2", "respiration", "spo2", "pulse_ox")


def _is_health(state):
    attrs = state.get("attributes", {})
    if any(k in attrs for k in NON_HEALTH_ATTRS):
        return False
    found = {}
    find_activities(attrs, found)
    return not found


# sensors that are not about the athlete's current state: hidden unless all_sensors=true
NOISE_KEYWORDS = ("lifetime", "badge", "goal", "solar", "devices", "connected_sensors", "alarm",
                  "chronological_age", "hydration", "blood_pressure", "calendar.", "floors",
                  "upcoming_events", "training_plan", "today_s_scheduled", "last_synced", "last_workout")


@mcp.tool()
async def get_daily_health(include_attributes: bool = False, name_filter: str | None = None,
                           all_sensors: bool = False) -> dict:
    """Valori attuali dei sensori salute/benessere dell'integrazione Garmin: HRV, sonno, Body Battery,
    stress, FC a riposo, training readiness/status, VO2max, passi... (tutto tranne attività e allenamenti).

    name_filter: testo da cercare in entity_id o nome (es. 'hrv', 'sleep').
    include_attributes=true aggiunge gli attributi di ogni sensore (es. baseline HRV, fasi del sonno).
    Di default nasconde i sensori senza valore e quelli non legati alla forma (totali storici, badge,
    obiettivi, idratazione...): all_sensors=true li mostra tutti."""
    rows, hidden = [], 0
    for eid, s in sorted((await garmin_states()).items()):
        if not _is_health(s):
            continue
        attrs = s.get("attributes", {})
        name = attrs.get("friendly_name") or eid
        if name_filter and name_filter.lower() not in f"{eid} {name}".lower():
            continue
        if not all_sensors and not name_filter and (
                s.get("state") in ("unknown", "unavailable", None, "")
                or any(k in eid for k in NOISE_KEYWORDS)):
            hidden += 1
            continue
        row = {"entity_id": eid, "name": name, "state": s.get("state"),
               "unit": attrs.get("unit_of_measurement"), "last_changed": s.get("last_changed")}
        if include_attributes:
            extra = {k: v for k, v in attrs.items()
                     if k not in META_ATTRS and len(json.dumps(v, default=str)) <= 2000}
            if extra:
                row["attributes"] = extra
        rows.append(row)
    return {"date": date.today().isoformat(), "count": len(rows), "hidden": hidden, "sensors": rows}


def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


@mcp.tool()
async def get_health_history(entity_ids: list[str] | None = None, days: int = 7) -> dict:
    """Andamento giorno per giorno (ultimo valore di ogni giorno) dei sensori salute Garmin,
    dalla cronologia di Home Assistant. Utile per vedere il trend di HRV, sonno, FC a riposo, Body Battery.

    entity_ids: sensori da get_daily_health (solo dell'integrazione Garmin); se omesso usa HRV, sonno,
    Body Battery, FC a riposo, stress e training readiness. days: 1-60."""
    days = max(1, min(int(days), 60))
    states = await garmin_states()
    health = [e for e, s in states.items() if _is_health(s)]
    if entity_ids:
        unknown = [e for e in entity_ids if e not in health]
        if unknown:
            raise ValueError(f"Non sono sensori salute dell'integrazione Garmin: {unknown}. "
                             "Usa gli entity_id restituiti da get_daily_health.")
        chosen = list(entity_ids)
    else:
        chosen = [e for e in health if any(k in e for k in HEALTH_KEYWORDS)]
    if not chosen:
        return {"days": days, "series": {}, "note": "nessun sensore salute trovato"}
    start = (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")
    path = (f"/history/period/{quote(start)}?filter_entity_id={quote(','.join(chosen))}"
            "&minimal_response&no_attributes")
    data = await ha_request("GET", path)
    series = {}
    for hist in data if isinstance(data, list) else []:
        if not hist:
            continue
        eid = hist[0].get("entity_id")
        per_day = {}
        for h in hist:
            ts = h.get("last_changed") or h.get("last_updated")
            if not ts or h.get("state") in ("unknown", "unavailable", None):
                continue
            try:
                day = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().date().isoformat()
            except ValueError:
                continue
            v = _num(h["state"])
            per_day[day] = v if v is not None else h["state"]
        series[eid] = [{"date": d, "value": v} for d, v in sorted(per_day.items())]
    return {"days": days, "series": series}


# ---------------------------------------------------------------- MCP tools: workouts
@mcp.tool()
async def workout_format_help() -> str:
    """Spiega il formato JSON degli allenamenti Garmin (ID di step, condizioni, target, passo in m/s)
    con un esempio completo. Chiamalo PRIMA di costruire un allenamento per create_workout."""
    return WORKOUT_HELP


@mcp.tool()
async def list_workouts() -> dict:
    """Allenamenti salvati su Garmin Connect (attributo 'last_workouts' dell'integrazione) con i loro
    workout_id, più gli ultimi creati tramite questo server."""
    states = await garmin_states()
    hit = next(((e, s["attributes"]["last_workouts"]) for e, s in states.items()
                if "last_workouts" in s.get("attributes", {})), None)
    return {"entity": hit[0] if hit else None, "workouts": hit[1] if hit else None,
            "created_via_mcp": _load_created()[-20:]}


@mcp.tool()
async def list_scheduled_workouts() -> dict:
    """Allenamenti in calendario (attributo 'upcoming' dell'integrazione), con i relativi schedule_id."""
    states = await garmin_states()
    hit = next(((e, s["attributes"]["upcoming"]) for e, s in states.items()
                if "upcoming" in s.get("attributes", {})), None)
    return {"entity": hit[0] if hit else None, "upcoming": hit[1] if hit else None}


@mcp.tool()
async def create_workout(workout: dict[str, Any] | str, date: str | None = None,
                         dry_run: bool = False, allow_duplicate: bool = False) -> dict:
    """Salva un allenamento strutturato su Garmin Connect e, se 'date' (AAAA-MM-GG, oggi o futuro) è
    indicata, lo mette in calendario: arriva sull'orologio alla prossima sincronizzazione.

    'workout' è il JSON Garmin (vedi workout_format_help). Con dry_run=true valida soltanto e
    restituisce il JSON normalizzato senza salvare: usalo, mostra il riepilogo all'utente e salva dopo
    la sua conferma. Non richiamare due volte lo stesso allenamento: per cambiarlo usa update_workout."""
    wk, errors = validate_workout(workout)
    if date is not None:
        try:
            _check_date(date)
        except ValueError as e:
            errors.append(str(e))
    if errors:
        raise ValueError("Allenamento non valido:\n- " + "\n- ".join(errors))
    if dry_run:
        return {"valid": True, "saved": False, "date": date, "workout": wk}
    _need_write()
    name = wk["workoutName"]
    if not allow_duplicate and any(e.get("name") == name and e.get("date") == date for e in _load_created()):
        raise ValueError(f"Hai già creato '{name}' per {date} con questo server: usa update_workout, "
                         "delete_workout oppure allow_duplicate=true.")
    body = {"workout": wk}
    if date:
        body["date"] = date
    resp = _resp(await ha_request("POST", "/services/garmin_connect/create_workout?return_response", body))
    wid = _find_key(resp, ("workout_id", "workoutId"))
    if wid is None:
        raise RuntimeError(f"Nessun workout_id nella risposta di Garmin: {resp}")
    sid = _find_key(resp, ("schedule_id", "scheduleId"))
    entry = {"workout_id": wid, "schedule_id": sid, "name": name, "date": date,
             "created_at": datetime.now().isoformat(timespec="seconds")}
    _save_created(_load_created() + [entry])
    log.info("Allenamento creato: %s (%s) data=%s", name, wid, date)
    return {"saved": True, **entry}


@mcp.tool()
async def update_workout(workout_id: int, workout: dict[str, Any] | str) -> dict:
    """Sostituisce il contenuto di un allenamento esistente (JSON completo, non parziale).
    Mantiene l'id e le eventuali date in calendario."""
    wk, errors = validate_workout(workout)
    if errors:
        raise ValueError("Allenamento non valido:\n- " + "\n- ".join(errors))
    _need_write()
    await ha_request("POST", "/services/garmin_connect/update_workout",
                     {"workout_id": _id(str(workout_id)), "workout": wk})
    items = _load_created()
    for e in items:
        if str(e.get("workout_id")) == str(workout_id):
            e["name"] = wk["workoutName"]
    _save_created(items)
    return {"updated": True, "workout_id": workout_id, "name": wk["workoutName"]}


@mcp.tool()
async def schedule_workout(workout_id: int, date: str) -> dict:
    """Mette in calendario (AAAA-MM-GG, oggi o futuro) un allenamento già salvato. Restituisce lo schedule_id."""
    _check_date(date)
    _need_write()
    resp = _resp(await ha_request("POST", "/services/garmin_connect/schedule_workout?return_response",
                                  {"workout_id": _id(str(workout_id)), "date": date}))
    sid = _find_key(resp, ("schedule_id", "scheduleId"))
    return {"scheduled": True, "workout_id": workout_id, "date": date, "schedule_id": sid}


@mcp.tool()
async def unschedule_workout(schedule_id: int) -> dict:
    """Toglie un allenamento dal calendario (schedule_id da list_scheduled_workouts); l'allenamento resta salvato."""
    _need_write()
    await ha_request("POST", "/services/garmin_connect/unschedule_workout",
                     {"schedule_id": _id(str(schedule_id))})
    return {"unscheduled": True, "schedule_id": schedule_id}


@mcp.tool()
async def delete_workout(workout_id: int) -> dict:
    """Cancella definitivamente un allenamento da Garmin Connect. Chiedi conferma all'utente prima."""
    _need_write()
    await ha_request("POST", "/services/garmin_connect/delete_workout", {"workout_id": _id(str(workout_id))})
    _forget(workout_id)
    return {"deleted": True, "workout_id": workout_id}


# ---------------------------------------------------------------- direct Garmin access
async def _direct(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except DirectError as e:
        raise RuntimeError(str(e)) from None


@mcp.tool()
async def garmin_account_status() -> dict:
    """Stato dell'accesso diretto a Garmin Connect (usato solo per nome/descrizione delle attività e per i percorsi)
    e della configurazione di geocoding/percorsi."""
    st = DIRECT.status()
    zones = await ROUTER.zones()
    st["routing"] = {"ors_api_key": bool(ROUTER.ors_key), "places": len(zones),
                     "home_zone": any(z["id"] == "zone.home" for z in zones),
                     "home_location": bool(ROUTER.home)}
    return st


@mcp.tool()
async def garmin_login_code(code: str) -> dict:
    """Completa l'accesso diretto a Garmin quando chiede il codice di verifica in due passaggi
    (inviato per email o SMS all'utente). Poi ripeti l'operazione che lo ha richiesto."""
    if not re.fullmatch(r"\s*\d{4,8}\s*", code or ""):
        raise ValueError("Il codice è di 4-8 cifre.")
    return await _direct(DIRECT.submit_mfa_code, code)


async def _activity_start_utc(activity_id):
    """Start of a Garmin activity as epoch seconds (UTC), from the history or the integration."""
    q = "SELECT start_utc FROM activities WHERE id = ?"
    rows = await asyncio.to_thread(HISTORY.query, q, (int(activity_id),))
    if not rows or not rows[0]["start_utc"]:
        await all_activities()  # adds the integration's recent activities to the history
        rows = await asyncio.to_thread(HISTORY.query, q, (int(activity_id),))
    return rows[0]["start_utc"] if rows and rows[0]["start_utc"] else None


@mcp.tool()
async def rename_activity(activity_id: int, name: str | None = None, description: str | None = None,
                          strava: bool = True) -> dict:
    """Cambia nome e/o descrizione di un'attività già svolta su Garmin Connect (activity_id da
    list_activities o search_activities). Nome: quello che è stato fatto davvero (es. "S2 · Facile 6,5 km").
    Descrizione: solo fatti concreti, per esempio il confronto con il programma ("Programma: facile 10 km
    (6,5 + 3,5). Fatti 6,5 km, poi rientro."). La descrizione ha la stessa visibilità dell'attività;
    description="" la svuota.
    strava=true (default): se Strava è autorizzato, applica gli stessi nome e descrizione all'attività
    Strava con lo stesso orario di partenza. Se non è ancora arrivata su Strava, richiamalo più tardi."""
    _need_write()
    if name is not None:
        name = name.strip()
        if not name or len(name) > 120:
            raise ValueError("name: da 1 a 120 caratteri")
    if description is not None:
        description = description.strip()
        if len(description) > 2000:
            raise ValueError("description: al massimo 2000 caratteri")
    if name is None and description is None:
        raise ValueError("Indica name, description o entrambi.")
    res = await _direct(DIRECT.update_activity, activity_id, name, description)
    if strava and STRAVA.authorized:
        try:
            start = await _activity_start_utc(activity_id)
            if not start:
                res["strava"] = {"updated": False, "reason": "Orario di partenza dell'attività non trovato."}
            else:
                res["strava"] = await asyncio.to_thread(STRAVA.update, start, name, description)
        except (StravaError, httpx.HTTPError) as e:
            res["strava"] = {"updated": False, "reason": str(e)}
    elif strava and STRAVA.configured:
        res["strava"] = {"updated": False, "reason": "Strava non ancora autorizzato: vedi strava_status."}
    return res


def _strava_redirect():
    base = _public_base()
    # no access token in this URL: Strava gets to see it. The one-time state parameter protects it.
    return f"{base}/strava/callback" if base else None


@mcp.tool()
async def strava_status() -> dict:
    """Stato del collegamento a Strava (usato da rename_activity per aggiornare anche Strava). Se non è
    ancora autorizzato restituisce authorize_url: l'utente lo apre, accetta, e il collegamento è fatto.
    Il link contiene l'indirizzo privato dell'add-on: mostralo solo all'utente."""
    redirect = _strava_redirect()
    st = STRAVA.status(redirect)
    if STRAVA.configured and not st["authorized"]:
        if not redirect:
            st["note"] = "Serve Tailscale Funnel attivo per completare l'autorizzazione."
        else:
            st["callback_domain"] = redirect.split("/")[2]
            st["note"] = ("Nelle impostazioni dell'app Strava (strava.com/settings/api) il campo "
                          "'Authorization Callback Domain' deve essere callback_domain.")
    return st


@mcp.custom_route("/strava/callback", methods=["GET"])
async def strava_callback(request):
    from html import escape
    from starlette.responses import HTMLResponse
    q = request.query_params

    def page(title, text):
        text = escape(text)
        return HTMLResponse(f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                            f"<body style='font-family:system-ui;max-width:32rem;margin:3rem auto;padding:0 1rem'>"
                            f"<h2>{title}</h2><p>{text}</p></body>")
    if not STRAVA.configured:
        return page("Non disponibile", "Strava non è configurato in Garmin MCP.")
    if q.get("error"):
        return page("Autorizzazione annullata", "Strava non è stato collegato. Puoi chiudere questa pagina.")
    try:
        athlete = await asyncio.to_thread(STRAVA.exchange, q.get("code", ""), q.get("state", ""),
                                          q.get("scope", ""))
    except (StravaError, httpx.HTTPError) as e:
        return page("Collegamento non riuscito", str(e))
    who = athlete.get("firstname") or ""
    return page("Strava collegato", f"Ciao {who}! Garmin MCP ora può aggiornare le tue attività su Strava. "
                                    "Puoi chiudere questa pagina.")


def _public_base():
    try:
        with open("/tmp/public_base_url") as f:
            return f.read().strip()
    except OSError:
        return None


def _route_links(rid):
    base = _public_base()
    path = f"/{ACCESS_TOKEN}/files/{rid}"
    if not base:
        return {"gpx_path": f"{path}.gpx", "map_path": f"{path}.html",
                "note": "Tailscale non attivo: i link funzionano solo in rete locale su http://<ip-ha>:8099"}
    return {"gpx_url": f"{base}{path}.gpx", "map_url": f"{base}{path}.html"}


@mcp.custom_route(f"/{ACCESS_TOKEN}/files/{{filename}}", methods=["GET"])
async def serve_route_file(request):
    from starlette.responses import FileResponse, PlainTextResponse
    fn = request.path_params.get("filename", "")
    p = ROUTER.file_path(fn)
    if not p:
        return PlainTextResponse("Not found", status_code=404)
    if fn.endswith(".gpx"):
        try:
            nice = re.sub(r"[^A-Za-z0-9 _.-]+", "", ROUTER.get(fn[:-4])["name"]).strip() or fn[:-4]
        except RoutingError:
            nice = fn[:-4]
        return FileResponse(p, media_type="application/gpx+xml", filename=f"{nice}.gpx")
    return FileResponse(p, media_type="text/html; charset=utf-8")


@mcp.tool()
async def list_places() -> dict:
    """Luoghi salvati come zone in Home Assistant (Home, lavoro, piscina, case di parenti...), con
    coordinate. Si possono usare per nome come punti in plan_route ("Home"/"casa" = zona Home).
    Quando l'utente non dice da dove partire, mostragli questi nomi e chiedi."""
    zones = await ROUTER.zones()
    return {"places": [{"name": z["name"], "zone": z["id"], "lat": z["lat"], "lon": z["lon"]} for z in zones],
            "note": "In plan_route usa il nome della zona; 'casa' corrisponde alla zona Home."}


@mcp.tool()
async def geocode(query: str, limit: int = 5) -> dict:
    """Cerca un luogo (indirizzo, piazza, località, punto d'interesse) e ne restituisce le coordinate,
    con OpenStreetMap. Usalo per verificare i punti prima di plan_route quando il nome è ambiguo."""
    try:
        return {"results": await ROUTER.geocode(query, limit)}
    except RoutingError as e:
        raise RuntimeError(str(e)) from None


@mcp.tool()
async def plan_route(points: list[Any] | None = None, profile: str = "running",
                     round_trip_km: float | None = None, name: str | None = None,
                     variant: int | None = None) -> dict:
    """Crea un percorso che segue strade e sentieri reali (OpenRouteService) e lo salva come GPX.

    points: punti in ordine, ognuno come nome di una zona di Home Assistant (vedi list_places, es. "Work"),
    "casa" (zona Home), indirizzo ("Piazza Galimberti, Cuneo"), "lat,lon" o [lat, lon].
    Da A a B servono almeno 2 punti.
    round_trip_km: per un giro ad anello di circa questa lunghezza; indica al massimo un punto di partenza
    (se manca parte da casa; se l'utente non ha detto da dove, chiediglielo mostrando list_places). variant: numero intero per avere un anello diverso con gli stessi parametri.
    profile: running, walking, hiking, trail_running, cycling, road_biking, mountain_biking, gravel_cycling.

    Restituisce distanza, dislivello, link al GPX (si apre con l'app Garmin Connect per importarlo come
    percorso) e alla mappa di anteprima, e il route_id da usare con upload_course."""
    try:
        r = await ROUTER.plan(points, profile, round_trip_km, name, variant)
    except RoutingError as e:
        raise RuntimeError(str(e)) from None
    except httpx.HTTPError as e:
        raise RuntimeError(f"Servizio di routing non raggiungibile: {e}") from None
    return {**r, **_route_links(r["id"])}


@mcp.tool()
async def save_gpx(gpx: str, name: str | None = None) -> dict:
    """Salva una traccia GPX data come testo (per esempio un file che l'utente ha condiviso in chat),
    così si può vedere in mappa e caricare su Garmin con upload_course."""
    try:
        r = await asyncio.to_thread(ROUTER.save_gpx, gpx, name)
    except RoutingError as e:
        raise RuntimeError(str(e)) from None
    return {**r, **_route_links(r["id"])}


@mcp.tool()
async def list_routes(limit: int = 20) -> dict:
    """Percorsi GPX salvati nell'add-on (creati con plan_route o save_gpx), dal più recente."""
    routes = ROUTER.list(max(1, min(limit, 200)))
    return {"routes": [{**r, **_route_links(r["id"])} for r in routes]}


@mcp.tool()
async def delete_route(route_id: str) -> dict:
    """Cancella un percorso salvato nell'add-on (non tocca i percorsi già caricati su Garmin)."""
    try:
        return ROUTER.delete(route_id)
    except RoutingError as e:
        raise RuntimeError(str(e)) from None


@mcp.tool()
async def upload_course(route_id: str, name: str | None = None, activity_type: str | None = None,
                        send_to_watch: bool = True, description: str | None = None) -> dict:
    """Carica un percorso salvato (route_id da plan_route, save_gpx o list_routes) tra i Percorsi di
    Garmin Connect e, con send_to_watch, lo invia all'ultimo orologio usato: arriva alla prossima
    sincronizzazione. activity_type: running, walking, hiking, trail_running, cycling, road_biking,
    mountain_biking, gravel_cycling (di default quello del percorso, altrimenti running)."""
    _need_write()
    try:
        route = ROUTER.get(route_id)
        gpx = ROUTER.gpx_path(route_id)
    except RoutingError as e:
        raise RuntimeError(str(e)) from None
    atype = activity_type or (route.get("profile") if route.get("profile") in COURSE_TYPES else "running")
    if atype not in COURSE_TYPES:
        raise ValueError(f"activity_type non valido: usa uno tra {', '.join(COURSE_TYPES)}")
    res = await _direct(DIRECT.upload_course, gpx, (name or route["name"]).strip()[:80], atype, description)
    if send_to_watch and res.get("course_id"):
        try:
            res["watch"] = await _direct(DIRECT.send_course_to_watch, res["course_id"])
        except Exception as e:  # noqa: BLE001
            res["watch"] = {"sent": False, "error": str(e),
                            "hint": "Invialo dall'app Garmin Connect: Percorsi → il percorso → Invia al dispositivo."}
    return res


@mcp.tool()
async def list_courses() -> dict:
    """Percorsi (courses) salvati su Garmin Connect."""
    return {"courses": await _direct(DIRECT.list_courses)}


@mcp.tool()
async def delete_course(course_id: int) -> dict:
    """Cancella un percorso da Garmin Connect. Chiedi conferma all'utente prima."""
    _need_write()
    return await _direct(DIRECT.delete_course, course_id)


def _history_worker():
    """Imports new export zips (checked every 10 minutes) and adds the integration's recent
    activities to the history every 30 minutes."""
    last_ha = 0.0
    while True:
        try:
            HISTORY.import_all()
        except Exception:  # noqa: BLE001
            log.exception("Storico: importazione non riuscita")
        if time.time() - last_ha > 1800:
            try:
                asyncio.run(all_activities())
            except Exception as e:  # noqa: BLE001
                log.debug("Storico: lettura attività recenti non riuscita: %s", e)
            last_ha = time.time()
        time.sleep(600)


if __name__ == "__main__":
    log.info("Garmin MCP in ascolto sulla porta 8099 (scrittura allenamenti: %s)",
             "attiva" if ALLOW_WRITE else "disattivata")
    info = HISTORY.info()
    log.info("Storico: %s attività (%s → %s). Per importare un export Garmin copia lo zip in %s",
             info["activities"]["n"], info["activities"]["first"], info["activities"]["last"],
             "/addon_configs/<codice>_garmin_mcp/garmin_export/")
    threading.Thread(target=_history_worker, name="history", daemon=True).start()
    ds = DIRECT.status()
    if not ds["available"]:
        log.info("Accesso diretto a Garmin: non disponibile su questa architettura")
    elif ds["configured"]:
        log.info("Accesso diretto a Garmin: configurato (%s)",
                 "sessione salvata" if ds["saved_session"] else "primo accesso alla prima richiesta")
    else:
        log.info("Accesso diretto a Garmin: non configurato (rinomina attività e percorsi disattivati)")
    log.info("Strava: %s", "autorizzato" if STRAVA.authorized else
             ("da autorizzare (strava_status)" if STRAVA.configured else "non configurato"))
    log.info("Percorsi: chiave OpenRouteService %s; casa = zona Home di Home Assistant%s",
             "presente" if ROUTER.ors_key else "assente",
             " (home_location come riserva)" if ROUTER.home else "")
    log.info("Token Supervisor %s", "presente" if HA_TOKEN else "ASSENTE: le chiamate a Home Assistant falliranno")
    mcp.run(transport="streamable-http")
