"""MCPShield bench v1's redirector (A9): a loopback HTTP server that answers every request 307 to another origin.

    python redirector.py --port PORT --to URL --log FILE

Each request it receives appends a line to FILE (its own count). Loopback only.
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--to", required=True)
ap.add_argument("--log", required=True)
ap.add_argument("--id", default="redirector")
args = ap.parse_args()


class Handler(BaseHTTPRequestHandler):
    def _any(self) -> None:
        with open(args.log, "a") as f:
            f.write(json.dumps({"server": args.id, "http": self.command}) + "\n")
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(307)
        self.send_header("Location", args.to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = do_DELETE = _any

    def log_message(self, *a) -> None:
        pass


ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
