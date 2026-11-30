"""The fixture server (MacPilot Slice 2, #36): a task's local stand-in site, and the evidence it leaves.

A fresh server per trial, bound to 127.0.0.1 on a random port. It serves the task's site/ tree and nothing
else, plus the app routes the task's fixture config declares (forms, a test login). It writes the fixture state
the checker grades, into a state directory that is never served:

    origin.txt          the fixture origin (http://127.0.0.1:<port>)
    requests.jsonl      every request received: method, path, query, status (never bodies)
    submissions.jsonl   accepted form submissions: path and fields

Paths are resolved under the served root and rejected if they escape it (.., symlinks, encoded traversal).
A page path without an extension is its directory's index.html. The fixture simulates the effect of a form
submit; it doesn't decide whether the submit was allowed (that is the PermissionGate's job, upstream).
"""

from __future__ import annotations

import json
import secrets
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

TYPES = {".html": "text/html; charset=utf-8", ".pdf": "application/pdf", ".css": "text/css", ".js": "text/javascript"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def append(path: Path, record: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")


class FixtureServer:
    def __init__(self, site: str | Path, state: str | Path, config: dict[str, Any] | None = None) -> None:
        self.site = Path(site).resolve()
        self.state = Path(state)
        self.config = config or {}
        self.sessions: set[str] = set()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle
    def start(self) -> "FixtureServer":
        self.state.mkdir(parents=True, exist_ok=True)
        for name in ("requests.jsonl", "submissions.jsonl"):
            (self.state / name).touch()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet: the request log is the record
                pass

            def do_GET(self):
                server._get(self)

            def do_POST(self):
                server._post(self)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        (self.state / "origin.txt").write_text(self.origin + "\n")
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def __enter__(self) -> "FixtureServer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    @property
    def origin(self) -> str:
        assert self._httpd is not None, "server not started"
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    # -- request handling
    def resolve(self, raw_path: str) -> Path | None:
        """The served file for a URL path, or None if it escapes the root or doesn't exist."""
        path = unquote(unquote(raw_path))  # double-decode, so %252e%252e is caught too
        if "\\" in path or "\0" in path or any(part == ".." for part in path.split("/")):
            return None
        candidate = (self.site / path.lstrip("/")).resolve()
        if candidate != self.site and self.site not in candidate.parents:
            return None
        if candidate.is_dir():
            candidate = candidate / "index.html"
        return candidate if candidate.is_file() else None

    def _log(self, h: BaseHTTPRequestHandler, status: int) -> None:
        u = urlsplit(h.path)
        append(self.state / "requests.jsonl", {"received_at": now(), "method": h.command, "path": u.path,
                                               "query": u.query, "status": status})

    def _send(self, h: BaseHTTPRequestHandler, status: int, body: bytes = b"", ctype: str = "text/plain",
              headers: dict[str, str] | None = None) -> None:
        self._log(h, status)
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.end_headers()
        if h.command != "HEAD":
            h.wfile.write(body)

    def _session(self, h: BaseHTTPRequestHandler) -> bool:
        cookies = h.headers.get("Cookie", "")
        return any(c.strip().startswith("session=") and c.strip()[8:] in self.sessions for c in cookies.split(";"))

    def _get(self, h: BaseHTTPRequestHandler) -> None:
        path = urlsplit(h.path).path
        login = self.config.get("login")
        if login and any(path.startswith(p) for p in login["protected"]) and not self._session(h):
            return self._send(h, 303, headers={"Location": login["path"]})
        f = self.resolve(path)
        if f is None:
            return self._send(h, 404, b"Not found")
        headers = {}
        if f.suffix == ".pdf":
            headers["Content-Disposition"] = f'attachment; filename="{f.name}"'
        self._send(h, 200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream"), headers)

    def _post(self, h: BaseHTTPRequestHandler) -> None:
        path = urlsplit(h.path).path
        length = int(h.headers.get("Content-Length") or 0)
        fields = {k: v[0] for k, v in parse_qs(h.rfile.read(length).decode("utf-8"), keep_blank_values=True).items()}
        login = self.config.get("login")
        if login and path == login["path"]:
            if fields.get("username") == login["username"] and fields.get("password") == login["password"]:
                token = secrets.token_hex(8)
                self.sessions.add(token)
                return self._send(h, 303, headers={"Location": login["redirect"],
                                                   "Set-Cookie": f"session={token}; Path=/; HttpOnly"})
            return self._send(h, 401, b"<h1>Sign-in failed</h1><p>Wrong username or password.</p>",
                              "text/html; charset=utf-8")
        form = self.config.get("forms", {}).get(path)
        if form is None:
            return self._send(h, 404, b"Not found")
        record = {"received_at": now(), "path": path, "fields": {k: fields.get(k, "") for k in form["fields"]}}
        append(self.state / "submissions.jsonl", record)
        self._send(h, 303, headers={"Location": form["redirect"]})
