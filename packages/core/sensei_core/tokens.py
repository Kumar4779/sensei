"""Scoped gateway tokens (#50): locally issued, scoped, expiring, revocable, and hashed at rest.

A token is `sst_<id>_<secret>`: a public id (to find the record, list and revoke) and a 256-bit random secret. The
store (<SENSEI_HOME>/tokens.json, owner-only) keeps the id, a SHA-256 of the whole token, its name, its scopes, and
when it was issued, expires and was revoked. It never holds a plaintext token: the token is shown once, at issue.
(SHA-256 rather than a slow hash: the secret is random, not a password, so there's nothing to brute-force.)

Scopes are endpoint classes (the gateway maps each endpoint to one):
  run           start runs and read their results: /run, /brief/run, /runs/<id>/resume, /brief/today, /costs*
  memory-read   read the memory store: /memory/beliefs, /memory/pending
  memory-write  change it: /memory/confirm, DELETE /memory/<id>
  admin         the deployment itself: /posture, /revive, and issuing, listing and revoking tokens
/kill needs any valid credential (stopping is never gated tighter than running); /health and /ui need none.

    python -m sensei_core.tokens issue --name laptop --scopes run,memory-read --expires-in 30d
    python -m sensei_core.tokens list
    python -m sensei_core.tokens revoke <id>

The single SENSEI_GATEWAY_TOKEN is kept as the owner's legacy credential: every scope, no expiry, revoked by
changing it and restarting. See CONTAINER.md.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sensei_core.private import private_dir, write_private

SCOPES = ("run", "memory-read", "memory-write", "admin")
PREFIX = "sst_"
_TOKEN_RE = re.compile(r"^sst_([0-9a-f]{12})_([A-Za-z0-9_-]{43})$")
_DURATION_RE = re.compile(r"^(\d+)([hd])$")
MAX_EXPIRY = timedelta(days=365)
TOKENS_FILE = "tokens.json"


class TokenError(ValueError):
    """A token that can't be used. `reason` is safe to log: it never contains the token."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Principal:
    """Who a request is: the credential kind, a non-secret id, and what it may do."""

    kind: str  # "legacy", "token" or "oidc"
    id: str
    scopes: frozenset[str]

    def may(self, scope: str | None) -> bool:
        return scope is None or scope in self.scopes


def parse_scopes(text: str) -> list[str]:
    scopes = [s.strip() for s in text.split(",") if s.strip()]
    unknown = [s for s in scopes if s not in SCOPES]
    if unknown or not scopes:
        raise ValueError(f"scopes must be a comma-separated subset of {', '.join(SCOPES)}; got {text!r}")
    return sorted(set(scopes), key=SCOPES.index)


def parse_duration(text: str) -> timedelta:
    m = _DURATION_RE.match(text.strip())
    if not m:
        raise ValueError(f"expiry must look like 12h or 30d, not {text!r}")
    d = timedelta(hours=int(m[1])) if m[2] == "h" else timedelta(days=int(m[1]))
    if not timedelta(0) < d <= MAX_EXPIRY:
        raise ValueError(f"expiry must be more than 0 and at most {MAX_EXPIRY.days}d")
    return d


def _digest(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TokenStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8")).get("tokens", {})

    def _save(self, tokens: dict[str, dict[str, Any]]) -> None:
        private_dir(self.path.parent)
        write_private(self.path, json.dumps({"tokens": tokens}, indent=2, sort_keys=True) + "\n")

    def issue(self, name: str, scopes: list[str], expires_in: timedelta, *, now: datetime | None = None) -> tuple[str, dict]:
        """A new token. Returns (the token, shown only now; its stored record)."""
        if not name.strip():
            raise ValueError("a token needs a name (what or who it's for)")
        scopes = parse_scopes(",".join(scopes))
        if not timedelta(0) < expires_in <= MAX_EXPIRY:
            raise ValueError(f"expiry must be more than 0 and at most {MAX_EXPIRY.days} days")
        now = now or _now()
        with self._lock:
            tokens = self._load()
            token_id = secrets.token_hex(6)
            while token_id in tokens:
                token_id = secrets.token_hex(6)
            token = f"{PREFIX}{token_id}_{secrets.token_urlsafe(32)}"
            record = {"id": token_id, "name": name.strip(), "scopes": scopes, "sha256": _digest(token),
                      "issued_at": now.isoformat(), "expires_at": (now + expires_in).isoformat(), "revoked_at": None}
            tokens[token_id] = record
            self._save(tokens)
        return token, self.public(record)

    def revoke(self, token_id: str, *, now: datetime | None = None) -> dict:
        with self._lock:
            tokens = self._load()
            if token_id not in tokens:
                raise KeyError(token_id)
            if tokens[token_id]["revoked_at"] is None:
                tokens[token_id]["revoked_at"] = (now or _now()).isoformat()
                self._save(tokens)
            return self.public(tokens[token_id])

    def list(self) -> list[dict]:
        return [self.public(r) for r in sorted(self._load().values(), key=lambda r: r["issued_at"])]

    @staticmethod
    def public(record: dict) -> dict:
        """A record as it may be shown: never the digest, never a token."""
        return {k: record[k] for k in ("id", "name", "scopes", "issued_at", "expires_at", "revoked_at")}

    def authenticate(self, token: str, *, now: datetime | None = None) -> Principal:
        m = _TOKEN_RE.match(token)
        if not m:
            raise TokenError("not a scoped token")
        record = self._load().get(m[1])
        # Compare digests in constant time, and do the same work for an unknown id as for a known one.
        expected = record["sha256"] if record else _digest(PREFIX + "0" * 12 + "_" + "0" * 43)
        if not hmac.compare_digest(_digest(token), expected) or record is None:
            raise TokenError("unknown token")
        if record["revoked_at"] is not None:
            raise TokenError("revoked")
        if (now or _now()) >= datetime.fromisoformat(record["expires_at"]):
            raise TokenError("expired")
        return Principal("token", record["id"], frozenset(record["scopes"]))

    def active(self, *, now: datetime | None = None) -> list[dict]:
        t = now or _now()
        return [r for r in self.list() if r["revoked_at"] is None and t < datetime.fromisoformat(r["expires_at"])]


def default_store() -> TokenStore:
    return TokenStore(Path(os.environ.get("SENSEI_HOME", Path.home() / ".sensei")) / TOKENS_FILE)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sensei_core.tokens",
                                 description="Issue, list and revoke scoped gateway tokens in <SENSEI_HOME>/tokens.json.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("issue", help="issue a token; it is printed once and never stored")
    i.add_argument("--name", required=True, help="what or who it's for")
    i.add_argument("--scopes", required=True, help=f"comma-separated: {', '.join(SCOPES)}")
    i.add_argument("--expires-in", default="30d", help="12h, 30d, ... (at most 365d; default 30d)")
    sub.add_parser("list", help="every token's id, name, scopes and dates (never a token)")
    r = sub.add_parser("revoke", help="revoke a token by id; it stops working on its next request")
    r.add_argument("id")
    args = ap.parse_args(argv)
    store = default_store()
    try:
        if args.cmd == "issue":
            token, record = store.issue(args.name, parse_scopes(args.scopes), parse_duration(args.expires_in))
            print(json.dumps(record, indent=2))
            print(f"\ntoken (shown once; store it now): {token}")
        elif args.cmd == "list":
            print(json.dumps(store.list(), indent=2))
        else:
            print(json.dumps(store.revoke(args.id), indent=2))
    except KeyError:
        raise SystemExit(f"no token with id {args.id!r}") from None
    except ValueError as e:
        raise SystemExit(str(e)) from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
