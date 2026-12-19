"""Strava (official API): mirror name and description of an activity renamed on Garmin.

One-time OAuth authorization through the add-on's public address
(https://<host>/<token>/strava/callback); tokens are kept in /data and refreshed automatically.
"""
import json
import logging
import os
import secrets
import threading
import time
from urllib.parse import urlencode

import httpx

log = logging.getLogger("garmin_mcp.strava")

AUTH_URL = "https://www.strava.com/oauth/authorize"
TOKEN_URL = "https://www.strava.com/oauth/token"
API = "https://www.strava.com/api/v3"
SCOPE = "activity:read_all,activity:write"


class StravaError(RuntimeError):
    pass


class Strava:
    def __init__(self, client_id, client_secret, token_path):
        self.client_id = str(client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.token_path = token_path
        self._state = None
        self._lock = threading.Lock()

    @property
    def configured(self):
        return bool(self.client_id and self.client_secret)

    # ------------------------------------------------------------ tokens
    def _load(self):
        try:
            with open(self.token_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _save(self, tok):
        os.makedirs(os.path.dirname(self.token_path), mode=0o700, exist_ok=True)
        tmp = self.token_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({k: tok.get(k) for k in ("access_token", "refresh_token", "expires_at", "athlete")}, f)
        os.replace(tmp, self.token_path)

    @property
    def authorized(self):
        return self.configured and bool((self._load() or {}).get("refresh_token"))

    def status(self, redirect_uri=None):
        st = {"configured": self.configured, "authorized": self.authorized}
        tok = self._load() or {}
        if tok.get("athlete"):
            a = tok["athlete"]
            st["athlete"] = " ".join(x for x in (a.get("firstname"), a.get("lastname")) if x)
        if self.configured and not st["authorized"] and redirect_uri:
            st["authorize_url"] = self.authorize_url(redirect_uri)
        return st

    def authorize_url(self, redirect_uri):
        self._state = secrets.token_urlsafe(16)
        return AUTH_URL + "?" + urlencode({
            "client_id": self.client_id, "response_type": "code", "redirect_uri": redirect_uri,
            "approval_prompt": "auto", "scope": SCOPE, "state": self._state})

    def exchange(self, code, state, scope):
        if not self._state or not secrets.compare_digest(state or "", self._state):
            raise StravaError("Link di autorizzazione scaduto: chiedine uno nuovo.")
        if "activity:write" not in (scope or ""):
            raise StravaError("Serve il permesso di modificare le attività: riprova lasciando spuntate "
                              "tutte le autorizzazioni.")
        r = httpx.post(TOKEN_URL, data={"client_id": self.client_id, "client_secret": self.client_secret,
                                        "code": code, "grant_type": "authorization_code"}, timeout=20)
        if r.status_code >= 400:
            raise StravaError(f"Strava ha rifiutato l'autorizzazione ({r.status_code}).")
        tok = r.json()
        self._save(tok)
        self._state = None
        log.info("Strava autorizzato")
        return tok.get("athlete") or {}

    def _access_token(self):
        with self._lock:
            tok = self._load()
            if not tok or not tok.get("refresh_token"):
                raise StravaError("Strava non autorizzato: usa strava_status per avere il link.")
            if (tok.get("expires_at") or 0) - 120 > time.time():
                return tok["access_token"]
            r = httpx.post(TOKEN_URL, data={"client_id": self.client_id, "client_secret": self.client_secret,
                                            "grant_type": "refresh_token",
                                            "refresh_token": tok["refresh_token"]}, timeout=20)
            if r.status_code >= 400:
                raise StravaError(f"Rinnovo dell'accesso a Strava non riuscito ({r.status_code}): "
                                  "autorizza di nuovo con strava_status.")
            new = r.json()
            new["athlete"] = tok.get("athlete")
            self._save(new)
            return new["access_token"]

    def _api(self, method, path, **kw):
        r = httpx.request(method, API + path, headers={"Authorization": f"Bearer {self._access_token()}"},
                          timeout=20, **kw)
        if r.status_code == 429:
            raise StravaError("Limite di richieste Strava raggiunto: riprova tra 15 minuti.")
        if r.status_code >= 400:
            raise StravaError(f"Strava {r.status_code}: {r.text[:200]}")
        return r.json()

    # ------------------------------------------------------------ activities
    def find_by_start(self, start_utc, tolerance_s=180):
        acts = self._api("GET", "/athlete/activities",
                         params={"after": int(start_utc) - 3600, "before": int(start_utc) + 3600, "per_page": 30})
        best, best_d = None, None
        for a in acts:
            try:
                from datetime import datetime
                t = datetime.fromisoformat(a["start_date"].replace("Z", "+00:00")).timestamp()
            except (KeyError, ValueError):
                continue
            d = abs(t - start_utc)
            if d <= tolerance_s and (best_d is None or d < best_d):
                best, best_d = a, d
        return best

    def update(self, start_utc, name=None, description=None):
        act = self.find_by_start(start_utc)
        if not act:
            return {"updated": False,
                    "reason": "Attività non ancora arrivata su Strava (o non sincronizzata): riprova più tardi."}
        body = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        self._api("PUT", f"/activities/{act['id']}", json=body)
        return {"updated": True, "strava_activity_id": act["id"],
                "url": f"https://www.strava.com/activities/{act['id']}"}
