"""Google Drive upload with the user's own OAuth client (Desktop app type).

Authorization is done once: the add-on publishes an auth URL, the user approves
it in any browser, gets redirected to http://localhost/?code=... (the page does
not load, that is expected) and pastes that URL or code into the `auth_code`
option. The refresh token is then stored in the add-on config folder.
Standard library only.
"""
import hashlib
import json
import logging
import mimetypes
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

AUTH_URL = os.environ.get("GOOGLE_AUTH_URL", "https://accounts.google.com/o/oauth2/v2/auth")
TOKEN_URL = os.environ.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
API = os.environ.get("DRIVE_API", "https://www.googleapis.com/drive/v3")
UPLOAD = os.environ.get("DRIVE_UPLOAD", "https://www.googleapis.com/upload/drive/v3")
SCOPE = "https://www.googleapis.com/auth/drive"
REDIRECT = "http://localhost"
FOLDER_MIME = "application/vnd.google-apps.folder"
MIME = {".csv": "text/csv", ".json": "application/json", ".fit": "application/octet-stream",
        ".gpx": "application/gpx+xml", ".tcx": "application/vnd.garmin.tcx+xml", ".zip": "application/zip"}

log = logging.getLogger("garmin_drive_export")


class AuthRequired(Exception):
    """No usable refresh token: the user must (re)authorize."""


class DriveError(Exception):
    pass


def _http(method, url, data=None, headers=None, timeout=120):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"error": body}


def auth_link(client_id):
    q = {"client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code", "scope": SCOPE,
         "access_type": "offline", "prompt": "consent"}
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def parse_code(value):
    """Accept either the bare code or the whole http://localhost/?code=... URL."""
    value = (value or "").strip()
    if "code=" in value:
        qs = urllib.parse.urlparse(value).query or value.split("?", 1)[-1]
        return urllib.parse.parse_qs(qs).get("code", [""])[0]
    return value


class Drive:
    def __init__(self, client_id, client_secret, token_path):
        self.client_id, self.client_secret, self.token_path = client_id, client_secret, token_path
        self._access, self._expires = None, 0

    # ----- tokens -----
    def _load(self):
        try:
            with open(self.token_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def has_token(self):
        return bool(self._load().get("refresh_token"))

    def code_already_used(self, code):
        """Authorization codes are single-use: remember the last one (hashed) next to the token."""
        return self._load().get("code_sha1") == hashlib.sha1(code.encode()).hexdigest()

    def exchange_code(self, raw_code):
        code = parse_code(raw_code)
        if not code:
            raise AuthRequired("codice di autorizzazione vuoto")
        body = urllib.parse.urlencode({"code": code, "client_id": self.client_id, "client_secret": self.client_secret,
                                       "redirect_uri": REDIRECT, "grant_type": "authorization_code"}).encode()
        status, resp = _http("POST", TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"})
        if status != 200 or "refresh_token" not in resp:
            raise AuthRequired(f"scambio del codice non riuscito ({status}): {resp.get('error_description') or resp.get('error')}")
        tmp = self.token_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"refresh_token": resp["refresh_token"], "client_id": self.client_id,
                       "code_sha1": hashlib.sha1(code.encode()).hexdigest(), "created": int(time.time())}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.token_path)
        self._access, self._expires = resp.get("access_token"), time.time() + int(resp.get("expires_in", 0)) - 60

    def _token(self):
        if self._access and time.time() < self._expires:
            return self._access
        saved = self._load()
        if not saved.get("refresh_token") or saved.get("client_id") != self.client_id:
            raise AuthRequired("nessun token valido per questo client")
        body = urllib.parse.urlencode({"refresh_token": saved["refresh_token"], "client_id": self.client_id,
                                       "client_secret": self.client_secret, "grant_type": "refresh_token"}).encode()
        status, resp = _http("POST", TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"})
        if status in (400, 401) and resp.get("error") in ("invalid_grant", "unauthorized_client", "invalid_client"):
            raise AuthRequired(f"token revocato o scaduto ({resp.get('error')})")
        if status != 200:
            raise DriveError(f"rinnovo token non riuscito ({status}): {resp}")
        self._access, self._expires = resp["access_token"], time.time() + int(resp.get("expires_in", 3600)) - 60
        return self._access

    # ----- API -----
    def _api(self, method, url, data=None, ctype=None):
        headers = {"Authorization": f"Bearer {self._token()}"}
        if ctype:
            headers["Content-Type"] = ctype
        status, resp = _http(method, url, data, headers)
        if status == 401:  # access token expired early: retry once
            self._access = None
            headers["Authorization"] = f"Bearer {self._token()}"
            status, resp = _http(method, url, data, headers)
        return status, resp

    def folder_info(self, folder_id):
        status, resp = self._api("GET", f"{API}/files/{folder_id}?fields=id,name,mimeType,trashed&supportsAllDrives=true")
        if status != 200:
            raise DriveError(f"cartella {folder_id} non accessibile ({status}): {resp.get('error', resp)}")
        if resp.get("mimeType") != FOLDER_MIME:
            raise DriveError(f"{folder_id} non è una cartella ({resp.get('mimeType')})")
        return resp

    def find(self, parent, name, folder=False):
        q = f"'{parent}' in parents and name = '{name.replace(chr(39), chr(92) + chr(39))}' and trashed = false"
        if folder:
            q += f" and mimeType = '{FOLDER_MIME}'"
        params = urllib.parse.urlencode({"q": q, "fields": "files(id,name)", "supportsAllDrives": "true",
                                         "includeItemsFromAllDrives": "true", "pageSize": 10})
        status, resp = self._api("GET", f"{API}/files?{params}")
        if status != 200:
            raise DriveError(f"ricerca di {name} non riuscita ({status}): {resp}")
        files = resp.get("files", [])
        return files[0]["id"] if files else None

    def list_folder(self, parent):
        """Files (not folders) directly inside parent, with checksum for change detection."""
        out, token = [], None
        while True:
            params = {"q": f"'{parent}' in parents and trashed = false and mimeType != '{FOLDER_MIME}'",
                      "fields": "nextPageToken,files(id,name,md5Checksum,modifiedTime)", "pageSize": 100,
                      "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
            if token:
                params["pageToken"] = token
            status, resp = self._api("GET", f"{API}/files?{urllib.parse.urlencode(params)}")
            if status != 200:
                raise DriveError(f"elenco della cartella non riuscito ({status}): {resp}")
            out += resp.get("files", [])
            token = resp.get("nextPageToken")
            if not token:
                return out

    def download(self, file_id):
        req = urllib.request.Request(f"{API}/files/{file_id}?alt=media&supportsAllDrives=true",
                                     headers={"Authorization": f"Bearer {self._token()}"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise DriveError(f"download di {file_id} non riuscito ({e.code})") from None

    def ensure_folder(self, parent, name):
        fid = self.find(parent, name, folder=True)
        if fid:
            return fid
        meta = json.dumps({"name": name, "mimeType": FOLDER_MIME, "parents": [parent]}).encode()
        status, resp = self._api("POST", f"{API}/files?supportsAllDrives=true&fields=id", meta, "application/json")
        if status not in (200, 201):
            raise DriveError(f"creazione cartella {name} non riuscita ({status}): {resp}")
        return resp["id"]

    def create(self, parent, path):
        name = os.path.basename(path)
        mime = MIME.get(os.path.splitext(name)[1].lower()) or mimetypes.guess_type(name)[0] or "application/octet-stream"
        boundary = uuid.uuid4().hex
        with open(path, "rb") as f:
            content = f.read()
        body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                + json.dumps({"name": name, "parents": [parent]})
                + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
        status, resp = self._api("POST", f"{UPLOAD}/files?uploadType=multipart&supportsAllDrives=true&fields=id",
                                 body, f"multipart/related; boundary={boundary}")
        if status not in (200, 201):
            raise DriveError(f"caricamento di {name} non riuscito ({status}): {resp}")
        return resp["id"]

    def update(self, file_id, path):
        with open(path, "rb") as f:
            content = f.read()
        mime = MIME.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        status, resp = self._api("PATCH", f"{UPLOAD}/files/{file_id}?uploadType=media&supportsAllDrives=true&fields=id",
                                 content, mime)
        if status == 404:
            return None
        if status != 200:
            raise DriveError(f"aggiornamento di {os.path.basename(path)} non riuscito ({status}): {resp}")
        return resp["id"]

    # ----- mirror a local folder -----
    def sync(self, local_root, root_id, state):
        """Upload new files and re-upload changed ones. Never deletes anything on Drive."""
        folders = state.setdefault("folders", {})
        files = state.setdefault("files", {})
        if folders.get("__root__") != root_id:  # folder id changed: start a fresh mapping
            folders.clear(); files.clear(); folders["__root__"] = root_id
        sent = 0
        for dirpath, dirnames, filenames in os.walk(local_root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            rel_dir = os.path.relpath(dirpath, local_root)
            parent = root_id if rel_dir == "." else folders.get(rel_dir)
            if parent is None:
                up = os.path.dirname(rel_dir)
                parent = self.ensure_folder(root_id if up in ("", ".") else folders[up], os.path.basename(rel_dir))
                folders[rel_dir] = parent
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                full = os.path.join(dirpath, name)
                rel = os.path.normpath(os.path.join(rel_dir, name))
                with open(full, "rb") as fh:
                    sig = hashlib.sha1(fh.read()).hexdigest()
                known = files.get(rel)
                if known and known["sig"] == sig:
                    continue
                fid = known and self.update(known["id"], full)
                if not fid:
                    existing = self.find(parent, name)  # e.g. state lost: avoid duplicates
                    fid = self.update(existing, full) if existing else None
                    fid = fid or self.create(parent, full)
                files[rel] = {"id": fid, "sig": sig}
                sent += 1
        return sent
