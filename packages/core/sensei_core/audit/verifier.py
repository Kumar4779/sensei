"""The Audit Trail's independent verifier (specs/audit-trail.md §3.6; #73).

    python -m sensei_core.audit verify EXPORT [--key-fingerprint F] [--receipt R ...] [--json]
    python verifier.py EXPORT [...]          the same, as a single file, without Sensei installed

It reads only the export (§3.5, D4): it never opens an audit store, never reads the writer's files, and imports
nothing from Sensei. This file depends on the standard library and the `cryptography` package (Ed25519) only, so
it can be copied out and run by anyone holding an export. It re-derives every rule it checks from the export
format itself; the only things it has in common with the writer are the primitives the format names: canonical
JSON (sorted keys, no insignificant whitespace, UTF-8, as Python's json module writes it), SHA-256 and Ed25519.

The export: one UTF-8 JSON Lines file, every line canonical JSON.
  line 1           the header: {"format": "sensei-audit-export", "v": 1, "store_id", "public_key" (raw Ed25519,
                   base64), "key_fingerprint" ("sha256:" + hex SHA-256 of the raw key), "runs" (the exported run
                   ids, in order), "scope" ({"kind": "runs"}, or {"kind": "range", "from", "to"}: store-chain
                   positions), "links" (the store-chain positions included, {"from", "to"}, or null), "exported"}
  then             every exported run's entries, run after run, each exactly as stored:
                   {"v", "run", "seq", "prev", "t": {"wall", "mono", "pid"}, "type", "body"}
                   (the signed checkpoints are the runs' own `run.checkpoint` entries)
  then             the store-chain links joining them, exactly as stored:
                   {"v", "run", "genesis", "seq", "head", "checkpoint", "prev"}

What it checks (§3.6), reporting every failure with its check, run, seq and line, never just the first:
  format       the header, record shapes, format versions and entry types (an unknown one is never ignored)
  canonical    every line re-serialises to exactly its own bytes
  key          the header's fingerprint is its key's, and equals the pinned fingerprint when one is given
  chain        seq contiguous from 0, every prev the hash of the entry before, every checkpoint's head
  binding      every entry belongs to its run's genesis; the genesis names the header's store and key
  signature    every checkpoint's Ed25519 signature verifies under the header's key
  closure      every run ends in a final checkpoint covering its last entry, or is unclosed: "incomplete:
               crashed" when its last entry is a write-ahead with no result, "unclosed: truncated" otherwise
  pairing      every result names an earlier decision of the right type; every write-ahead has its result
  time         the monotonic clock never decreases within a pid; the wall clock never steps back over 60 s
  store-chain  the links chain to each other, each matches its run, each genesis's store_prev is a link before
               the run's own position in the export, and a link for a run the export lists has that run's entries
  range        the header's run list and stated range match what the export holds
  receipt      each receipt the owner supplies matches its run's final checkpoint (run, seq, head, signature and
               key), and the seq and head recomputed from the entries themselves. This is the check that catches
               a rewrite by someone holding the signing key.

Its verdict: VALID (exit 0) only when every check passes; INCOMPLETE (exit 3) when nothing failed but a run
crashed; INVALID (exit 1) otherwise. It never repairs, never skips.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

EXPORT_FORMAT = "sensei-audit-export"
VERSION = 1
WALL_TOLERANCE_S = 60  # D8
HEADER_KEYS = frozenset({"format", "v", "store_id", "public_key", "key_fingerprint", "runs", "scope", "links",
                         "exported"})
ENTRY_KEYS = frozenset({"v", "run", "seq", "prev", "t", "type", "body"})
LINK_KEYS = frozenset({"v", "run", "genesis", "seq", "head", "checkpoint", "prev"})
CHECKPOINT_KEYS = frozenset({"run", "store_id", "seq", "head", "entries", "final", "sig", "key"})
RECEIPT_KEYS = ("run", "seq", "head", "sig", "key")
KNOWN_TYPES = frozenset({
    "run.genesis", "run.checkpoint", "run.closed",
    "permission.decision",
    "mcp.decision", "mcp.call", "mcp.result", "mcp.taint", "mcp.server_request_refused",
    "approval.request", "approval.answer",
    "egress.blocked", "egress.unlisted", "egress.exchange", "egress.transfer", "egress.call",
    "model.call", "model.result",
    "spend.charge", "spend.halt",
    "memory.write", "memory.propose", "memory.update", "memory.confirm", "memory.rollback", "memory.delete",
})
RESULT_OF = {"model.result": "model.call", "spend.charge": "model.call", "mcp.result": "mcp.call",
             "approval.answer": "approval.request"}  # a result entry names the decision it answers
ANSWERED_BY = {"model.call": "model.result", "mcp.call": "mcp.result", "approval.request": "approval.answer"}

VALID, INVALID, INCOMPLETE = "VALID", "INVALID", "INCOMPLETE"
EXIT = {VALID: 0, INVALID: 1, INCOMPLETE: 3}


@dataclass(frozen=True)
class Failure:
    """One failed check: which check, where (run, seq, export line: 1-based), and why."""
    check: str
    why: str
    run: str | None = None
    seq: int | None = None
    line: int | None = None

    def __str__(self) -> str:
        where = ", ".join(p for p in (f"run {self.run}" if self.run is not None else "",
                                      f"seq {self.seq}" if self.seq is not None else "",
                                      f"line {self.line}" if self.line is not None else "") if p)
        return f"[{self.check}] {where + ': ' if where else ''}{self.why}"


@dataclass
class Report:
    status: str
    failures: list[Failure]
    runs: dict[str, str]  # run id -> "closed", "incomplete: crashed" or "unclosed: truncated"
    fingerprint: str | None
    pinned: bool
    store_id: str | None
    notes: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return EXIT[self.status]

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "failures": [asdict(f) for f in self.failures], "runs": self.runs,
                "key_fingerprint": self.fingerprint, "pinned": self.pinned, "store_id": self.store_id,
                "notes": self.notes}

    def render(self) -> str:
        out = [self.status if not self.failures else f"{INVALID}: {len(self.failures)} failed check"
               + ("s" if len(self.failures) != 1 else "")]
        out += [f"  {f}" for f in self.failures]
        if self.fingerprint is not None:
            out.append(f"key {self.fingerprint}: " + ("pinned, and it matches" if self.pinned else
                       "unpinned; compare it with the fingerprint you hold (--key-fingerprint)"))
        out += [f"run {r}: {state}" for r, state in self.runs.items()]
        out += [f"note: {n}" for n in self.notes]
        return "\n".join(out)


# ---- the primitives the format names ------------------------------------------------------------------------


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("a key appears twice")
    return dict(pairs)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} isn't JSON")


def _parse(line: bytes) -> Any:
    return json.loads(line.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)


def _ed25519_verifies(public_raw: bytes, message: bytes, sig_b64: Any) -> bool:
    try:
        sig = base64.b64decode(sig_b64, validate=True) if isinstance(sig_b64, str) else b""
        Ed25519PublicKey.from_public_bytes(public_raw).verify(sig, message)
        return True
    except (InvalidSignature, ValueError, binascii.Error):
        return False


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


# ---- the verifier --------------------------------------------------------------------------------------------


@dataclass
class _Line:
    n: int  # 1-based line number in the export
    raw: bytes
    obj: dict[str, Any]

    @property
    def hash(self) -> str:
        return sha256(self.raw)


def verify(data: bytes, *, key_fingerprint: str | None = None,
           receipts: Iterable[dict[str, Any]] = ()) -> Report:
    """Check an export, from its bytes alone. Every failure is collected; nothing is repaired or skipped."""
    fails: list[Failure] = []
    notes: list[str] = []

    def fail(check: str, why: str, run: str | None = None, seq: int | None = None, line: int | None = None) -> None:
        fails.append(Failure(check, why, run, seq, line))

    # -- lines, parsing, canonical form
    if not data.endswith(b"\n"):
        fail("format", "the export doesn't end with a newline: it was cut off mid-line, or isn't an export")
    raw_lines = data.split(b"\n")
    if raw_lines and raw_lines[-1] == b"":
        raw_lines.pop()
    lines: list[_Line] = []
    for n, raw in enumerate(raw_lines, start=1):
        try:
            obj = _parse(raw)
        except (UnicodeDecodeError, ValueError) as e:
            fail("format", f"not a JSON line ({e})", line=n)
            continue
        if not isinstance(obj, dict):
            fail("format", "not a JSON object", line=n)
            continue
        if canonical(obj) != raw:
            fail("canonical", "the line isn't in canonical form (it doesn't re-serialise to its own bytes)", line=n)
        lines.append(_Line(n, raw, obj))
    if not lines or lines[0].n != 1:
        fail("format", "the export has no header", line=1)
        return _report(fails, {}, None, False, None, notes)

    # -- the header and its key
    header, body_lines = lines[0].obj, lines[1:]
    public_raw: bytes | None = None
    fingerprint = header.get("key_fingerprint") if isinstance(header.get("key_fingerprint"), str) else None
    store_id = header.get("store_id") if isinstance(header.get("store_id"), str) else None
    if set(header) != HEADER_KEYS:
        fail("format", f"the header's fields aren't the export format's (unexpected: "
                       f"{sorted(set(header) - HEADER_KEYS)}, missing: {sorted(HEADER_KEYS - set(header))})", line=1)
    if header.get("format") != EXPORT_FORMAT:
        fail("format", f"not a Sensei audit export (format {header.get('format')!r})", line=1)
    if header.get("v") != VERSION:
        fail("format", f"unknown export format version {header.get('v')!r} (this verifier knows {VERSION})", line=1)
    try:
        public_raw = base64.b64decode(header.get("public_key"), validate=True)
        if len(public_raw) != 32:
            raise ValueError("not 32 bytes")
        Ed25519PublicKey.from_public_bytes(public_raw)
    except (TypeError, ValueError, binascii.Error):
        public_raw = None
        fail("key", "the header's public key isn't a raw Ed25519 key in base64", line=1)
    if public_raw is not None and sha256(public_raw) != fingerprint:
        fail("key", f"the header's fingerprint {fingerprint} isn't its public key's ({sha256(public_raw)})", line=1)
    pinned = key_fingerprint is not None
    if pinned:
        found = sha256(public_raw) if public_raw is not None else fingerprint
        if found != key_fingerprint:
            fail("key", f"the export's key is {found}, not the pinned {key_fingerprint}", line=1)
    if public_raw is not None:
        fingerprint = sha256(public_raw)  # report what the key is, whatever the header claims

    # -- records: entries first, then store-chain links
    entries: list[_Line] = []
    links: list[_Line] = []
    for ln in body_lines:
        keys = set(ln.obj)
        if keys == ENTRY_KEYS:
            if links:
                fail("format", "an entry after the store-chain links (entries come first)", line=ln.n)
            entries.append(ln)
        elif keys == LINK_KEYS:
            links.append(ln)
        else:
            fail("format", f"neither an entry nor a store-chain link (fields {sorted(keys)})", line=ln.n)

    # -- runs: each section starts at a genesis
    sections: list[tuple[str, list[_Line]]] = []
    for ln in entries:
        e = ln.obj
        if e.get("type") == "run.genesis":
            run_id = e.get("run")
            if not isinstance(run_id, str):
                fail("binding", "a genesis without a run id", line=ln.n)
                run_id = f"<line {ln.n}>"
            if any(r == run_id for r, _ in sections):
                fail("binding", "a second genesis for a run already in the export", run=run_id, line=ln.n)
            sections.append((run_id, [ln]))
        elif not sections:
            fail("binding", "an entry before any run's genesis", run=e.get("run"), seq=e.get("seq"), line=ln.n)
        else:
            sections[-1][1].append(ln)

    run_states: dict[str, str] = {}
    finals: dict[str, _Line] = {}  # run -> its final checkpoint entry
    covered: dict[str, tuple[int, str]] = {}  # run -> (position, hash) of the entry its final checkpoint covers
    geneses: dict[str, _Line] = {}
    for run_id, section in sections:
        state, final = _check_run(run_id, section, header, public_raw, fingerprint, fail)
        run_states[run_id] = state
        geneses.setdefault(run_id, section[0])
        if final is not None:
            finals[run_id] = final
            at = next(i for i, ln in enumerate(section) if ln is final) - 1
            covered[run_id] = (at, section[at].hash)

    # -- the store chain
    listed_runs = header.get("runs")
    claimed = set(r for r in listed_runs if isinstance(r, str)) if isinstance(listed_runs, list) else set()
    link_index: dict[str, int] = {}
    for i, ln in enumerate(links):
        lk = ln.obj
        run_id = lk.get("run")
        if lk.get("v") != VERSION:
            fail("format", f"unknown store-chain link version {lk.get('v')!r}", run=run_id, line=ln.n)
        if i and lk.get("prev") != links[i - 1].hash:
            fail("store-chain", "the link's prev isn't the hash of the link before it (a run was removed, "
                                "inserted or reordered)", run=run_id, line=ln.n)
        if run_id in link_index:
            fail("store-chain", "a run linked into the store chain twice", run=run_id, line=ln.n)
        link_index.setdefault(run_id, i)
        if run_id not in geneses:
            if run_id in claimed:  # #77 (T10): a run the export says it holds, linked here, with no entries
                fail("store-chain", "the store chain links a run the export lists, but its entries aren't in the "
                                    "export (removed or substituted)", run=run_id, line=ln.n)
            continue  # a link joining the exported runs, for a run not in this export
        g, f = geneses[run_id], finals.get(run_id)
        if lk.get("genesis") != g.hash:
            fail("store-chain", "the link's genesis isn't this run's genesis", run=run_id, line=ln.n)
        if f is None:
            fail("store-chain", "the store chain links a run that has no final checkpoint", run=run_id, line=ln.n)
        elif (lk.get("seq"), lk.get("head"), lk.get("checkpoint")) != (f.obj["body"].get("seq"),
                                                                        f.obj["body"].get("head"), f.hash):
            fail("store-chain", "the link doesn't match the run's final checkpoint", run=run_id, line=ln.n)
    link_hashes = [ln.hash for ln in links]
    boundary = links[0].obj.get("prev") if links else None
    # Each run section is checked at its own position in the export (#77, T10): the k-th section stands where the
    # header's k-th run is linked, so a run's file put in another run's place is compared with the links before
    # that place, not before its own run's link elsewhere.
    positional = isinstance(listed_runs, list) and len(listed_runs) == len(sections)
    for k, (run_id, section) in enumerate(sections):
        g = section[0]
        store_prev = g.obj.get("body", {}).get("store_prev") if isinstance(g.obj.get("body"), dict) else None
        if run_id in finals and run_id not in link_index and k == next(
                j for j, (r, _) in enumerate(sections) if r == run_id):
            fail("store-chain", "a closed run with no store-chain link in the export", run=run_id, line=g.n)
        if not links:
            notes.append(f"run {run_id}'s store_prev ({store_prev}) can't be checked: the export holds no "
                         "store-chain links")
            continue
        here = listed_runs[k] if positional and isinstance(listed_runs[k], str) else run_id
        before = link_index.get(here, len(links))  # an unclosed run opened after every link it could follow
        if store_prev != boundary and store_prev not in link_hashes[:before]:
            fail("store-chain", "the genesis's store_prev isn't a store-chain link before this run's position"
                 + (f" (the place of run {here})" if here != run_id else ""), run=run_id, seq=0, line=g.n)

    # -- what the header says the export holds
    listed = header.get("runs")
    if listed != [r for r, _ in sections]:
        fail("range", f"the header lists runs {listed!r}, but the export holds {[r for r, _ in sections]!r}", line=1)
    span = header.get("links")
    if span is None:
        if links:
            fail("range", "the header states no store-chain links, but the export holds some", line=1)
    elif not (isinstance(span, dict) and _is_int(span.get("from")) and _is_int(span.get("to"))):
        fail("format", "the header's link span isn't {from, to}", line=1)
    elif span["to"] - span["from"] + 1 != len(links):
        fail("range", f"the header states store-chain links {span['from']}..{span['to']} "
                      f"({span['to'] - span['from'] + 1}), but the export holds {len(links)}", line=1)
    scope = header.get("scope")
    if isinstance(scope, dict) and scope.get("kind") == "range":
        if scope != {"kind": "range", "from": scope.get("from"), "to": scope.get("to")} or span is None \
                or (span.get("from"), span.get("to")) != (scope.get("from"), scope.get("to")):
            fail("range", "the header's range and its link span disagree", line=1)
        for ln in links:  # a range export holds every run in its range
            if ln.obj.get("run") not in geneses:
                fail("range", "the run is in the export's stated range, but its entries aren't in the export",
                     run=ln.obj.get("run"), line=ln.n)
    elif scope != {"kind": "runs"}:
        fail("format", f"unknown export scope {scope!r}", line=1)

    # -- receipts (the owner's copy of each run's head)
    for receipt in receipts:
        _check_receipt(receipt, finals, covered, run_states, fail)

    return _report(fails, run_states, fingerprint, pinned, store_id, notes)


def _check_run(run_id: str, section: list[_Line], header: dict[str, Any], public_raw: bytes | None,
               fingerprint: str | None, fail) -> tuple[str, _Line | None]:
    """One run's chain, binding, checkpoints, pairing, time and closure. Returns its state and final checkpoint."""
    hashes = [ln.hash for ln in section]
    by_seq: dict[int, _Line] = {}
    answered: set[int] = set()
    mono: dict[Any, int] = {}
    latest_wall: datetime | None = None
    final: _Line | None = None
    for i, ln in enumerate(section):
        e, n = ln.obj, ln.n
        seq, etype, body = e.get("seq"), e.get("type"), e.get("body")
        if e.get("v") != VERSION:
            fail("format", f"unknown entry format version {e.get('v')!r}", run=run_id, seq=seq, line=n)
        if etype not in KNOWN_TYPES:
            fail("format", f"unknown entry type {etype!r}: never ignored", run=run_id, seq=seq, line=n)
        if not isinstance(body, dict):
            fail("format", "the entry's body isn't an object", run=run_id, seq=seq, line=n)
            body = {}
        if e.get("run") != run_id:
            fail("binding", f"the entry belongs to run {e.get('run')!r}, not this run's genesis ({run_id!r})",
                 run=run_id, seq=seq, line=n)
        if seq != i:
            fail("chain", f"seq {seq!r} where {i} was expected (an entry was removed, inserted or reordered)",
                 run=run_id, seq=seq, line=n)
        expected_prev = None if i == 0 else hashes[i - 1]
        if e.get("prev") != expected_prev:
            fail("chain", "prev isn't the hash of the entry before it" + (
                f" (line {section[i - 1].n}): that entry or this one was changed, removed or moved" if i else
                ": a genesis has no prev"), run=run_id, seq=seq, line=n)
        if final is not None:
            fail("closure", "an entry after the run's final checkpoint", run=run_id, seq=seq, line=n)
        if _is_int(seq):
            by_seq.setdefault(seq, ln)

        # time (D8)
        t = e.get("t")
        if not (isinstance(t, dict) and set(t) == {"wall", "mono", "pid"} and _is_int(t.get("mono"))):
            fail("format", "the entry's time isn't {wall, mono, pid}", run=run_id, seq=seq, line=n)
        else:
            pid = t["pid"]
            if pid in mono and t["mono"] < mono[pid]:
                fail("time", f"the monotonic clock went backwards within pid {pid}", run=run_id, seq=seq, line=n)
            mono[pid] = max(t["mono"], mono.get(pid, t["mono"]))
            try:
                wall = datetime.fromisoformat(t["wall"])
                if latest_wall is not None and (latest_wall - wall).total_seconds() > WALL_TOLERANCE_S:
                    fail("time", f"the wall clock stepped back {(latest_wall - wall).total_seconds():.0f} s "
                                 f"(tolerance {WALL_TOLERANCE_S} s)", run=run_id, seq=seq, line=n)
                latest_wall = wall if latest_wall is None else max(latest_wall, wall)
            except (TypeError, ValueError):
                fail("format", "the entry's wall time isn't ISO-8601", run=run_id, seq=seq, line=n)

        if etype == "run.genesis":
            if i != 0:
                fail("binding", "a genesis inside a run", run=run_id, seq=seq, line=n)
            if body.get("store_id") != header.get("store_id"):
                fail("binding", "the genesis names another store", run=run_id, seq=seq, line=n)
            if body.get("key") != fingerprint:
                fail("binding", "the genesis names another signing key", run=run_id, seq=seq, line=n)
        elif i == 0:
            fail("binding", "the run doesn't start with its genesis", run=run_id, seq=seq, line=n)

        if etype == "run.checkpoint":
            if set(body) != CHECKPOINT_KEYS:
                fail("format", "the checkpoint's fields aren't a checkpoint's", run=run_id, seq=seq, line=n)
            covered = body.get("seq")
            if not (_is_int(covered) and 0 <= covered < i and hashes[covered] == body.get("head")):
                fail("chain", f"the checkpoint's head isn't the hash of entry {covered!r}", run=run_id, seq=seq,
                     line=n)
            if _is_int(covered) and body.get("entries") != covered + 1:
                fail("chain", "the checkpoint's entry count doesn't match its seq", run=run_id, seq=seq, line=n)
            if body.get("run") != run_id or body.get("store_id") != header.get("store_id"):
                fail("binding", "the checkpoint names another run or store", run=run_id, seq=seq, line=n)
            statement = {k: body.get(k) for k in ("run", "store_id", "seq", "head", "entries", "final")}
            if body.get("key") != fingerprint:
                fail("signature", f"the checkpoint was signed by {body.get('key')}, not the export's key",
                     run=run_id, seq=seq, line=n)
            if public_raw is None or not _ed25519_verifies(public_raw, canonical(statement), body.get("sig")):
                fail("signature", "the checkpoint's signature doesn't verify under the export's key",
                     run=run_id, seq=seq, line=n)
            if body.get("final") is True:
                final = ln
                if covered != i - 1:
                    fail("closure", "the final checkpoint doesn't cover the entry before it", run=run_id, seq=seq,
                         line=n)

        if etype in RESULT_OF:
            d = body.get("decision")
            target = by_seq.get(d) if _is_int(d) and d < i else None
            if target is None:
                fail("pairing", f"the {etype} names decision {d!r}, which isn't an earlier entry of this run",
                     run=run_id, seq=seq, line=n)
            elif target.obj.get("type") != RESULT_OF[etype]:
                fail("pairing", f"the {etype} names seq {d}, a {target.obj.get('type')}, not a {RESULT_OF[etype]}",
                     run=run_id, seq=seq, line=n)
            elif ANSWERED_BY[RESULT_OF[etype]] == etype:
                answered.add(d)

    # closure and dangling write-aheads
    last = section[-1].obj
    crashed = False
    if final is None:
        crashed = last.get("type") in ANSWERED_BY and last.get("seq") not in answered
        state = "incomplete: crashed" if crashed else "unclosed: truncated"
        if not crashed:
            fail("closure", "the run has no final checkpoint (unclosed: truncated)", run=run_id,
                 seq=last.get("seq"), line=section[-1].n)
    else:
        state = "closed"
    for i, ln in enumerate(section):
        e = ln.obj
        if e.get("type") in ANSWERED_BY and e.get("seq") not in answered and not (crashed and i == len(section) - 1):
            fail("pairing", f"the {e.get('type')} has no {ANSWERED_BY[e.get('type')]}", run=run_id, seq=e.get("seq"),
                 line=ln.n)
    return state, final


def _check_receipt(receipt: Any, finals: dict[str, _Line], covered: dict[str, tuple[int, str]],
                   states: dict[str, str], fail) -> None:
    if not isinstance(receipt, dict) or not all(k in receipt for k in RECEIPT_KEYS):
        fail("receipt", f"not a receipt (it needs {', '.join(RECEIPT_KEYS)})")
        return
    run_id = receipt["run"]
    if run_id not in states:
        fail("receipt", "the receipt's run isn't in the export", run=run_id)
        return
    f = finals.get(run_id)
    if f is None:
        fail("receipt", f"the run is {states[run_id]}: there's no final checkpoint for its receipt to match",
             run=run_id)
        return
    body = f.obj["body"]
    differs = [k for k in RECEIPT_KEYS if k != "run" and receipt[k] != body.get(k)]
    if differs:
        fail("receipt", f"the receipt doesn't match the run's final checkpoint ({', '.join(differs)} differ"
                        f"{'s' if len(differs) == 1 else ''}): the run was rewritten or truncated after it closed",
             run=run_id, seq=body.get("seq"), line=f.n)
    # The checkpoint states a seq and head; the entries themselves give them too. A receipt is checked against both,
    # so a rewrite that leaves the checkpoint as it was (delete, renumber, rehash) still can't match it (#77, T5).
    # Reported only when the stated seq and head matched: otherwise the failure above already says so.
    at, head = covered[run_id]
    recomputed = [k for k, mine in (("seq", at), ("head", head)) if receipt[k] != mine]
    if recomputed and not {"seq", "head"} & set(differs):
        fail("receipt", f"the receipt doesn't match the run as its entries stand ({' and '.join(recomputed)} "
                        f"recomputed from the entries: seq {at}, head {head}): the run was rewritten after it closed",
             run=run_id, seq=at, line=f.n)


def _report(fails: list[Failure], runs: dict[str, str], fingerprint: str | None, pinned: bool,
            store_id: str | None, notes: list[str]) -> Report:
    status = INVALID if fails else INCOMPLETE if any(s != "closed" for s in runs.values()) else VALID
    return Report(status, fails, runs, fingerprint, pinned and not any(f.check == "key" for f in fails),
                  store_id, notes)


# ---- the command line -----------------------------------------------------------------------------------------


def load_receipts(arg: str) -> list[dict[str, Any]]:
    """A receipt: inline JSON, or a file holding one receipt, a list of them, or a run record (its
    "audit_receipt")."""
    text = arg if arg.lstrip().startswith(("{", "[")) else Path(arg).read_text(encoding="utf-8")
    value = json.loads(text)
    if isinstance(value, dict) and "audit_receipt" in value:
        value = value["audit_receipt"]
    return value if isinstance(value, list) else [value]


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("export", help="the export (.sensei-audit.jsonl)")
    ap.add_argument("--key-fingerprint", help="the store key's fingerprint you hold (sha256:...)")
    ap.add_argument("--receipt", action="append", default=[], metavar="R",
                    help="a run's receipt: inline JSON, or a file (a receipt, a list, or a run record); repeatable")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")


def run(args: argparse.Namespace) -> int:
    try:
        data = Path(args.export).read_bytes()
        receipts = [r for arg in args.receipt for r in load_receipts(arg)]
    except (OSError, ValueError) as e:
        print(f"can't read the input: {e}", file=sys.stderr)
        return 2
    report = verify(data, key_fingerprint=args.key_fingerprint, receipts=receipts)
    print(json.dumps(report.as_dict(), indent=2) if args.json else report.render())
    return report.exit_code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="verifier.py", description="Verify a Sensei audit export, offline.")
    add_arguments(ap)
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
