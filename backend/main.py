import datetime
import gzip
import http.server
import io
import json
import os
import socketserver
import sys
import threading
import time
import urllib.parse

# Load .env file if present (no external deps needed)
def _load_env():
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, _, val = line.partition("=")
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = val
_load_env()

from .routes import find_route, _json as _route_json

from .api import (
    handle_api_bortle_batch_logic,
    handle_test_notification,
)
from .tasks import favorites_background_task
from .utils import load_cities

import mimetypes
mimetypes.add_type('application/wasm', '.wasm')
mimetypes.add_type('text/javascript', '.js')
mimetypes.add_type('text/javascript', '.mjs')

PORT = int(os.environ.get("PORT", 3000))
_server_start_time = time.time()

# ─── Simple in-memory rate limiter ───
_rate_limit_store = {}
_rate_limit_lock = threading.Lock()
_RATE_LIMIT_WINDOW = 60  # seconds
_RATE_LIMIT_MAX = 300    # max requests per window per IP


def _check_rate_limit(client_ip):
    now = time.time()
    with _rate_limit_lock:
        # Drop expired windows so the dict cannot grow without bound
        if len(_rate_limit_store) > 5000:
            for ip in [k for k, v in _rate_limit_store.items() if now - v["start"] >= _RATE_LIMIT_WINDOW]:
                del _rate_limit_store[ip]
        entry = _rate_limit_store.get(client_ip)
        if entry and now - entry["start"] < _RATE_LIMIT_WINDOW:
            if entry["count"] >= _RATE_LIMIT_MAX:
                return False
            entry["count"] += 1
        else:
            _rate_limit_store[client_ip] = {"start": now, "count": 1}
    return True


# ─── Static file serving ───
# Only these paths are public. Everything else in the repo (.git, .env,
# settings.json, backend/*.py, android-v2/ ...) used to be downloadable
# because SimpleHTTPRequestHandler serves the whole working directory.
_STATIC_FILES = {"/index.html", "/ar.html", "/manifest.json", "/sw.js", "/favicon.ico"}
_STATIC_DIRS = ("/lib/", "/src/", "/test-skydata/", "/docs/")
# Long-lived cache for vendored libraries and data that rarely change;
# app code (html/js/css under src/) is revalidated every load (cheap 304).
_LONG_CACHE_DIRS = ("/lib/", "/test-skydata/", "/docs/")
_COMPRESSIBLE_EXTS = {".html", ".css", ".js", ".mjs", ".json", ".svg", ".txt", ".wasm", ".eph", ".utf8", ".md"}
_gzip_cache = {}  # (abs_path, mtime_ns, size) -> gzipped bytes
_gzip_cache_lock = threading.Lock()
_GZIP_CACHE_MAX_BYTES = 32 * 1024 * 1024
_gzip_cache_bytes = 0


def _gzip_cached(abs_path, st):
    global _gzip_cache_bytes
    key = (abs_path, st.st_mtime_ns, st.st_size)
    with _gzip_cache_lock:
        hit = _gzip_cache.get(key)
    if hit is not None:
        return hit
    with open(abs_path, "rb") as f:
        raw = f.read()
    data = gzip.compress(raw, compresslevel=6)
    with _gzip_cache_lock:
        if _gzip_cache_bytes + len(data) > _GZIP_CACHE_MAX_BYTES:
            _gzip_cache.clear()
            _gzip_cache_bytes = 0
        _gzip_cache[key] = data
        _gzip_cache_bytes += len(data)
    return data


def _read_json_body(handler, limit):
    length = min(int(handler.headers.get("Content-Length", 0) or 0), limit)
    return json.loads(handler.rfile.read(length).decode("utf-8") or "null")


class CORSRequestHandler(http.server.SimpleHTTPRequestHandler):
    # Keep-alive for the many module/asset requests (HTTP/1.1).
    protocol_version = "HTTP/1.1"

    def send_header(self, keyword, value):
        if keyword.lower() == "cache-control":
            self._cache_header_sent = True
        super().send_header(keyword, value)

    def _client_ip(self):
        return self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or self.client_address[0]

    def _rate_limited(self):
        if self.path.startswith("/api/") and not self.path.startswith(("/api/tile-proxy/", "/api/tile/")):
            if not _check_rate_limit(self._client_ip()):
                self._json(429, {"error": "Too many requests. Slow down."})
                return True
        return False

    def do_GET(self):
        self._cache_header_sent = False
        if self._rate_limited():
            return
        handler = find_route(self.path, "GET")
        if handler:
            handler(self)
        else:
            self._serve_static()

    def do_HEAD(self):
        self._cache_header_sent = False
        self._serve_static(head_only=True)

    def _serve_static(self, head_only=False):
        url_path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if url_path in ("", "/"):
            url_path = "/index.html"
        parts = url_path.split("/")
        allowed = url_path in _STATIC_FILES or url_path.startswith(_STATIC_DIRS)
        if not allowed or any(p.startswith(".") for p in parts if p) or ".." in parts:
            self.send_error(404, "File not found")
            return
        abs_path = self.translate_path(url_path)
        root = os.path.realpath(os.getcwd())
        if not os.path.realpath(abs_path).startswith(root + os.sep) or not os.path.isfile(abs_path):
            self.send_error(404, "File not found")
            return

        st = os.stat(abs_path)
        etag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
        last_modified = self.date_time_string(int(st.st_mtime))
        cache_control = (
            "public, max-age=86400" if url_path.startswith(_LONG_CACHE_DIRS) else "no-cache"
        )
        inm = self.headers.get("If-None-Match")
        ims = self.headers.get("If-Modified-Since")
        not_modified = (inm is not None and etag in [t.strip() for t in inm.split(",")]) or (
            inm is None and ims == last_modified
        )
        if not_modified:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            return

        ext = os.path.splitext(abs_path)[1].lower()
        ctype = self.guess_type(abs_path)
        accepts_gzip = "gzip" in self.headers.get("Accept-Encoding", "")
        if accepts_gzip and ext in _COMPRESSIBLE_EXTS and st.st_size > 512:
            body = _gzip_cached(abs_path, st)
            encoding = "gzip"
        else:
            with open(abs_path, "rb") as f:
                body = f.read()
            encoding = None

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", last_modified)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_POST(self):
        self._cache_header_sent = False
        if self._rate_limited():
            return
        if self.path == "/api/favorites":
            try:
                data = _read_json_body(self, 65536)
                if not isinstance(data, list):
                    raise ValueError("favorites must be a list")
                with open("backend/data/favorites.json", "w") as f:
                    json.dump(data, f)
                self._json(200, {"success": True})
            except Exception:
                self._json(500, {"error": "Failed to save"})
        elif self.path == "/api/bortle-batch":
            try:
                body = _read_json_body(self, 65536)
                if not isinstance(body, list) or len(body) > 200:
                    raise ValueError("expected a list of at most 200 points")
                self._json(200, handle_api_bortle_batch_logic(body))
            except Exception as e:
                print("Bortle batch error:", e)
                self._json(500, {"error": "Batch bortle failed"})
        elif self.path == "/api/settings":
            try:
                new_data = _read_json_body(self, 8192) or {}
                # Only public, validated keys may be changed from the browser.
                # Email/app-password stay server-side and are never overwritten here.
                interval = int(new_data.get("interval"))
                if not 10 <= interval <= 7 * 86400:
                    raise ValueError("interval out of range")
                existing = {}
                if os.path.exists("settings.json"):
                    with open("settings.json", "r") as f:
                        existing = json.load(f)
                existing["interval"] = interval
                with open("settings.json", "w") as f:
                    json.dump(existing, f)
                self._json(200, {"success": True})
            except Exception:
                self._json(400, {"error": "Failed to save settings"})
        elif self.path == "/api/test-notification":
            try:
                handle_test_notification()
                self._json(200, {"success": True})
            except Exception:
                self._json(500, {"error": "Failed to trigger notification"})
        else:
            self._json(404, {"error": "Not found"})

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def end_headers(self):
        # API responses are dynamic: never cache unless the route chose a policy
        if not getattr(self, "_cache_header_sent", False):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def get_status_color(self, status_code):
        if status_code >= 500:
            return "\033[31m"
        elif status_code >= 400:
            return "\033[33m"
        elif status_code >= 300:
            return "\033[36m"
        return "\033[32m"

    def get_size_str(self, response_size, path):
        size_bytes = 0
        if response_size != "-" and str(response_size).isdigit():
            size_bytes = int(response_size)
        else:
            local_path = "." + path.split("?")[0]
            if local_path == "./" or local_path.endswith("/"):
                local_path = os.path.join(local_path, "index.html")
            try:
                if os.path.isfile(local_path):
                    size_bytes = os.path.getsize(local_path)
            except OSError:
                pass

        if size_bytes >= 1024 * 1024:
            return f"{size_bytes / (1024*1024):.2f} MB"
        elif size_bytes >= 1024:
            return f"{size_bytes / 1024:.2f} KB"
        elif size_bytes > 0:
            return f"{size_bytes} B"
        return "0 B"

    def log_message(self, format, *args):
        try:
            request_line = args[0]
            status_code = int(args[1])
            response_size = args[2]
        except (IndexError, ValueError):
            super().log_message(format, *args)
            return

        parts = request_line.split()
        method = parts[0] if len(parts) > 0 else "GET"
        path = parts[1] if len(parts) > 1 else "/"

        cyan = "\033[36m"
        reset = "\033[0m"
        bold = "\033[1m"
        dim = "\033[2m"

        status_color = self.get_status_color(status_code)
        time_str = datetime.datetime.now().strftime("%X")
        size_str = self.get_size_str(response_size, path)

        print(
            f"[{time_str}] {bold}{cyan}{method}{reset} {bold}{path}{reset} "
            f"→ {status_color}{status_code}{reset} ({dim}{size_str}{reset})"
        )


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def start_server():
    global _server_start_time
    _server_start_time = time.time()
    ThreadedHTTPServer._start_time = _server_start_time
    # Attach _json helper to handler class for route functions
    CORSRequestHandler._json = _route_json
    load_cities()
    t = threading.Thread(target=favorites_background_task, daemon=True)
    t.start()

    try:
        socketserver.TCPServer.allow_reuse_address = True
        with ThreadedHTTPServer(("", PORT), CORSRequestHandler) as httpd:
            print("=" * 50)
            print("🚀 StarGaze Python Server started successfully!")
            print(f"👉 Server URL: http://localhost:{PORT}")
            print(f"Serving directory: {os.getcwd()}")
            print("Logging format: [Time] Method Path → Status (Size)")
            print("Background Notification Task: Running (every 4 hours)")
            print("=" * 50 + "\n")
            httpd.serve_forever()
    except OSError:
        red = "\033[31m"
        bold = "\033[1m"
        yellow = "\033[33m"
        reset = "\033[0m"
        print(f"\n{bold}{red}❌ Error: Port {PORT} is already in use.{reset}")
        print(
            f"{yellow}It looks like another server is running (e.g. Node server or another Python instance).{reset}"
        )
        print("\nTo resolve this, you can:")
        print(f"1. Kill the existing process running on port {PORT}:")
        print(f"   {bold}kill -9 $(lsof -t -i:{PORT}){reset}")
        print(
            f"2. Or run the server on a different port by modifying PORT in backend/main.py.{reset}\n"
        )
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nShutting down server...")
        sys.exit(0)


if __name__ == "__main__":
    start_server()
