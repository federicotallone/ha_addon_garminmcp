"""Import planned workouts from Drive into Garmin Connect.

Each JSON file in the Drive subfolder `plan/` describes some workouts:

    {
      "title": "Settimana R1",
      "workouts": [
        {"key": "r1-mar", "date": "2026-11-03", "workout": { ...Garmin workout JSON... }}
      ]
    }

When a file is new or changed, the workouts created from its previous version
(still to come) are deleted and the new ones are created and scheduled through
the Garmin Connect integration (garmin_connect.create_workout with a date).
Removing the file removes its future workouts. Workouts dated in the past are
never touched. The outcome of every file is written to plan_status/<file>.
"""
import json
import logging
import os
import re
import urllib.error
from datetime import date, datetime

log = logging.getLogger("garmin_drive_export")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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


def validate(doc):
    """Return (items, errors). Each item: dict with key, date, workout."""
    errors, items = [], []
    if not isinstance(doc, dict) or not isinstance(doc.get("workouts"), list):
        return [], ["il file deve contenere un oggetto con la lista 'workouts'"]
    seen = set()
    for i, w in enumerate(doc["workouts"]):
        where = f"workouts[{i}]"
        if not isinstance(w, dict):
            errors.append(f"{where}: non è un oggetto"); continue
        d, wk = str(w.get("date", "")), w.get("workout")
        key = str(w.get("key") or f"{d}-{i}")
        if not DATE_RE.match(d):
            errors.append(f"{where}: data mancante o non in formato AAAA-MM-GG"); continue
        if not isinstance(wk, dict) or not wk.get("workoutName") or not wk.get("workoutSegments"):
            errors.append(f"{where}: 'workout' deve avere workoutName e workoutSegments"); continue
        if key in seen:
            errors.append(f"{where}: chiave '{key}' ripetuta"); continue
        seen.add(key)
        items.append({"key": key, "date": d, "workout": wk})
    return items, errors


class PlanImporter:
    def __init__(self, ha_request, drive, out_dir, today=None):
        self.ha, self.drive, self.out_dir = ha_request, drive, out_dir
        self.today = today or date.today().isoformat()

    # ----- Garmin via Home Assistant -----
    def _create(self, item):
        resp = self.ha("POST", "/services/garmin_connect/create_workout?return_response",
                       {"workout": item["workout"], "date": item["date"]})
        wid = _find_key(resp.get("service_response", resp) if isinstance(resp, dict) else resp,
                        ("workout_id", "workoutId"))
        if wid is None:
            raise ValueError(f"nessun workout_id nella risposta: {resp}")
        return wid

    def _delete(self, wid):
        self.ha("POST", "/services/garmin_connect/delete_workout", {"workout_id": wid})

    def _remove_future(self, entries, result):
        kept = []
        for e in entries:
            if e["date"] < self.today:
                continue  # past: leave it on the calendar, forget it
            try:
                self._delete(e["workout_id"])
                result["deleted"].append(e)
            except (urllib.error.URLError, OSError, ValueError) as ex:
                result["errors"].append(f"cancellazione {e['key']} ({e['workout_id']}): {ex}")
                kept.append(e)  # retry next time
        return kept

    # ----- one cycle -----
    def run(self, root_id, state):
        plan_state = state.setdefault("plan", {})
        folder = self.drive.ensure_folder(root_id, "plan")
        remote = {f["id"]: f for f in self.drive.list_folder(folder) if f["name"].lower().endswith(".json")}
        changed = 0

        # same name re-uploaded with a new id: carry the old workouts over, so they get replaced
        for fid in [f for f in plan_state if f not in remote]:
            twin = next((r for r, f in remote.items()
                         if f["name"] == plan_state[fid]["name"] and r not in plan_state), None)
            if twin:
                plan_state[twin] = {**plan_state.pop(fid), "md5": None}

        for fid in [f for f in plan_state if f not in remote]:  # file removed from Drive
            st = plan_state[fid]
            result = self._new_result(st["name"], "file rimosso: cancello gli allenamenti futuri")
            st["workouts"] = self._remove_future(st.get("workouts", []), result)
            self._write_status(st["name"], result)
            if not st["workouts"]:
                del plan_state[fid]
            changed += 1

        for fid, f in remote.items():
            st = plan_state.setdefault(fid, {"name": f["name"], "md5": None, "workouts": []})
            sig = f.get("md5Checksum") or f.get("modifiedTime")
            if st.get("md5") == sig:
                continue
            st["name"] = f["name"]
            changed += 1
            result = self._new_result(f["name"], "file nuovo o modificato")
            try:
                doc = json.loads(self.drive.download(fid).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as ex:
                result["errors"].append(f"JSON non valido: {ex}")
                st["md5"] = sig  # wait for a corrected file
                self._write_status(f["name"], result)
                continue
            items, errors = validate(doc)
            result["errors"] += errors
            if errors and not items:
                st["md5"] = sig
                self._write_status(f["name"], result)
                continue
            st["workouts"] = self._remove_future(st.get("workouts", []), result)
            for item in items:
                if item["date"] < self.today:
                    result["skipped"].append({"key": item["key"], "date": item["date"], "reason": "data passata"})
                    continue
                try:
                    wid = self._create(item)
                    entry = {"key": item["key"], "date": item["date"], "workout_id": wid,
                             "name": item["workout"].get("workoutName")}
                    st["workouts"].append(entry)
                    result["created"].append(entry)
                except (urllib.error.URLError, OSError, ValueError) as ex:
                    result["errors"].append(f"creazione {item['key']}: {ex}")
            # retry the whole file next cycle if Garmin calls failed (created ones get replaced)
            garmin_failed = any(e.startswith(("creazione", "cancellazione")) for e in result["errors"])
            st["md5"] = None if garmin_failed else sig
            self._write_status(f["name"], result)
            log.info("Piano %s: %d creati, %d cancellati, %d saltati, %d errori", f["name"],
                     len(result["created"]), len(result["deleted"]), len(result["skipped"]), len(result["errors"]))
        return changed

    def _new_result(self, name, reason):
        return {"file": name, "reason": reason, "processed_at": datetime.now().isoformat(timespec="seconds"),
                "created": [], "deleted": [], "skipped": [], "errors": []}

    def _write_status(self, name, result):
        os.makedirs(os.path.join(self.out_dir, "plan_status"), exist_ok=True)
        with open(os.path.join(self.out_dir, "plan_status", name), "w") as f:
            json.dump(result, f, ensure_ascii=False, indent=1, default=str)
        for e in result["errors"]:
            log.warning("Piano %s: %s", name, e)
