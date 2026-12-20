"""Route registry — maps URL path patterns to handler functions.
Each handler receives (self, path) where self is the CORSRequestHandler instance.
Add new routes by appending to ROUTES list.
"""
import gzip
import json
import os
import time
import urllib.parse

from .api import (
    handle_api_geocode_logic,
    handle_api_reverse_geocode_logic,
    handle_api_nearby_logic,
    handle_api_bortle_logic,
    handle_api_famous_spots,
    handle_api_satellite_cloud_logic,
    handle_api_tide_logic,
    handle_api_tide_curve,
    handle_api_tide_search_logic,
    handle_api_accuweather_current,
    handle_api_weatherapi_current,
    handle_api_weatherapi_forecast,
    handle_api_owm_current,
    handle_api_windy_current,
    handle_api_windy_forecast,
    handle_api_metar_proxy,
    handle_api_tile_logic,
    handle_api_tile_proxy_logic,
)


def _json(self, status, data):
    body = json.dumps(data).encode("utf-8")
    gz = len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding", "") if self.headers else "")
    if gz:
        body = gzip.compress(body, compresslevel=5)
    self.send_response(status)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(body)))
    if gz:
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
    self.send_header("Access-Control-Allow-Origin", "*")
    self.end_headers()
    self.wfile.write(body)


def _health(self):
    self._json(200, {
        "status": "ok",
        "uptime": time.time() - self.server._start_time if hasattr(self.server, '_start_time') else 0,
        "google_key_set": bool(os.environ.get("GOOGLE_MAPS_API_KEY", "")),
        "accuweather_key_set": bool(os.environ.get("ACCUWEATHER_KEY", "")),
        "windy_key_set": bool(os.environ.get("WINDY_KEY", "") or os.environ.get("WINDY_API_KEY", "")),
    })


def _geocode(self):
    try:
        data = handle_api_geocode_logic(self.path)
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})


def _reverse_geocode(self):
    try:
        data = handle_api_reverse_geocode_logic(self.path)
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})


def _nearby(self):
    try:
        places = handle_api_nearby_logic(self.path)
        self._json(200, places)
    except ValueError:
        self._json(400, {"error": "Invalid parameters"})


def _bortle(self):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        lat = float(q.get("lat", ["0"])[0])
        lon = float(q.get("lon", ["0"])[0])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Invalid coordinates")
        data = handle_api_bortle_logic(lat, lon)
        self._json(200, data)
    except ValueError:
        self._json(400, {"error": "Invalid parameters"})


def _famous_spots(self):
    try:
        data = handle_api_famous_spots()
        self._json(200, data)
    except Exception:
        self._json(500, {"error": "Failed"})


def _satellite_cloud(self):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        data = handle_api_satellite_cloud_logic(float(q.get("lat", ["0"])[0]), float(q.get("lon", ["0"])[0]))
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})


def _tide(self):
    try:
        data = handle_api_tide_logic(self.path)
        self._json(200, data)
    except ValueError:
        self._json(400, {"error": "Invalid parameters"})


def _tide_curve(self):
    try:
        data = handle_api_tide_curve(self.path)
        self._json(200, data)
    except ValueError:
        self._json(400, {"error": "Invalid parameters"})
    except Exception as e:
        print(f"tide-curve error: {e}")
        self._json(500, {"error": "Tide curve unavailable"})


def _accuweather(self):
    try:
        data = handle_api_accuweather_current(self.path)
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})


def _weatherapi(self):
    try:
        data = handle_api_weatherapi_current(self.path)
        if isinstance(data, (bytes, str)):
            data = json.loads(data)
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})


def _owm(self):
    try:
        data = handle_api_owm_current(self.path)
        if isinstance(data, (bytes, str)):
            data = json.loads(data)
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})


def _windy_current(self):
    try:
        data = handle_api_windy_current(self.path)
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})


def _windy_forecast(self):
    try:
        data = handle_api_windy_forecast(self.path)
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})

# ─── Favorites (stateful — reads/writes files) ───

def _favorites_get(self):
    try:
        data = "[]"
        if os.path.exists("backend/data/favorites.json"):
            with open("backend/data/favorites.json", "r") as f:
                data = f.read()
        self._json(200, json.loads(data) if isinstance(data, str) else data)
    except Exception:
        self._json(500, {"error": "Failed to read"})



_curated_cache = None


def _curated_spots(self):
    global _curated_cache
    try:
        if _curated_cache is None:
            with open("backend/curated_spots.json", "r") as f:
                _curated_cache = json.load(f)
        self._json(200, _curated_cache)
    except FileNotFoundError:
        self._json(200, [])
    except Exception:
        self._json(500, {"error": "Failed to read"})


# Keys the browser is allowed to see. settings.json also holds the alert
# email address and its app password, which must never leave the server.
_PUBLIC_SETTINGS = ("interval",)


def _settings_get(self):
    try:
        data = {}
        if os.path.exists("settings.json"):
            with open("settings.json", "r") as f:
                data = json.load(f)
        self._json(200, {k: data[k] for k in _PUBLIC_SETTINGS if k in data})
    except Exception:
        self._json(500, {"error": "Failed to read settings"})


# ─── Proxy routes ───

def _tile(self):
    try:
        data = handle_api_tile_logic(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)
    except Exception:
        self._json(500, {"error": "Failed"})


def _tile_proxy(self):
    try:
        data = handle_api_tile_proxy_logic(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)
    except Exception:
        self._json(500, {"error": "Failed"})


def _metar(self):
    try:
        data = handle_api_metar_proxy(self.path)
        self._json(200, data)
    except Exception:
        self._json(500, {"error": "Failed"})


def _weatherapi_forecast(self):
    try:
        data = handle_api_weatherapi_forecast(self.path)
        self._json(200, data)
    except Exception:
        self._json(500, {"error": "Failed"})


def _tide_search(self):
    try:
        data = handle_api_tide_search_logic(self.path)
        self._json(200, data)
    except Exception as e:
        self._json(500, {"error": str(e)})


def _ar_redirect(self):
    query = ""
    if "?" in self.path:
        query = self.path[self.path.index("?"):]
    self.send_response(302)
    self.send_header("Location", "/ar.html" + query)
    self.send_header("Content-Length", "0")
    self.send_header("Access-Control-Allow-Origin", "*")
    self.end_headers()


# ─── Route table ───
# Format: (path_prefix, handler_function, methods)
# path_prefix matches if self.path starts with it
ROUTES = [
    ("/ar",                     _ar_redirect,       ["GET"]),
    ("/api/health",             _health,            ["GET"]),
    ("/api/geocode",            _geocode,           ["GET"]),
    ("/api/reverse-geocode",    _reverse_geocode,   ["GET"]),
    ("/api/nearby",             _nearby,            ["GET"]),
    ("/api/bortle",             _bortle,            ["GET"]),
    ("/api/famous-spots",       _famous_spots,      ["GET"]),
    ("/api/satellite-cloud",    _satellite_cloud,   ["GET"]),
    ("/api/tide-curve",         _tide_curve,        ["GET"]),
    ("/api/tide",               _tide,              ["GET"]),
    ("/api/accuweather/current",_accuweather,       ["GET"]),
    ("/api/weatherapi/current", _weatherapi,        ["GET"]),
    ("/api/owm/current",        _owm,               ["GET"]),
    ("/api/windy/current",      _windy_current,     ["GET"]),
    ("/api/windy/forecast",     _windy_forecast,    ["GET"]),
    ("/api/favorites",          _favorites_get,     ["GET"]),
    ("/api/curated_spots",      _curated_spots,     ["GET"]),
    ("/api/settings",           _settings_get,      ["GET"]),

    # Proxy routes
    ("/api/tile/",              _tile,              ["GET"]),
    ("/api/tile-proxy/",        _tile_proxy,        ["GET"]),
    ("/api/metar/",             _metar,             ["GET"]),
    ("/api/weatherapi/forecast",_weatherapi_forecast,["GET"]),
    ("/api/tide-search",        _tide_search,       ["GET"]),
]


def find_route(path, method):
    """Find the most specific matching route for path+method. Returns handler or None."""
    best = None
    best_len = -1
    for prefix, handler, methods in ROUTES:
        if method not in methods:
            continue
        if prefix == "/ar":
            matched = path == "/ar" or path.startswith("/ar?") or path.startswith("/ar/")
        else:
            matched = path.startswith(prefix)
        if matched and len(prefix) > best_len:
            best = handler
            best_len = len(prefix)
    return best
