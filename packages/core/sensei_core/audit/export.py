"""The audit record's export (specs/audit-trail.md §3.5, D4; #73): one self-contained JSON Lines file.

    python -m sensei_core.audit export --run RUN [--run RUN ...] [-o FILE]   chosen runs
    python -m sensei_core.audit export [--from N] [--to M] [-o FILE]          a store range: store-chain positions

The file (its format is documented with the verifier, verifier.py, which checks it from the export alone):
  1. a header: format, version, store id, the store's public key and its fingerprint, the exported run ids, the
     scope (the runs asked for, or the store range), the store-chain positions included, and the export time;
  2. every entry of every exported run, in order, exactly as stored (the signed checkpoints are among them);
  3. the store-chain links joining the exported runs, exactly as stored.

An export of chosen runs includes the store-chain links from the first run's `store_prev` to the last run's own
link, so the runs' place in the store chain is checkable. A store range includes every closed run in it.

An export holds what the record holds, and nothing else: identifiers, sizes, outcomes and salted commitments. It
copies stored lines verbatim and adds only the header's public fields: no salts, no content, no private key. It
reads the store only, so it needs no signing key.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sensei_core.audit.chain import AuditError, canonical, digest
from sensei_core.audit.keys import fingerprint as key_fingerprint
from sensei_core.private import write_private

EXPORT_FORMAT = "sensei-audit-export"
EXPORT_VERSION = 1
SUFFIX = ".sensei-audit.jsonl"


def _lines(path: Path) -> list[bytes]:
    return [line for line in path.read_bytes().splitlines() if line.strip()] if path.is_file() else []


def export(home: str | Path, *, runs: list[str] | None = None, start: int | None = None,
           end: int | None = None) -> tuple[bytes, dict[str, Any]]:
    """The export's bytes and its header: chosen `runs`, or the store range `start`..`end` (inclusive)."""
    store_dir = Path(home) / "audit"
    meta_path = store_dir / "store.json"
    if not meta_path.is_file():
        raise AuditError(f"there's no audit store at {store_dir}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    public_raw = base64.b64decode(meta["public_key"])
    if key_fingerprint(public_raw) != meta["key_fingerprint"]:
        raise AuditError("the store's public key doesn't match its fingerprint")
    link_lines = _lines(store_dir / "store-chain.jsonl")
    link_objs = [json.loads(line) for line in link_lines]
    link_at = {lk["run"]: i for i, lk in enumerate(link_objs)}
    position = {digest(line): i for i, line in enumerate(link_lines)}

    if runs is not None:
        if start is not None or end is not None:
            raise AuditError("export either chosen runs or a store range, not both")
        if not runs or len(set(runs)) != len(runs):
            raise AuditError("name each run to export once")
        run_lines = {r: _run_lines(store_dir, r) for r in runs}
        firsts, lasts = [], []
        for r, lines in run_lines.items():
            store_prev = json.loads(lines[0])["body"].get("store_prev")
            if store_prev is not None and store_prev not in position:
                raise AuditError(f"run {r!r}'s store_prev isn't in the store chain")
            firsts.append(0 if store_prev is None else position[store_prev] + 1)
            if r in link_at:
                lasts.append(link_at[r])
        lo, hi = min(firsts), max(lasts, default=-1)
        scope: dict[str, Any] = {"kind": "runs"}
    else:
        if not link_lines:
            raise AuditError("the store chain is empty: no closed runs to export")
        lo = 0 if start is None else start
        hi = len(link_lines) - 1 if end is None else end
        if not 0 <= lo <= hi < len(link_lines):
            raise AuditError(f"the store range is 0..{len(link_lines) - 1}; {lo}..{hi} isn't in it")
        runs = [link_objs[i]["run"] for i in range(lo, hi + 1)]
        run_lines = {r: _run_lines(store_dir, r) for r in runs}
        scope = {"kind": "range", "from": lo, "to": hi}

    included = link_lines[lo:hi + 1] if hi >= lo else []
    header = {"format": EXPORT_FORMAT, "v": EXPORT_VERSION, "store_id": meta["store_id"],
              "public_key": meta["public_key"], "key_fingerprint": meta["key_fingerprint"], "runs": runs,
              "scope": scope, "links": {"from": lo, "to": hi} if included else None,
              "exported": datetime.now(timezone.utc).isoformat()}
    body = [canonical(header)] + [line for r in runs for line in run_lines[r]] + included
    return b"".join(line + b"\n" for line in body), header


def _run_lines(store_dir: Path, run_id: str) -> list[bytes]:
    path = store_dir / "runs" / f"{run_id}.jsonl"
    if "/" in run_id or not path.is_file():
        raise AuditError(f"there's no record for run {run_id!r}")
    lines = _lines(path)
    if not lines:
        raise AuditError(f"run {run_id!r}'s record is empty")
    return lines


def default_name(header: dict[str, Any]) -> str:
    scope, runs = header["scope"], header["runs"]
    if scope["kind"] == "range":
        stem = f"range-{scope['from']}-{scope['to']}"
    else:
        stem = runs[0] if len(runs) == 1 else f"runs-{runs[0]}-{runs[-1]}"
    return stem + SUFFIX


def write_export(home: str | Path, out: str | Path | None = None, **kw: Any) -> tuple[Path, dict[str, Any]]:
    data, header = export(home, **kw)
    path = Path(out) if out is not None else Path(default_name(header))
    write_private(path, data.decode("utf-8"))  # owner-only: sharing it is the owner's choice
    return path, header
