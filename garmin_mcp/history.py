"""Activity history for Garmin MCP.

Imports a Garmin Connect data export (the zip from "Export your data") into a local
SQLite database, indexes the original FIT files it contains and matches them to the
activities by start time. New activities seen by the Home Assistant integration are
added to the same database, so the history stays complete without new exports.
Only activity data is read from the export: sleep, health and profile files are ignored.
"""
import io
import json
import logging
import os
import re
import sqlite3
import struct
import threading
import time
import zipfile
from datetime import datetime, timezone

log = logging.getLogger("garmin_mcp")

FIT_EPOCH = 631065600  # 1989-12-31T00:00:00Z
FIT_FILE_TYPE_ACTIVITY = 4
MATCH_TOLERANCE_S = 180

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
  id INTEGER PRIMARY KEY,
  start_local TEXT,          -- 'YYYY-MM-DD HH:MM:SS', local wall time
  start_utc INTEGER,         -- epoch seconds
  type TEXT, name TEXT, location TEXT,
  distance_m REAL, duration_s REAL, moving_s REAL, elapsed_s REAL,
  avg_hr REAL, max_hr REAL, avg_speed REAL, elev_gain_m REAL, elev_loss_m REAL,
  avg_cadence REAL, avg_power REAL, calories REAL, aerobic_te REAL, vo2max REAL,
  event_type INTEGER, parent INTEGER, source TEXT,
  fit_zip TEXT, fit_member TEXT
);
CREATE INDEX IF NOT EXISTS act_start ON activities(start_utc);
CREATE TABLE IF NOT EXISTS fit_index (
  zip TEXT, member TEXT, time_created INTEGER, PRIMARY KEY (zip, member)
);
CREATE INDEX IF NOT EXISTS fit_time ON fit_index(time_created);
CREATE TABLE IF NOT EXISTS imports (
  signature TEXT PRIMARY KEY, file TEXT, imported_at TEXT, activities INTEGER, fit_files INTEGER
);
"""

COLUMNS = ("id", "start_local", "start_utc", "type", "name", "location", "distance_m", "duration_s",
           "moving_s", "elapsed_s", "avg_hr", "max_hr", "avg_speed", "elev_gain_m", "elev_loss_m",
           "avg_cadence", "avg_power", "calories", "aerobic_te", "vo2max", "event_type", "parent", "source")


# ---------------------------------------------------------------- FIT header (file_id only)
def fit_file_id(data):
    """Return (file_type, time_created_epoch) from the first file_id message, or None.
    Minimal parser: reads only the first definition/data messages, so 15k files take seconds."""
    if len(data) < 14 or data[8:12] != b".FIT":
        return None
    pos = data[0]
    defs = {}
    end = min(len(data), pos + 4096)
    while pos < end:
        h = data[pos]; pos += 1
        if h & 0x80:  # compressed timestamp header: data message, local type in bits 5-6
            local, is_def, has_dev = (h >> 5) & 0x3, False, False
        else:
            local, is_def, has_dev = h & 0x0F, bool(h & 0x40), bool(h & 0x20)
        if is_def:
            if pos + 5 > len(data):
                return None
            arch = data[pos + 1]
            endian = "<" if arch == 0 else ">"
            gnum = struct.unpack(endian + "H", data[pos + 2:pos + 4])[0]
            nf = data[pos + 4]; pos += 5
            fields = []
            for _ in range(nf):
                fields.append((data[pos], data[pos + 1], data[pos + 2])); pos += 3
            if has_dev:
                nd = data[pos]; pos += 1
                dev_size = sum(data[pos + 3 * i + 1] for i in range(nd)); pos += 3 * nd
            else:
                dev_size = 0
            defs[local] = (gnum, endian, fields, dev_size)
        else:
            if local not in defs:
                return None
            gnum, endian, fields, dev_size = defs[local]
            values, p = {}, pos
            for num, size, _base in fields:
                raw = data[p:p + size]; p += size
                if num == 0 and size == 1:
                    values["type"] = raw[0]
                elif num == 4 and size == 4:
                    values["time_created"] = struct.unpack(endian + "I", raw)[0]
            pos = p + dev_size
            if gnum == 0:  # file_id
                tc = values.get("time_created")
                if tc in (None, 0xFFFFFFFF):
                    return values.get("type"), None
                return values.get("type"), tc + FIT_EPOCH
    return None


# ---------------------------------------------------------------- database
class History:
    def __init__(self, base_dir):
        self.base = base_dir
        self.import_dir = os.path.join(base_dir, "garmin_export")
        self.data_dir = os.path.join(base_dir, "history")
        self.zip_dir = os.path.join(self.data_dir, "fit_zips")
        self.cache_dir = os.path.join(self.data_dir, "fit_cache")
        self.db_path = os.path.join(self.data_dir, "history.db")
        for d in (self.import_dir, self.data_dir, self.zip_dir, self.cache_dir):
            os.makedirs(d, exist_ok=True)
        self._lock = threading.Lock()
        self.status = {"state": "idle", "message": ""}
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def query(self, sql, args=()):
        with self._conn() as c:
            return [dict(r) for r in c.execute(sql, args)]

    # ---- rows
    @staticmethod
    def _row_from_export(a):
        ms = lambda v: v / 1000 if v is not None else None   # noqa: E731
        cm = lambda v: v / 100 if v is not None else None    # noqa: E731
        loc = a.get("startTimeLocal")
        gmt = a.get("startTimeGmt") or a.get("beginTimestamp")
        speed = a.get("avgSpeed")
        cad = a.get("avgDoubleCadence") or (a["avgRunCadence"] * 2 if a.get("avgRunCadence") else None) \
            or a.get("avgBikeCadence")
        return {
            "id": int(a["activityId"]),
            # startTimeLocal is local wall time encoded as if it were UTC
            "start_local": datetime.fromtimestamp(loc / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if loc else None,
            "start_utc": int(gmt / 1000) if gmt else None,
            "type": str(a.get("activityType") or "").lower() or None,
            "name": a.get("name"), "location": a.get("locationName"),
            "distance_m": cm(a.get("distance")), "duration_s": ms(a.get("duration")),
            "moving_s": ms(a.get("movingDuration")), "elapsed_s": ms(a.get("elapsedDuration")),
            "avg_hr": a.get("avgHr"), "max_hr": a.get("maxHr"),
            "avg_speed": speed * 10 if speed is not None else None,   # export unit: 10 m/s
            "elev_gain_m": cm(a.get("elevationGain")), "elev_loss_m": cm(a.get("elevationLoss")),
            "avg_cadence": cad, "avg_power": a.get("avgPower"), "calories": a.get("calories"),
            "aerobic_te": a.get("aerobicTrainingEffect"), "vo2max": a.get("vO2MaxValue"),
            "event_type": a.get("eventTypeId"), "parent": 1 if a.get("parent") else 0, "source": "export",
        }

    @staticmethod
    def _row_from_ha(a, type_key):
        start_utc, start_local = None, None
        for k in ("startTimeGMT", "startTime", "startTimeLocal"):
            v = a.get(k)
            if not v:
                continue
            try:
                dt = datetime.fromisoformat(str(v).replace("Z", "+00:00").replace(" ", "T"))
            except ValueError:
                continue
            if dt.tzinfo is None:
                if k == "startTimeLocal":
                    start_local = dt.strftime("%Y-%m-%d %H:%M:%S")
                    start_utc = start_utc or int(dt.astimezone().timestamp())
                    continue
                dt = dt.replace(tzinfo=timezone.utc)
            start_utc = int(dt.timestamp())
            start_local = start_local or dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            break
        return {
            "id": int(a["activityId"]), "start_local": start_local, "start_utc": start_utc,
            "type": type_key, "name": a.get("activityName"), "location": a.get("locationName"),
            "distance_m": a.get("distance"), "duration_s": a.get("duration"),
            "moving_s": a.get("movingDuration"), "elapsed_s": a.get("elapsedDuration"),
            "avg_hr": a.get("averageHR"), "max_hr": a.get("maxHR"), "avg_speed": a.get("averageSpeed"),
            "elev_gain_m": a.get("elevationGain"), "elev_loss_m": a.get("elevationLoss"),
            "avg_cadence": a.get("averageRunningCadenceInStepsPerMinute"), "avg_power": a.get("avgPower"),
            "calories": a.get("calories"), "aerobic_te": a.get("aerobicTrainingEffect"),
            "vo2max": a.get("vO2MaxValue"), "event_type": None, "parent": 0, "source": "ha",
        }

    def _upsert(self, c, rows, keep_fit=True):
        cols = ",".join(COLUMNS)
        marks = ",".join("?" * len(COLUMNS))
        upd = ",".join(f"{k}=COALESCE(excluded.{k}, {k})" for k in COLUMNS if k != "id")
        c.executemany(f"INSERT INTO activities ({cols}) VALUES ({marks}) "
                      f"ON CONFLICT(id) DO UPDATE SET {upd}",
                      [tuple(r.get(k) for k in COLUMNS) for r in rows])

    def add_from_ha(self, activities, type_of):
        rows = []
        for a in activities:
            try:
                r = self._row_from_ha(a, type_of(a))
            except (KeyError, ValueError, TypeError):
                continue
            if r["start_utc"] and r["start_local"]:
                rows.append(r)
        if not rows:
            return 0
        with self._lock, self._conn() as c:
            known = {r[0] for r in c.execute(
                f"SELECT id FROM activities WHERE id IN ({','.join('?' * len(rows))})", [r['id'] for r in rows])}
            new = [r for r in rows if r["id"] not in known]
            if new:  # never overwrite export data with the coarser integration fields
                self._upsert(c, new)
                self._match_fits(c, ids=[r["id"] for r in new])
        return len(new)

    # ---- export import
    def pending_imports(self):
        out = []
        for name in sorted(os.listdir(self.import_dir)):
            p = os.path.join(self.import_dir, name)
            if os.path.isfile(p) and name.lower().endswith(".zip"):
                st = os.stat(p)
                sig = f"{name}:{st.st_size}:{int(st.st_mtime)}"
                if not self.query("SELECT 1 FROM imports WHERE signature=?", (sig,)):
                    out.append((p, sig))
        return out

    def import_all(self):
        todo = self.pending_imports()
        if not todo:
            return
        with self._lock:
            for path, sig in todo:
                try:
                    self._import_zip(path, sig)
                except (zipfile.BadZipFile, OSError, ValueError, KeyError) as e:
                    self.status = {"state": "error", "message": f"{os.path.basename(path)}: {e}"}
                    log.error("Storico: importazione di %s non riuscita: %s", path, e)
                    return
            self.status = {"state": "idle", "message": "importazione completata"}

    def _import_zip(self, path, sig):
        t0 = time.time()
        name = os.path.basename(path)
        self.status = {"state": "importing", "message": f"lettura attività da {name}"}
        log.info("Storico: importo %s", name)
        z = zipfile.ZipFile(path)
        members = z.namelist()
        acts = []
        for m in members:
            if m.endswith("summarizedActivities.json"):
                for blk in json.load(z.open(m)):
                    acts += blk.get("summarizedActivitiesExport", [])
        rows = [self._row_from_export(a) for a in acts if a.get("activityId")]
        with self._conn() as c:
            self._upsert(c, rows)
        log.info("Storico: %d attività importate", len(rows))

        # original files: nested UploadedFiles_*.zip (or loose .fit files)
        nested = [m for m in members if re.search(r"UploadedFiles.*\.zip$", m)]
        loose = [m for m in members if m.lower().endswith(".fit")]
        fit_count = 0
        with self._conn() as c:
            for m in nested:
                dest = os.path.join(self.zip_dir, os.path.basename(m))
                self.status = {"state": "importing", "message": f"estraggo {os.path.basename(m)}"}
                with z.open(m) as src, open(dest + ".tmp", "wb") as dst:
                    while chunk := src.read(1 << 20):
                        dst.write(chunk)
                os.replace(dest + ".tmp", dest)
                fit_count += self._index_zip(c, dest)
            if loose:
                dest = os.path.join(self.zip_dir, f"loose_{int(time.time())}.zip")
                with zipfile.ZipFile(dest, "w") as out:
                    for m in loose:
                        out.writestr(os.path.basename(m), z.read(m))
                fit_count += self._index_zip(c, dest)
            self.status = {"state": "importing", "message": "abbino i file FIT alle attività"}
            matched = self._match_fits(c)
            c.execute("INSERT OR REPLACE INTO imports VALUES (?,?,?,?,?)",
                      (sig, name, datetime.now().isoformat(timespec="seconds"), len(rows), fit_count))
        log.info("Storico: %d file FIT di attività indicizzati, %d abbinati (%.0f s)",
                 fit_count, matched, time.time() - t0)

    def _index_zip(self, c, zip_path):
        zname = os.path.basename(zip_path)
        n = 0
        with zipfile.ZipFile(zip_path) as zz:
            batch = []
            for info in zz.infolist():
                if not info.filename.lower().endswith(".fit"):
                    continue
                with zz.open(info) as f:
                    head = f.read(4096)
                fid = fit_file_id(head)
                if fid and fid[0] == FIT_FILE_TYPE_ACTIVITY and fid[1]:
                    batch.append((zname, info.filename, fid[1]))
            c.executemany("INSERT OR REPLACE INTO fit_index VALUES (?,?,?)", batch)
            n = len(batch)
        return n

    def _match_fits(self, c, ids=None):
        sql = "SELECT id, start_utc FROM activities WHERE fit_member IS NULL AND start_utc IS NOT NULL"
        args = ()
        if ids:
            sql += f" AND id IN ({','.join('?' * len(ids))})"
            args = tuple(ids)
        matched = 0
        for aid, start in c.execute(sql, args).fetchall():
            r = c.execute("SELECT zip, member, ABS(time_created - ?) AS d FROM fit_index "
                          "WHERE time_created BETWEEN ? AND ? ORDER BY d LIMIT 1",
                          (start, start - MATCH_TOLERANCE_S, start + MATCH_TOLERANCE_S)).fetchone()
            if r:
                c.execute("UPDATE activities SET fit_zip=?, fit_member=? WHERE id=?", (r[0], r[1], aid))
                matched += 1
        return matched

    # ---- FIT access
    def fit_path(self, activity_id):
        rows = self.query("SELECT fit_zip, fit_member FROM activities WHERE id=?", (int(activity_id),))
        if not rows or not rows[0]["fit_member"]:
            return None
        dest = os.path.join(self.cache_dir, f"activity_{int(activity_id)}.fit")
        if not os.path.isfile(dest):
            zp = os.path.join(self.zip_dir, rows[0]["fit_zip"])
            if not os.path.isfile(zp):
                return None
            with zipfile.ZipFile(zp) as zz, open(dest + ".tmp", "wb") as out:
                out.write(zz.read(rows[0]["fit_member"]))
            os.replace(dest + ".tmp", dest)
        return dest

    # ---- summary
    def info(self):
        a = self.query("SELECT COUNT(*) n, MIN(start_local) first, MAX(start_local) last, "
                       "SUM(fit_member IS NOT NULL) with_fit, SUM(source='ha') from_ha FROM activities")[0]
        imports = self.query("SELECT file, imported_at, activities, fit_files FROM imports ORDER BY imported_at")
        return {"status": self.status, "activities": a, "imports": imports,
                "import_folder": self.import_dir,
                "pending_files": [os.path.basename(p) for p, _ in self.pending_imports()]}
