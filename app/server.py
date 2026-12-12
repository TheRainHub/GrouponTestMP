"""Local-only HTTP interface. Only an explicit outcome submission can reach the Sandbox."""
import json
import secrets
import threading
import urllib.request
from datetime import datetime, timezone
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlsplit

from src.detector import _read_env_file
from .cards import ROOT, load_cards, rep_queues

ASSETS = {"/style.css": ("style.css", "text/css"), "/desk.js": ("desk.js", "text/javascript")}
OUTCOMES = ("called_raised", "called_no_change", "skipped_auto", "hold_overloaded", "ops_fulfilment")
HOSTS = {"127.0.0.1:8000", "localhost:8000"}


def render_page(snapshot, nonce):
    folder = Path(__file__).parent
    template = Template((folder / "index.html").read_text(encoding="utf-8"))
    # Merchant text and saved notes must never end the JSON script element.
    data = json.dumps(snapshot).replace("<", "\\u003c")
    return template.substitute(
        nonce=nonce, snapshot=data,
        style=(folder / "style.css").read_text(encoding="utf-8"),
        script=(folder / "desk.js").read_text(encoding="utf-8"),
    ).encode()


class Sandbox:
    def __init__(self):
        try:
            env = _read_env_file(ROOT / ".env")
        except (OSError, UnicodeError):
            env = {}
        self.base = env.get("SANDBOX_BASE_URL", "").rstrip("/")
        self.key = env.get("GROUPON_API_KEY")

    def mark(self, merchant_id, outcome, note):
        if not (self.key and self.base.startswith("https://")):
            return False
        body = {"mark": outcome, "reason": note or outcome.replace("_", " "), "marked_by": "UK rep desk"}
        request = urllib.request.Request(
            f"{self.base}/merchants/{merchant_id}/mark", method="PUT",
            headers={"Authorization": f"Bearer {self.key}", "X-API-Key": self.key,
                     "Content-Type": "application/json"}, data=json.dumps(body).encode())
        with urllib.request.urlopen(request, timeout=4) as response:
            return 200 <= response.status < 300


class Desk:
    def __init__(self, client=None, path=ROOT / "out/local_marks.jsonl"):
        self.data = load_cards()
        self.queues = rep_queues(self.data)
        self.ids = {scope: {c["merchant_id"] for c in cards} for scope, cards in self.queues.items()}
        self.client, self.path = client, path
        self.lock = threading.Lock()
        self.latest = {}
        if path.exists():
            for line in path.read_bytes().splitlines():
                try:
                    record = json.loads(line)
                    if record["as_of"] == self.data["as_of"] and record["merchant_id"] in self.ids["book"]:
                        self.latest[record["merchant_id"]] = record
                except (KeyError, TypeError, ValueError):
                    continue

    def marked(self, cards):
        return [dict(c, mark=self.latest.get(c["merchant_id"])) for c in cards]

    def snapshot(self, scope="today"):
        with self.lock:
            if scope == "book":
                return dict(as_of=self.data["as_of"], cards=self.marked(self.queues["book"]))
            return dict(self.data, cards=self.marked(self.data["cards"]))

    def page_snapshot(self):
        with self.lock:
            return dict(as_of=self.data["as_of"], cards=self.marked(self.queues["today"]),
                        book=self.marked(self.queues["book"]))

    def submit(self, data):
        if not isinstance(data, dict):
            raise ValueError
        mid, outcome, note = data.get("merchant_id"), data.get("outcome"), data.get("note", "")
        scope = data.get("scope", "today")
        if (scope not in ("today", "book") or not isinstance(mid, str)
                or mid not in self.ids[scope] or outcome not in OUTCOMES):
            raise ValueError
        if not isinstance(note, str) or len(note) > 240:
            raise ValueError
        record = dict(merchant_id=mid, outcome=outcome, note=note.strip(), as_of=self.data["as_of"],
                      marked_at=datetime.now(timezone.utc).isoformat())
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(record) + "\n")
            self.latest[mid] = record
        synced = False
        if self.client is not None:
            try:
                synced = self.client.mark(mid, outcome, record["note"])
            except (OSError, ValueError, HTTPException):
                pass
        return dict(mark=record, synced=synced)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Keep notes and request paths out of logs.

    def send_body(self, status, body, mime="application/json", nonce=None):
        if mime == "application/json":
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        policy = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        if nonce:
            policy += f"; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'self' data:"
        self.send_header("Content-Security-Policy", policy)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") not in HOSTS:
            return self.send_body(403, {})
        url = urlsplit(self.path)
        if url.path == "/":
            nonce = secrets.token_urlsafe(24)
            page = render_page(self.server.desk.page_snapshot(), nonce)
            return self.send_body(200, page, "text/html", nonce)
        if url.path == "/api/soldouts":
            scope = parse_qs(url.query).get("scope", ["today"])[0]
            return self.send_body(200, self.server.desk.snapshot(scope))
        if self.path in ASSETS:
            name, mime = ASSETS[self.path]
            return self.send_body(200, Path(__file__).with_name(name).read_bytes(), mime)
        self.send_body(404, {})

    def do_POST(self):
        if self.path != "/api/marks":
            return self.send_body(404, {})
        host = self.headers.get("Host")
        if host not in HOSTS or self.headers.get("Origin") != f"http://{host}":
            return self.send_body(403, {})
        if self.headers.get_content_type() != "application/json":
            return self.send_body(415, {})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                return self.send_body(413, {})
            result = self.server.desk.submit(json.loads(self.rfile.read(length)))
        except (ValueError, RecursionError):
            return self.send_body(400, {"error": "Invalid outcome, merchant or note."})
        except OSError:
            return self.send_body(500, {"error": "Could not save locally."})
        self.send_body(200, result)
