"""HTTP server: JSON API + static files. Standard library only.

Run:  python3 -m app.server          (http://localhost:8000)
Env:  PORT, DATABASE_URL (Postgres; otherwise local SQLite), APP_TOKEN, PRIVATE_READS, TZ

APP_TOKEN guards every write (recording, band memory). Reading the dashboard is open to
anyone with the link, so it works on any device without a token; set PRIVATE_READS=1 to
require the token for reads too.
"""
import hmac
import json
import mimetypes
import os
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .db import DB, ROOT
from .service import Service

if hasattr(time, "tzset"):
    time.tzset()            # honour TZ so "which day was this night" is your local day

PUBLIC = os.path.join(ROOT, "public")
TOKEN = os.environ.get("APP_TOKEN", "")
PRIVATE_READS = os.environ.get("PRIVATE_READS", "") not in ("", "0", "false")
MAX_BODY = 25 * 1024 * 1024        # band-memory batches can be large
PAGES = {"/": "index.html", "/relay": "index.html"}    # /relay opens the Record tab
# Render sets RENDER_GIT_COMMIT. Stamped on pages and script URLs so phones never run stale JS.
VERSION = (os.environ.get("RENDER_GIT_COMMIT") or "dev")[:7]

service = None


class Handler(BaseHTTPRequestHandler):
    server_version = "IndieBionics/1.0"

    def log_message(self, fmt, *args):
        if not os.environ.get("QUIET"):
            super().log_message(fmt, *args)

    # ---------------------------------------------------------------- utils
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _authorized(self, method, qs):
        if not TOKEN or (method == "GET" and not PRIVATE_READS):
            return True
        given = self.headers.get("X-App-Token") or qs.get("token", [""])[0]
        return hmac.compare_digest(given.encode(), TOKEN.encode())

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    # --------------------------------------------------------------- routes
    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if url.path == "/healthz":
            return self._json(200, {"ok": True, "version": VERSION})
        if url.path.startswith("/api/"):
            return self._api("GET", url.path, qs)
        self._static(url.path)

    def do_POST(self):
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        self._api("POST", url.path, parse_qs(url.query))

    def _api(self, method, path, qs):
        if not self._authorized(method, qs):
            return self._json(401, {"error": "missing or wrong app token"})
        q = lambda k, d=None: qs.get(k, [d])[0]  # noqa: E731
        try:
            if method == "GET" and path == "/api/today":
                return self._json(200, service.today())
            if method == "GET" and path == "/api/live":
                return self._json(200, service.live(q("since")))
            if method == "GET" and path == "/api/sleep":
                return self._json(200, service.sleep(q("day")))
            if method == "GET" and path == "/api/series":
                return self._json(200, service.series(q("range", "60m")))
            if method == "GET" and path == "/api/history":
                return self._json(200, service.history_status())
            if method == "GET" and path == "/api/trends":
                return self._json(200, service.trends(int(q("days", 30))))
            if method == "POST":
                body = self._body()
                if path == "/api/session/start":
                    return self._json(200, service.start_session(body.get("kind", "live"), body.get("note")))
                if path == "/api/session/end":
                    return self._json(200, service.end_session(int(body["id"])))
                if path == "/api/readings":
                    return self._json(200, service.add_readings(int(body["session_id"]), body.get("readings", [])))
                if path == "/api/history/batch":
                    return self._json(200, service.add_history_batch(body.get("frames", [])))
                if path == "/api/history/finish":
                    return self._json(200, {"nights": service.score_history(int(body["first_ts"]),
                                                                            int(body["last_ts"]))})
                if path == "/api/sample/clear":
                    return self._json(200, service.clear_samples())
            return self._json(404, {"error": "not found"})
        except LookupError as e:
            return self._json(404, {"error": str(e)})
        except (ValueError, KeyError) as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:  # pragma: no cover
            traceback.print_exc()
            return self._json(500, {"error": str(e)})

    def _static(self, path):
        rel = PAGES.get(path, path.lstrip("/"))
        full = os.path.realpath(os.path.join(PUBLIC, rel))
        if not full.startswith(os.path.realpath(PUBLIC) + os.sep) or not os.path.isfile(full):
            return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            body = f.read()
        if full.endswith(".html"):
            body = (body.replace(b'.js"></script>', f'.js?v={VERSION}"></script>'.encode())
                        .replace(b'.css">', f'.css?v={VERSION}">'.encode())
                        .replace(b"{{VERSION}}", VERSION.encode()))
        self._send(200, body, ctype)


def main():
    global service
    service = Service(DB())
    port = int(os.environ.get("PORT", 8000))
    print(f"IndieBionics on http://localhost:{port}  (db: {service.db.kind}, token: {'writes' + (' and reads' if PRIVATE_READS else '') if TOKEN else 'off'})")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
