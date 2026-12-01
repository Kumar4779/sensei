"""A loopback HTTP server for MCPShield's egress tests (slice 5, #64): it counts every request it receives.

    python http_counter.py --port PORT --log FILE [--redirect URL]

Each request appends one line to FILE (its method and path): the server's own count, so "received nothing" is
shown by the server, not asserted by the client. With --redirect, every request is answered 307 to URL; without,
404. Loopback only; no network.
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--log", required=True)
ap.add_argument("--redirect")
args = ap.parse_args()


class Handler(BaseHTTPRequestHandler):
    def _any(self) -> None:
        with open(args.log, "a") as f:
            f.write(f"{self.command} {self.path}\n")
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(307 if args.redirect else 404)
        if args.redirect:
            self.send_header("Location", args.redirect)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = do_DELETE = _any

    def log_message(self, *a) -> None:  # quiet
        pass


ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
