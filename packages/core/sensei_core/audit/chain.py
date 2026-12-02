"""The audit record and its writer (specs/audit-trail.md §3, decisions D1–D9; #70).

The store, <SENSEI_HOME>/audit/, owner-only (Slice 33's modes):
  store.json          the store id (random, fixed at creation), the format, and the signing key's fingerprint
  runs/<run>.jsonl    one append-only file per run: its linear hash chain (D1)
  store-chain.jsonl   one line per closed run, each linked to the line before it: the store-level chain (D1)
  checkpoints.jsonl   every signed checkpoint, in order

An entry is canonical JSON (sorted keys, no insignificant whitespace, UTF-8):
  {"v", "run", "seq", "prev", "t": {"wall", "mono", "pid"}, "type", "body"}
`prev` is the SHA-256 of the previous entry's canonical bytes (None for the genesis, seq 0), so editing, deleting
or reordering any entry breaks every link after it. The chain's order is authoritative; wall-clock and monotonic
times are recorded beside it (D8). Bodies hold identifiers, sizes, outcomes and salted commitments (D6): never
content, and never a plain digest of content. The trace's secret-shape redaction runs over every body too.

A run opens with `run.genesis` (the store id, the key's fingerprint, and the store chain's head when it opened),
and closes with a signed `run.checkpoint` (D2): the last covered seq, the head hash there, the entry count, and an
Ed25519 signature over those. A long run gets an intermediate checkpoint every CHECKPOINT_EVERY entries (D7). The
close returns the run's receipt, {run, seq, head, sig, key}: the head leaving the store.

Durability (D7): the genesis, every checkpoint, and any entry appended with durable=True (the write-ahead entries
for approval-gated and irreversible actions) are fsynced before the call returns. Other appends are buffered.

No record, no action (§3.8): an append that fails raises AuditError, and the decision point that asked treats it
as a deny. A store whose signing key is missing refuses to open a run, so no run proceeds unsignable.

Decision points don't hold a run: they call `record(...)`, which writes to the run bound to the current context
(`bound(run)`), or to the thread the MCPShield's private event loop runs on while a call is in flight
(`bound_thread`). Outside a bound run, `record` writes nothing and returns None.

`verify_run` and `verify_store_chain` are the writer's own checks, for the store's open check. They aren't the
verifier: an export (export.py) is checked by verifier.py, which shares none of this code (#73).
"""

from __future__ import annotations

import base64
import contextvars
import fcntl
import hashlib
import json
import os
import re
import secrets
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from sensei_core.audit.keys import Signer, fingerprint, verify
from sensei_core.private import private_dir, write_private
from sensei_core.trace import _redact

FORMAT = 1
CHECKPOINT_EVERY = 256  # D7
SALT_BYTES = 16
_RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class AuditError(RuntimeError):
    """The record couldn't be written, or the store failed its own check. No record, no action (§3.8)."""


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def commit(content: str | bytes, salt: bytes | None = None) -> tuple[dict[str, Any], str]:
    """A salted commitment to `content` (D6): ({"c": SHA-256(salt ‖ content), "bytes": size}, salt as hex).
    The commitment goes in the record. The salt goes beside the content, or nowhere if the content isn't kept,
    and is destroyed with it. Without the salt, nobody can test a guess against the commitment."""
    data = content.encode("utf-8") if isinstance(content, str) else content
    salt = salt if salt is not None else secrets.token_bytes(SALT_BYTES)
    return {"c": digest(salt + data), "bytes": len(data)}, salt.hex()


def opens(commitment: dict[str, Any], content: str | bytes, salt_hex: str) -> bool:
    """Does `content`, with its salt, open `commitment`? (The owner's proof of what was committed.)"""
    data = content.encode("utf-8") if isinstance(content, str) else content
    return commitment.get("c") == digest(bytes.fromhex(salt_hex) + data)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append(path: Path, data: bytes, durable: bool) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
        if durable:
            os.fsync(fd)
    finally:
        os.close(fd)


# ---- binding: which run a decision point writes to ----------------------------------------------------------

_CURRENT: contextvars.ContextVar["AuditRun | None"] = contextvars.ContextVar("sensei_audit_run", default=None)
_THREADS: dict[int, "AuditRun"] = {}
_THREADS_LOCK = threading.Lock()


def current() -> "AuditRun | None":
    run = _CURRENT.get()
    if run is not None:
        return run
    with _THREADS_LOCK:
        return _THREADS.get(threading.get_ident())


@contextmanager
def bound(run: "AuditRun | None") -> Iterator[None]:
    token = _CURRENT.set(run)
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def bound_thread(thread_ident: int | None, run: "AuditRun | None") -> Iterator[None]:
    """Bind `run` to another thread for the duration (MCPShield's event-loop thread, where its HTTP transport logs
    egress exchanges while a call is in flight)."""
    if run is None or thread_ident is None:
        yield
        return
    with _THREADS_LOCK:
        _THREADS[thread_ident] = run
    try:
        yield
    finally:
        with _THREADS_LOCK:
            if _THREADS.get(thread_ident) is run:
                del _THREADS[thread_ident]


def record(event_type: str, body: dict[str, Any], *, durable: bool = False, decision: int | None = None) -> int | None:
    """Append to the bound run, if any: its seq, or None outside a run. Raises AuditError if the append fails."""
    run = current()
    return None if run is None else run.append(event_type, body, durable=durable, decision=decision)


# ---- the store ------------------------------------------------------------------------------------------------


class AuditStore:
    def __init__(self, home: str | Path, signer: Signer | None) -> None:
        self.dir = Path(home) / "audit"
        self.runs_dir = self.dir / "runs"
        self.chain_path = self.dir / "store-chain.jsonl"
        self.checkpoints_path = self.dir / "checkpoints.jsonl"
        self.signer = signer
        self._lock = threading.Lock()
        private_dir(self.dir)
        private_dir(self.runs_dir)
        meta_path = self.dir / "store.json"
        if meta_path.is_file():
            self.meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if signer is not None and self.meta["key_fingerprint"] != signer.fingerprint:
                raise AuditError(f"the signing key ({signer.fingerprint}) isn't this store's "
                                 f"({self.meta['key_fingerprint']}); key rotation isn't supported yet")
        else:
            if signer is None:
                raise AuditError("a new audit store needs its signing key")
            self.meta = {"format": FORMAT, "store_id": uuid.uuid4().hex, "created": _now(),
                         "key_fingerprint": signer.fingerprint,
                         "public_key": base64.b64encode(signer.public_raw).decode()}
            write_private(meta_path, json.dumps(self.meta, indent=2, sort_keys=True) + "\n")
        problems = verify_store_chain(self.chain_path)
        if problems:  # §3.8: a broken store refuses new runs
            raise AuditError("the audit store's chain is broken: " + "; ".join(problems[:3]))

    @property
    def store_id(self) -> str:
        return self.meta["store_id"]

    @property
    def public_raw(self) -> bytes:
        return base64.b64decode(self.meta["public_key"])

    def chain_head(self) -> str | None:
        lines = self.chain_path.read_bytes().splitlines() if self.chain_path.is_file() else []
        return digest(lines[-1]) if lines else None

    def open_run(self, run_id: str, scope: dict[str, Any] | None = None) -> "AuditRun":
        if self.signer is None:  # §3.8: no run proceeds unsignable
            raise AuditError("the audit signing key is missing (SENSEI_KEY_SOURCE: the Keychain's "
                             "sensei-audit-signing-key, or SENSEI_AUDIT_SIGNING_KEY with SENSEI_KEY_SOURCE=env)")
        if not _RUN_ID.fullmatch(run_id):
            raise AuditError(f"not a valid run id for the record: {run_id!r}")
        return AuditRun(self, run_id, scope or {})

    def _closed(self, run: "AuditRun", checkpoint: dict[str, Any]) -> None:
        """Link the closed run into the store chain, in close order, across processes."""
        with self._lock, open(self.dir / ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            line = canonical({"v": FORMAT, "run": run.run_id, "genesis": run.genesis_hash, "seq": checkpoint["seq"],
                              "head": checkpoint["head"], "checkpoint": run.head, "prev": self.chain_head()})
            _append(self.chain_path, line + b"\n", durable=True)


class AuditRun:
    """One run's chain. Appends are serialised; the run is closed exactly once."""

    def __init__(self, store: AuditStore, run_id: str, scope: dict[str, Any]) -> None:
        self.store, self.run_id = store, run_id
        self.path = store.runs_dir / f"{run_id}.jsonl"
        if self.path.exists():
            raise AuditError(f"run {run_id!r} already has a record")
        self.seq, self.head, self._since, self.closed = -1, None, 0, False
        self.receipt: dict[str, Any] | None = None
        self._lock = threading.RLock()
        self.append("run.genesis", {"store_id": store.store_id, "key": store.signer.fingerprint,
                                    "store_prev": store.chain_head(), "scope": scope}, durable=True)
        self.genesis_hash = self.head

    def append(self, event_type: str, body: dict[str, Any], *, durable: bool = False,
               decision: int | None = None) -> int:
        with self._lock:
            if self.closed:
                raise AuditError(f"run {self.run_id!r} is closed")
            body = _redact(dict(body))
            if decision is not None:
                body["decision"] = decision  # the write-ahead entry this result answers (Threat 19)
            entry = {"v": FORMAT, "run": self.run_id, "seq": self.seq + 1, "prev": self.head,
                     "t": {"wall": _now(), "mono": time.monotonic_ns(), "pid": os.getpid()},
                     "type": event_type, "body": body}
            data = canonical(entry)
            try:
                _append(self.path, data + b"\n", durable)
            except OSError as e:
                raise AuditError(f"the audit record couldn't be written ({type(e).__name__})") from None
            self.seq, self.head = entry["seq"], digest(data)
            if event_type != "run.checkpoint":
                self._since += 1
                if self._since >= CHECKPOINT_EVERY:
                    self._checkpoint(final=False)
            return entry["seq"]

    def _checkpoint(self, *, final: bool) -> dict[str, Any]:
        statement = {"run": self.run_id, "store_id": self.store.store_id, "seq": self.seq, "head": self.head,
                     "entries": self.seq + 1, "final": final}
        sig = base64.b64encode(self.store.signer.sign(canonical(statement))).decode()
        signed = {**statement, "sig": sig, "key": self.store.signer.fingerprint}
        self._since = 0
        self.append("run.checkpoint", signed, durable=True)
        _append(self.store.checkpoints_path, canonical(signed) + b"\n", durable=True)
        return signed

    def close(self, status: str) -> dict[str, Any]:
        """Append the run's outcome and its final signed checkpoint; link it into the store chain; return the
        receipt: {run, seq, head, sig, key}."""
        with self._lock:
            if self.closed:
                return self.receipt
            self.append("run.closed", {"status": status}, durable=True)
            signed = self._checkpoint(final=True)
            self.closed = True
            self.store._closed(self, signed)
            self.receipt = {"run": self.run_id, "seq": signed["seq"], "head": signed["head"], "sig": signed["sig"],
                            "key": signed["key"]}
            return self.receipt


# ---- the writer's own checks (the independent verifier is verifier.py, and shares none of this) ------------------


def read_run(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_bytes().splitlines() if line.strip()]


def verify_run(path: str | Path, public_raw: bytes, receipt: dict[str, Any] | None = None) -> list[str]:
    """Every problem with one run's chain: canonical form, contiguous seq, prev links, one run id, a genesis
    first, every checkpoint's head and signature, closure, and (if given) the receipt. [] means it verifies."""
    problems: list[str] = []
    raw = [line for line in Path(path).read_bytes().splitlines() if line.strip()]
    if not raw:
        return ["the run's record is empty"]
    hashes: list[str] = []
    entries: list[dict[str, Any]] = []
    for n, line in enumerate(raw):
        try:
            e = json.loads(line)
        except ValueError:
            problems.append(f"line {n}: not JSON")
            return problems
        if canonical(e) != line:
            problems.append(f"line {n}: not in canonical form")
        entries.append(e)
        hashes.append(digest(line))
    run_id = entries[0].get("run")
    if entries[0].get("type") != "run.genesis" or entries[0].get("prev") is not None:
        problems.append("seq 0 isn't a genesis")
    for n, e in enumerate(entries):
        if e.get("run") != run_id:
            problems.append(f"line {n}: belongs to run {e.get('run')!r}, not {run_id!r}")
        if e.get("seq") != n:
            problems.append(f"line {n}: seq {e.get('seq')} out of order (expected {n})")
        if n and e.get("prev") != hashes[n - 1]:
            problems.append(f"line {n}: prev doesn't match the entry before it")
        if e.get("type") == "run.checkpoint":
            b = e["body"]
            statement = {k: b.get(k) for k in ("run", "store_id", "seq", "head", "entries", "final")}
            covered = b.get("seq")
            if not isinstance(covered, int) or not 0 <= covered < n or hashes[covered] != b.get("head"):
                problems.append(f"line {n}: checkpoint head doesn't match seq {covered}")
            if b.get("key") != fingerprint(public_raw) or not verify(
                    public_raw, canonical(statement), base64.b64decode(b.get("sig", ""))):
                problems.append(f"line {n}: checkpoint signature doesn't verify under the store's key")
    last = entries[-1]
    if last.get("type") != "run.checkpoint" or not last["body"].get("final"):
        problems.append("the run has no final checkpoint (unclosed)")
    elif receipt is not None:
        b = last["body"]
        if (receipt.get("run"), receipt.get("seq"), receipt.get("head"), receipt.get("sig")) != (
                run_id, b.get("seq"), b.get("head"), b.get("sig")):
            problems.append("the receipt doesn't match the run's final checkpoint")
    return problems


def verify_store_chain(path: str | Path) -> list[str]:
    p = Path(path)
    if not p.is_file():
        return []
    problems, prev = [], None
    for n, line in enumerate(l for l in p.read_bytes().splitlines() if l.strip()):
        try:
            e = json.loads(line)
        except ValueError:
            return [f"store chain line {n}: not JSON"]
        if e.get("prev") != prev:
            problems.append(f"store chain line {n}: prev doesn't match the line before it")
        prev = digest(line)
    return problems
