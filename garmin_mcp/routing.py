"""Geocoding (OpenStreetMap Nominatim) and routing (OpenRouteService) to build GPX routes.

Routes are saved in <addon_config>/routes/: <id>.gpx, <id>.html (map preview) and index.json.
"""
import asyncio
import json
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from xml.sax.saxutils import escape

import httpx

NOMINATIM = "https://nominatim.openstreetmap.org"
# api.openrouteservice.org was shut down in November 2026: the same key works on api.heigit.org
ORS_DIRECTIONS = "https://api.heigit.org/openrouteservice/v2/directions"
ORS_GEOCODE = "https://api.heigit.org/pelias/v1/search"
USER_AGENT = "garmin-mcp-ha-addon/0.5 (+https://github.com/federicotallone/ha_addon_garminmcp)"

# our profile names -> OpenRouteService profiles
PROFILES = {
    "running": "foot-walking",
    "walking": "foot-walking",
    "hiking": "foot-hiking",
    "trail_running": "foot-hiking",
    "cycling": "cycling-regular",
    "road_biking": "cycling-road",
    "mountain_biking": "cycling-mountain",
    "gravel_cycling": "cycling-regular",
}
LATLON_RE = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*[,; ]\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


class RoutingError(RuntimeError):
    pass


class Router:
    def __init__(self, base_dir, ors_key, home_location, zones_provider=None):
        self.dir = os.path.join(base_dir, "routes")
        self.ors_key = (ors_key or "").strip()
        self.home = (home_location or "").strip()
        self._last_nominatim = 0.0
        self._nlock = asyncio.Lock()
        self._home_coords = None
        self._zones_provider = zones_provider  # async () -> [{id, name, lat, lon, radius}] (HA zones)
        self._zones, self._zones_at = None, 0.0
        os.makedirs(self.dir, exist_ok=True)

    # ------------------------------------------------------------ geocoding
    async def geocode(self, query, limit=5):
        query = (query or "").strip()
        if not query:
            raise RoutingError("Indirizzo vuoto.")
        m = LATLON_RE.match(query)
        if m:
            lat, lon = float(m.group(1)), float(m.group(2))
            return [{"name": f"{lat:.6f}, {lon:.6f}", "lat": lat, "lon": lon, "type": "coordinates"}]
        limit = max(1, min(int(limit), 10))
        out = []
        if self.ors_key:
            # OpenRouteService geocoder (Pelias): copes with partial names ("Piazza Galimberti, Cuneo")
            # better than Nominatim. Results near home come first.
            try:
                out = await self._geocode_ors(query, limit)
            except (httpx.HTTPError, RoutingError, ValueError, KeyError):
                out = []
        if not out:
            out = await self._geocode_nominatim(query, limit)
        return out

    # ------------------------------------------------------------ Home Assistant zones
    async def zones(self):
        if self._zones_provider is None:
            return []
        if self._zones is None or time.monotonic() - self._zones_at > 300:
            try:
                self._zones = [z for z in await self._zones_provider()
                               if z.get("lat") is not None and z.get("lon") is not None]
                self._zones_at = time.monotonic()
            except Exception:  # noqa: BLE001 - zones are a convenience, never break routing
                return self._zones or []
        return self._zones

    @staticmethod
    def _norm(t):
        return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()

    async def find_zone(self, text):
        """HA zone by name or entity id: exact match first, then a unique partial match."""
        q = self._norm(text)
        if len(q) < 3:
            return None
        zones = await self.zones()
        for z in zones:
            if q in (self._norm(z["name"]), self._norm(z["id"]), self._norm(z["id"].split(".", 1)[-1])):
                return z
        part = [z for z in zones if q in self._norm(z["name"]) or q in self._norm(z["id"].split(".", 1)[-1])]
        return part[0] if len(part) == 1 else None

    async def _home_zone(self):
        for z in await self.zones():
            if z["id"] == "zone.home":
                return z
        return None

    async def _home_focus(self):
        hz = await self._home_zone()
        if hz:
            return (hz["lat"], hz["lon"])
        if self._home_coords is None and self.home:
            m = LATLON_RE.match(self.home)
            if m:
                self._home_coords = (float(m.group(1)), float(m.group(2)))
            else:
                try:
                    found = await self._geocode_nominatim(self.home, 1)
                    self._home_coords = (found[0]["lat"], found[0]["lon"]) if found else False
                except (httpx.HTTPError, RoutingError):
                    return None
        return self._home_coords or None

    async def _geocode_ors(self, query, limit):
        params = {"api_key": self.ors_key, "text": query, "size": limit, "lang": "it"}
        focus = await self._home_focus()
        if focus:
            params["focus.point.lat"], params["focus.point.lon"] = focus
        async with httpx.AsyncClient(timeout=20, headers={"Authorization": self.ors_key}) as c:
            r = await c.get(ORS_GEOCODE, params=params)
        if r.status_code >= 400:
            raise RoutingError(f"geocoding ORS {r.status_code}")
        res = []
        for f in r.json().get("features", []):
            lon, lat = f["geometry"]["coordinates"][:2]
            p = f.get("properties", {})
            res.append({"name": p.get("label") or p.get("name"), "lat": float(lat), "lon": float(lon),
                        "type": p.get("layer"), "confidence": p.get("confidence")})
        return res

    async def _geocode_nominatim(self, query, limit):
        async with self._nlock:  # Nominatim usage policy: at most 1 request per second
            wait = 1.05 - (time.monotonic() - self._last_nominatim)
            if wait > 0:
                await asyncio.sleep(wait)
            async with httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT}) as c:
                r = await c.get(f"{NOMINATIM}/search", params={
                    "q": query, "format": "jsonv2", "limit": limit,
                    "accept-language": "it", "addressdetails": 0})
            self._last_nominatim = time.monotonic()
        if r.status_code >= 400:
            raise RoutingError(f"Geocoding non riuscito ({r.status_code}): riprova tra poco.")
        try:
            data = r.json()
        except ValueError:
            raise RoutingError("Geocoding non riuscito (risposta non valida): riprova tra poco.") from None
        return [{"name": x.get("display_name"), "lat": float(x["lat"]), "lon": float(x["lon"]),
                 "type": x.get("type")} for x in data]

    async def _point(self, p):
        if isinstance(p, (list, tuple)) and len(p) == 2:
            return {"name": f"{float(p[0]):.6f}, {float(p[1]):.6f}", "lat": float(p[0]), "lon": float(p[1])}
        if isinstance(p, dict) and "lat" in p and "lon" in p:
            return {"name": p.get("name") or f"{p['lat']}, {p['lon']}", "lat": float(p["lat"]),
                    "lon": float(p["lon"])}
        text = str(p).strip()
        if text.lower() in ("casa", "home", "me", "zone.home", ""):
            hz = await self._home_zone()
            if hz:
                return {"name": "Casa", "lat": hz["lat"], "lon": hz["lon"], "zone": "zone.home"}
            if not self.home:
                raise RoutingError("Nessun punto di partenza predefinito: manca la zona Home in Home "
                                   "Assistant e home_location è vuoto. Indica un luogo o una zona.")
            found = await self.geocode(self.home, 1)
            if not found:
                raise RoutingError("home_location non trovato: controlla l'indirizzo o usa \"lat,lon\".")
            return {**found[0], "name": "Casa"}
        z = await self.find_zone(text)
        if z:
            return {"name": z["name"], "lat": z["lat"], "lon": z["lon"], "zone": z["id"]}
        found = await self.geocode(text, 1)
        if not found:
            raise RoutingError(f"Indirizzo non trovato: {text}")
        return found[0]

    # ------------------------------------------------------------ routing
    async def plan(self, points=None, profile="running", round_trip_km=None, name=None, seed=None):
        if not self.ors_key:
            raise RoutingError("Manca la chiave OpenRouteService: inseriscila nell'opzione ors_api_key "
                               "dell'add-on (gratuita su openrouteservice.org).")
        ors_profile = PROFILES.get(profile)
        if not ors_profile:
            raise RoutingError(f"profile non valido: usa uno tra {', '.join(PROFILES)}")
        points = list(points or [])
        body = {"elevation": True, "instructions": False}
        if round_trip_km:
            km = float(round_trip_km)
            if not 1 <= km <= 100:
                raise RoutingError("round_trip_km deve essere tra 1 e 100.")
            if len(points) > 1:
                raise RoutingError("Per un anello indica solo il punto di partenza.")
            start = await self._point(points[0] if points else "casa")
            pts = [start]
            body["options"] = {"round_trip": {"length": int(km * 1000), "points": 5,
                                              "seed": int(seed) if seed is not None else secrets.randbelow(90)}}
        else:
            if len(points) < 2:
                raise RoutingError("Servono almeno partenza e arrivo (oppure round_trip_km per un anello).")
            if len(points) > 25:
                raise RoutingError("Al massimo 25 punti.")
            pts = [await self._point(p) for p in points]
        body["coordinates"] = [[p["lon"], p["lat"]] for p in pts]
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(f"{ORS_DIRECTIONS}/{ors_profile}/geojson", json=body,
                             headers={"Authorization": self.ors_key, "Accept": "application/geo+json"})
        if r.status_code in (401, 403):
            raise RoutingError("OpenRouteService ha rifiutato la chiave (ors_api_key).")
        if r.status_code == 429:
            raise RoutingError("Limite giornaliero di OpenRouteService raggiunto: riprova domani.")
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", {}).get("message") or r.text[:300]
            except ValueError:
                msg = r.text[:300]
            raise RoutingError(f"OpenRouteService: {msg}")
        feat = r.json()["features"][0]
        coords = feat["geometry"]["coordinates"]  # [lon, lat, ele]
        props = feat.get("properties", {})
        summ = props.get("summary", {})
        route = {
            "id": datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2),
            "name": (name or self._auto_name(pts, profile, round_trip_km)).strip()[:80],
            "profile": profile,
            "round_trip": bool(round_trip_km),
            "waypoints": [{"name": p["name"], "lat": p["lat"], "lon": p["lon"]} for p in pts],
            "distance_km": round((summ.get("distance") or _length(coords)) / 1000, 2),
            "ascent_m": round(props.get("ascent") or 0),
            "descent_m": round(props.get("descent") or 0),
            "points": len(coords),
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        with open(self._path(route["id"], "gpx"), "w") as f:
            f.write(to_gpx(route["name"], coords))
        with open(self._path(route["id"], "html"), "w") as f:
            f.write(to_html(route, coords))
        idx = self._index()
        idx.insert(0, route)
        self._save_index(idx[:200])
        return route

    @staticmethod
    def _auto_name(pts, profile, km):
        first = pts[0]["name"].split(",")[0]
        if km:
            return f"Anello {float(km):g} km da {first}"
        return f"{first} → {pts[-1]['name'].split(',')[0]}"

    # ------------------------------------------------------------ storage
    def _path(self, rid, ext):
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}", rid or ""):
            raise RoutingError("route_id non valido.")
        return os.path.join(self.dir, f"{rid}.{ext}")

    def _index(self):
        try:
            with open(os.path.join(self.dir, "index.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return []

    def _save_index(self, idx):
        tmp = os.path.join(self.dir, "index.json.tmp")
        with open(tmp, "w") as f:
            json.dump(idx, f, ensure_ascii=False, indent=1)
        os.replace(tmp, os.path.join(self.dir, "index.json"))

    def list(self, limit=20):
        return self._index()[:limit]

    def get(self, rid):
        for r in self._index():
            if r["id"] == rid:
                return r
        raise RoutingError(f"Percorso {rid} non trovato.")

    def gpx_path(self, rid):
        p = self._path(rid, "gpx")
        if not os.path.exists(p):
            raise RoutingError(f"Percorso {rid} non trovato.")
        return p

    def file_path(self, filename):
        """Path of a served file (<id>.gpx or <id>.html), or None."""
        m = re.fullmatch(r"([0-9]{8}-[0-9]{6}-[0-9a-f]{4})\.(gpx|html)", filename or "")
        if not m:
            return None
        p = self._path(m.group(1), m.group(2))
        return p if os.path.exists(p) else None

    def save_gpx(self, gpx_text, name):
        """Stores a GPX given as text (e.g. from a file the user shared)."""
        coords = parse_gpx(gpx_text)
        if len(coords) < 2:
            raise RoutingError("Il GPX non contiene una traccia (servono almeno 2 punti).")
        route = {
            "id": datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2),
            "name": (name or "Traccia importata").strip()[:80], "profile": None, "round_trip": False,
            "waypoints": [], "distance_km": round(_length(coords) / 1000, 2),
            "ascent_m": round(sum(max(b[2] - a[2], 0) for a, b in zip(coords, coords[1:])
                                  if len(a) > 2 and len(b) > 2)),
            "descent_m": round(sum(max(a[2] - b[2], 0) for a, b in zip(coords, coords[1:])
                                   if len(a) > 2 and len(b) > 2)),
            "points": len(coords), "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        with open(self._path(route["id"], "gpx"), "w") as f:
            f.write(to_gpx(route["name"], coords))
        with open(self._path(route["id"], "html"), "w") as f:
            f.write(to_html(route, coords))
        idx = self._index()
        idx.insert(0, route)
        self._save_index(idx[:200])
        return route

    def delete(self, rid):
        for ext in ("gpx", "html"):
            try:
                os.remove(self._path(rid, ext))
            except FileNotFoundError:
                pass
        self._save_index([r for r in self._index() if r["id"] != rid])
        return {"deleted": True, "route_id": rid}


# ---------------------------------------------------------------- helpers
def _hav(a, b):
    r = 6371000.0
    la1, la2 = math.radians(a[1]), math.radians(b[1])
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin(math.radians(b[0] - a[0]) / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(h))


def _length(coords):
    return sum(_hav(a, b) for a, b in zip(coords, coords[1:]))


def to_gpx(name, coords):
    pts = "\n".join(
        f'      <trkpt lat="{c[1]:.6f}" lon="{c[0]:.6f}">' + (f"<ele>{c[2]:.1f}</ele>" if len(c) > 2 else "")
        + "</trkpt>" for c in coords)
    n = escape(name)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<gpx version="1.1" creator="Garmin MCP (Home Assistant)" xmlns="http://www.topografix.com/GPX/1/1">\n'
            f"  <metadata><name>{n}</name></metadata>\n"
            f"  <trk>\n    <name>{n}</name>\n    <trkseg>\n{pts}\n    </trkseg>\n  </trk>\n</gpx>\n")


def parse_gpx(text):
    """Returns [[lon, lat, ele?], ...] from trkpt, rtept or wpt elements (namespace-agnostic)."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(text.encode() if isinstance(text, str) else text)
    except ET.ParseError as e:
        raise RoutingError(f"GPX non valido: {e}") from e
    out = []
    for tag in ("trkpt", "rtept"):
        for el in root.iter():
            if el.tag.split("}")[-1] == tag:
                try:
                    c = [float(el.get("lon")), float(el.get("lat"))]
                except (TypeError, ValueError):
                    continue
                for ch in el:
                    if ch.tag.split("}")[-1] == "ele":
                        try:
                            c.append(float(ch.text))
                        except (TypeError, ValueError):
                            pass
                out.append(c)
        if out:
            break
    return out


def to_html(route, coords):
    latlngs = json.dumps([[round(c[1], 6), round(c[0], 6)] for c in coords])
    title = escape(route["name"])
    info = f'{route["distance_km"]} km · +{route["ascent_m"]} m / −{route["descent_m"]} m'
    return f"""<!doctype html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>html,body{{margin:0;height:100%;font-family:system-ui,sans-serif}}#map{{position:absolute;inset:0}}
#box{{position:absolute;z-index:1000;top:10px;left:50px;right:10px;max-width:420px;background:#fff;
padding:8px 12px;border-radius:8px;box-shadow:0 1px 6px rgba(0,0,0,.3)}}
#box b{{display:block}}#box a{{color:#06c}}</style></head>
<body><div id="map"></div>
<div id="box"><b>{title}</b>{info} · <a href="{route['id']}.gpx" download>Scarica GPX</a></div>
<script>
var pts={latlngs};
var map=L.map('map');
L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',
 {{maxZoom:19,attribution:'&copy; OpenStreetMap'}}).addTo(map);
var line=L.polyline(pts,{{color:'#e4572e',weight:5}}).addTo(map);
L.circleMarker(pts[0],{{radius:7,color:'#2a9d8f',fillOpacity:1}}).addTo(map).bindTooltip('Partenza');
L.circleMarker(pts[pts.length-1],{{radius:6,color:'#264653',fillOpacity:1}}).addTo(map).bindTooltip('Arrivo');
map.fitBounds(line.getBounds(),{{padding:[30,30]}});
</script></body></html>
"""
