"""Direct access to Garmin Connect, only for what the Home Assistant integration cannot do.

Uses the python-garminconnect library with its own session. Everything else (activities,
health, workouts) keeps going through the integration, so calls made here stay few.
Tokens are saved in /data (not visible from Samba or Studio Code Server): after the first
login the password is no longer used, unless Garmin invalidates the tokens.
"""
import logging
import math
import os
import threading
import time

log = logging.getLogger("garmin_mcp.direct")

try:  # not installed on armv7 (no musl wheel for curl_cffi)
    from garminconnect import Garmin
    from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
    AVAILABLE = True
except Exception:  # noqa: BLE001
    Garmin = None
    GarminConnectAuthenticationError = GarminConnectTooManyRequestsError = Exception
    AVAILABLE = False

# Garmin activity type ids accepted for courses
COURSE_TYPES = {
    "running": 1, "cycling": 2, "hiking": 3, "mountain_biking": 5, "trail_running": 6,
    "walking": 9, "road_biking": 10, "gravel_cycling": 143,
}


class DirectError(RuntimeError):
    pass


def _dist(a, b):
    r = 6371000.0
    la1, la2 = math.radians(a["latitude"]), math.radians(b["latitude"])
    dla = la2 - la1
    dlo = math.radians(b["longitude"] - a["longitude"])
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _bearing(a, b):
    la1, la2 = math.radians(a["latitude"]), math.radians(b["latitude"])
    dlo = math.radians(b["longitude"] - a["longitude"])
    x = math.sin(dlo) * math.cos(la2)
    y = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


class GarminDirect:
    def __init__(self, email, password, token_dir):
        self.email = (email or "").strip()
        self.password = password or ""
        self.token_dir = token_dir
        self._pending = None  # (api, client_state) while Garmin waits for the MFA code
        self._api = None
        self._lock = threading.Lock()
        self._last_error = None
        self._blocked_until = 0.0

    # ------------------------------------------------------------ login
    @property
    def configured(self):
        return AVAILABLE and (bool(self.email and self.password) or self._has_tokens())

    def _has_tokens(self):
        return os.path.isfile(os.path.join(self.token_dir, "garmin_tokens.json"))

    def _clear_tokens(self):
        for e in os.scandir(self.token_dir):
            if e.is_file(follow_symlinks=False):
                os.remove(e.path)

    def status(self):
        if not AVAILABLE:
            return {"available": False,
                    "message": "Accesso diretto a Garmin non disponibile su questa architettura (armv7)."}
        return {"available": True,
                "configured": self.configured,
                "logged_in": self._api is not None,
                "saved_session": self._has_tokens(),
                "waiting_mfa_code": self._pending is not None,
                "last_error": self._last_error}

    def _login(self):
        if not AVAILABLE:
            raise DirectError("Accesso diretto a Garmin non disponibile su questa architettura (armv7).")
        if time.time() < self._blocked_until:
            raise DirectError("Garmin ha limitato gli accessi: riprova tra qualche minuto.")
        os.makedirs(self.token_dir, mode=0o700, exist_ok=True)
        api = Garmin(self.email or None, self.password or None, return_on_mfa=True)
        try:
            try:
                status, state = api.login(self.token_dir)
            except GarminConnectAuthenticationError:
                # saved session rejected by Garmin: forget it and log in again with the credentials
                if not (self._has_tokens() and self.email and self.password):
                    raise
                log.warning("Sessione Garmin salvata non più valida: nuovo accesso con le credenziali")
                self._clear_tokens()
                api = Garmin(self.email, self.password, return_on_mfa=True)
                status, state = api.login(self.token_dir)
            if status == "needs_mfa":
                self._pending = (api, state)
                raise DirectError(
                    "Garmin ha inviato un codice di verifica (email o SMS): chiedilo all'utente e "
                    "passalo a garmin_login_code, poi ripeti l'operazione.")
            api.client.dump(self.token_dir)
        except GarminConnectTooManyRequestsError as e:
            self._blocked_until = time.time() + 900
            self._last_error = "troppi tentativi di accesso"
            raise DirectError("Garmin ha bloccato temporaneamente gli accessi (troppi tentativi). "
                              "Riprova tra 15 minuti.") from e
        except GarminConnectAuthenticationError as e:
            self._last_error = "credenziali rifiutate"
            raise DirectError("Garmin ha rifiutato l'accesso: controlla garmin_email e garmin_password "
                              "nella configurazione dell'add-on.") from e
        except DirectError as e:
            self._last_error = str(e)
            raise
        except Exception as e:  # noqa: BLE001
            self._last_error = type(e).__name__
            raise DirectError(f"Accesso a Garmin non riuscito: {e}") from e
        self._last_error = None
        log.info("Accesso diretto a Garmin Connect riuscito (sessione salvata)")
        return api

    def submit_mfa_code(self, code):
        with self._lock:
            if self._pending is None:
                raise DirectError("Nessun accesso in attesa di codice: ripeti prima l'operazione.")
            api, state = self._pending
            try:
                api.resume_login(state, code.strip())
                api.client.dump(self.token_dir)
            except Exception as e:  # noqa: BLE001
                self._last_error = "codice di verifica rifiutato"
                raise DirectError(f"Codice non accettato da Garmin ({type(e).__name__}): ripeti "
                                  "l'operazione per riceverne uno nuovo.") from e
            finally:
                self._pending = None
            self._api = api
            self._last_error = None
            log.info("Accesso diretto a Garmin Connect riuscito con codice di verifica (sessione salvata)")
            return {"logged_in": True}

    def api(self):
        with self._lock:
            if self._api is None:
                if not self.configured:
                    raise DirectError("Accesso diretto a Garmin non configurato: imposta garmin_email e "
                                      "garmin_password nella configurazione dell'add-on.")
                self._api = self._login()
            return self._api

    def call(self, fn):
        """Runs fn(api); on an authentication error logs in again once."""
        api = self.api()
        try:
            return fn(api)
        except GarminConnectAuthenticationError:
            with self._lock:
                self._api = None
            return fn(self.api())

    # ------------------------------------------------------------ actions
    def update_activity(self, activity_id, name=None, description=None):
        fields = {}
        if name is not None:
            fields["activityName"] = name
        if description is not None:
            fields["description"] = description
        if not fields:
            raise DirectError("Indica un nome o una descrizione.")
        self.call(lambda a: a.update_activity(str(activity_id), fields))
        out = {"updated": True, "activity_id": activity_id}
        if name is not None:
            out["name"] = name
        if description is not None:
            out["description"] = description
        return out

    def list_courses(self):
        courses = self.call(lambda a: a.get_courses()) or []
        out = []
        for c in courses:
            out.append({k: c.get(k) for k in ("courseId", "courseName", "distanceMeter", "elevationGainMeter",
                                              "activityTypePk", "createdDate", "updatedDate") if k in c})
        return out

    def delete_course(self, course_id):
        self.call(lambda a: a.delete_course(course_id))
        return {"deleted": True, "course_id": course_id}

    def upload_course(self, gpx_path, name, activity_type="running", description=None):
        type_id = COURSE_TYPES.get(activity_type)
        if type_id is None:
            raise DirectError(f"activity_type non valido: usa uno tra {', '.join(COURSE_TYPES)}")

        def go(a):
            parsed = a.import_course(gpx_path)  # Garmin parses the GPX, nothing is saved yet
            if hasattr(parsed, "json"):
                parsed = parsed.json()
            return a.create_course(self._course_payload(parsed, name, type_id, description))

        saved = self.call(go)
        if hasattr(saved, "json"):
            saved = saved.json()
        cid = (saved or {}).get("courseId")
        return {"course_id": cid, "name": (saved or {}).get("courseName", name),
                "distance_km": round(((saved or {}).get("distanceMeter") or 0) / 1000, 2),
                "url": f"https://connect.garmin.com/modern/course/{cid}" if cid else None}

    @staticmethod
    def _course_payload(parsed, name, type_id, description):
        pts = [p for p in (parsed or {}).get("geoPoints") or []
               if p.get("latitude") is not None and p.get("longitude") is not None]
        if len(pts) < 2:
            raise DirectError("Garmin non ha trovato punti nel GPX (servono almeno 2 punti).")
        total, gain, loss = 0.0, 0.0, 0.0
        pts[0]["distance"] = 0.0
        for i in range(1, len(pts)):
            total += _dist(pts[i - 1], pts[i])
            pts[i]["distance"] = total
            e0, e1 = pts[i - 1].get("elevation"), pts[i].get("elevation")
            if e0 is not None and e1 is not None:
                d = e1 - e0
                gain += max(d, 0)
                loss += max(-d, 0)
        for p in pts:
            if p.get("elevation") is None:
                p["elevation"] = 0.0
        lats = [p["latitude"] for p in pts]
        lons = [p["longitude"] for p in pts]
        course = dict(parsed)
        course.update({
            "courseName": name,
            "description": description,
            "activityTypePk": type_id,
            "rulePK": 2,          # private
            "sourceTypeId": 3,    # GPX
            "distanceMeter": total,
            "elevationGainMeter": parsed.get("elevationGainMeter") or gain,
            "elevationLossMeter": parsed.get("elevationLossMeter") or loss,
            "geoPoints": pts,
            "startPoint": {"latitude": pts[0]["latitude"], "longitude": pts[0]["longitude"],
                           "elevation": pts[0]["elevation"], "distance": None, "timestamp": None},
            "startBearing": _bearing(pts[0], pts[min(len(pts) - 1, 5)]),
            "coordinateSystem": "WGS84",
            "targetCoordinateSystem": "WGS84",
            "originalCoordinateSystem": "WGS84",
            "boundingBox": {
                "center": {"latitude": (min(lats) + max(lats)) / 2, "longitude": (min(lons) + max(lons)) / 2},
                "lowerLeft": {"latitude": min(lats), "longitude": min(lons)},
                "upperRight": {"latitude": max(lats), "longitude": max(lons)},
                "lowerLeftLatIsSet": True, "lowerLeftLongIsSet": True,
                "upperRightLatIsSet": True, "upperRightLongIsSet": True,
            },
        })
        course.setdefault("coursePoints", [])
        for line in course.get("courseLines") or []:
            line["distanceInMeters"] = total
        return course

    def send_course_to_watch(self, course_id):
        """Queues the course for the last used watch: it arrives at the next sync."""
        def go(a):
            dev = a.get_device_last_used() or {}
            device_id = dev.get("userDeviceId")
            if not device_id:
                raise DirectError("Non trovo l'ultimo orologio usato su Garmin Connect.")
            course = a.get_course(course_id)
            payload = [{
                "deviceId": device_id,
                "messageUrl": f"course-service/course/fit/{course_id}/{course.get('userProfilePk')}"
                              "?elevation=true",
                "messageType": "courses",
                "messageName": course.get("courseName"),
                "groupName": None,
                "priority": 1,
                "fileType": "FIT",
                "metaDataId": course_id,
            }]
            a.client.post("connectapi", a.garmin_connect_devicemessage_url, json=payload, api=True)
            return dev.get("lastUsedDeviceName") or dev.get("productDisplayName") or str(device_id)

        name = self.call(go)
        return {"sent": True, "course_id": course_id, "device": name}
