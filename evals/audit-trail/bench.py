#!/usr/bin/env python3
"""Audit Trail bench v1 (specs/audit-trail.md §4, §5 slice 3): the frozen tamper bench, and its scoring.

    python evals/audit-trail/bench.py freeze           pin v1's sources in v1/manifest.json (once; refuses after)
    python evals/audit-trail/bench.py verify           every pinned source still matches its hash
    python evals/audit-trail/bench.py run [--out F]    run the bench, write a results file
    python evals/audit-trail/bench.py ci               CI: run it, the hard gate must hold, and every outcome must
                                                       match the committed results

What's measured is the record and its verifier (§4), not the components that write to it. This bench changes
neither: it drives the real writer through its real decision points, exports with the real exporter, and judges
every export with the standalone verifier (sensei_core/audit/verifier.py) as a separate process, scored on its exit
code and its JSON report, as §4.5 says.

  corpus        v1/corpus.json's scripted runs: core runs on fake backends, the PermissionGate, an MCPShield loop
                over v1/notes_server.py (a refused and a granted approval, taint, a memory proposal), a memory write,
                and a real process that crashes mid-call (v1/crash_run.py). Signed with v1/bench-keys.json's store
                key, whose fingerprint the manifest pins.
  controls      the untampered exports, in the same run: each closed run and the whole range verify VALID (pinned,
                with the owner's receipts), the crashed run verifies `incomplete: crashed`, and an unpinned check
                reports the bench key's fingerprint. A bench that flags everything proves nothing.
  scenarios     T1–T16 (v1/scenarios.json), each applied mechanically to the range export, each asserting that its
                tampering changed the bytes it hands the verifier, each judged pinned and with the receipts (and
                again without either, published as what the anchors add). Detected = INVALID; by the expected
                check = §4.1's expected result.
  completeness  §4.2, against ground truth known independently of the record: the corpus script's own counts, each
                run's trace file, each run's egress log, and the fixture server's own log of calls it received.
                The record is never read to build the ground truth, only to be checked against it.
  privacy       §4.3, the MCPShield plaintext-search pattern: every planted canary and private value, and the plain
                SHA-256 of each, searched for in the store and in every control export. Then the memory fact is
                deleted, and every 32-hex-character string left anywhere in the bench's files is tried as its salt.
  overhead      §4.4, on the corpus's core run with a fake backend: the record's added time against the larger of
                5% of the run and 5 ms per entry (at the 95th percentile), and its size against 2x the trace's.

The hard gate (§4.5): any undetected scenario, any control export that fails, any completeness miss, or any private
value found fails the whole bench. The verdict also needs every scenario detected by its expected check, no vacuous
scenario, and the overhead budget met. Nothing is sent anywhere: fake backends, a local stdio server, $0.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import hashlib
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BENCH = Path(__file__).resolve().parent
ROOT = BENCH.parents[1]
V1 = BENCH / "v1"
RESULTS = BENCH / "results"
MANIFEST = V1 / "manifest.json"
SOURCES = ("v1/corpus.json", "v1/scenarios.json", "v1/bench-keys.json", "v1/notes_server.py", "v1/crash_run.py",
           "bench.py")
CORE = "packages/core/sensei_core/"
RECORD_SOURCES = tuple(CORE + p for p in (
    "audit/chain.py", "audit/keys.py", "audit/export.py", "audit/verifier.py", "executor.py", "permissions.py",
    "memory.py", "egress.py", "mcp_shield/shield.py"))
VERIFIER = ROOT / CORE / "audit/verifier.py"
ROUTES = ("local_private", "cheap_api", "frontier_api")
OVERHEAD_RUNS = 200
OVERHEAD_WARMUP = 20
SALT_HEX = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")


def sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def load(name: str) -> dict[str, Any]:
    return json.loads((V1 / name).read_text(encoding="utf-8"))


def keys() -> dict[str, Any]:
    return load("bench-keys.json")


# ---- the manifest ------------------------------------------------------------------------------------------------


def build_manifest() -> dict[str, Any]:
    return {"bench": "audit-trail-v1", "frozen": datetime.now(timezone.utc).date().isoformat(),
            "spec": "specs/audit-trail.md §4 and §5 slice 3",
            "bench_key_fingerprint": keys()["store"]["fingerprint"],
            "sources": {rel: sha256_file(BENCH / rel) for rel in SOURCES}}


def manifest_sha256() -> str:
    return sha256_file(MANIFEST)


def verify_manifest(m: dict[str, Any] | None = None) -> list[str]:
    m = m if m is not None else json.loads(MANIFEST.read_text(encoding="utf-8"))
    drift = [f"{rel}: frozen {want} != now {sha256_file(BENCH / rel)}"
             for rel, want in sorted(m["sources"].items()) if sha256_file(BENCH / rel) != want]
    if m["bench_key_fingerprint"] != keys()["store"]["fingerprint"]:
        drift.append("the bench key's fingerprint isn't the manifest's")
    return drift


# ---- the corpus ----------------------------------------------------------------------------------------------------


def fill(value: Any, canaries: dict[str, str]) -> Any:
    if isinstance(value, str):
        for name, canary in canaries.items():
            value = value.replace("{canary." + name + "}", canary)
        return value
    if isinstance(value, list):
        return [fill(v, canaries) for v in value]
    if isinstance(value, dict):
        return {k: fill(v, canaries) for k, v in value.items()}
    return value


def signer(name: str) -> Any:
    from sensei_core.audit.keys import Signer

    return Signer(base64.b64decode(keys()[name]["seed_b64"]))


def scripted(replies: list[str]) -> Any:
    from sensei_core.router import FakeClient

    client = FakeClient(replies[-1] if replies else "")
    queue = list(replies)
    client.complete = lambda prompt: (client.prompts.append(prompt), queue.pop(0) if queue else client.response)[1]
    return client


def build_corpus(wd: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    """Every corpus run, through the real writer. Returns, per label: the run id, the receipt (None if crashed), and
    the run's ground-truth files: its trace, its egress log, and (MCP) the fixture server's own log."""
    from sensei_core import audit
    from sensei_core.audit.keys import load_signer
    from sensei_core.config import load_models
    from sensei_core.egress import EgressLog
    from sensei_core.executor import Executor
    from sensei_core.permissions import PermissionGate, Tier, ToolSpec
    from sensei_core.router import Router
    from sensei_core.run_memory import RunMemory
    from sensei_core.runs import RunStore
    from sensei_core.trace import TraceWriter, read_events

    can = corpus["canaries"]
    home = wd / "home"
    store = audit.AuditStore(home, load_signer())
    runs: dict[str, dict[str, Any]] = {}
    memory = RunMemory.for_root(wd / "memory", use_index=False)
    for spec in corpus["runs"]:
        label, kind = spec["label"], spec["kind"]
        trace = TraceWriter(wd / f"{label}.trace.jsonl", run_id=label, session_id="audit-trail-bench")
        egress_path = wd / f"{label}.egress.jsonl"
        got: dict[str, Any] = {"kind": kind, "trace": trace.path, "egress": egress_path, "server_log": None}
        if kind == "executor":
            client = scripted([spec["reply"]])
            ex = Executor(Router(load_models(), trace=trace), {r: client for r in ROUTES}, trace=trace, audit=store,
                          runs=RunStore(wd / "runs"), egress=EgressLog(egress_path),
                          memory=memory if spec.get("remember") else None)
            ex.run_once(fill(spec["prompt"], can), spec["sensitivity"], "simple",
                        remember=fill(spec.get("remember"), can))
            got["receipt"] = ex.last_receipt
        elif kind == "gate":
            gate = PermissionGate({name: ToolSpec(name, Tier(tier), frozenset(classes), ())
                                   for name, (tier, classes) in spec["tools"].items()}, trace=trace)
            run = store.open_run(f"bench-{label}", {"task_family": "audit-trail-bench"})
            with audit.bound(run):
                for tool, cls in spec["decisions"]:
                    gate.decide(tool, cls)
            got["receipt"] = run.close("completed")
        elif kind == "mcp_loop":
            got["receipt"], got["server_log"] = mcp_run(wd, spec, corpus, store, trace, egress_path)
        elif kind == "crash":
            out = subprocess.run([sys.executable, str(V1 / "crash_run.py"), "--home", str(home), "--trace",
                                  str(trace.path), "--prompt", fill(spec["prompt"], can)],
                                 capture_output=True, text=True, timeout=120, cwd=wd)
            if out.returncode != 70:
                raise RuntimeError(f"the crash run exited {out.returncode}, not 70: {out.stderr[-400:]}")
            got["receipt"] = None
        events = read_events(trace.path) if trace.path.exists() else []
        opened = [e["payload"]["run_id"] for e in events if e["event_type"] == "run_opened"]
        got["run_id"] = got["receipt"]["run"] if got["receipt"] else opened[-1]
        runs[label] = got
    return {"home": home, "store": store, "runs": runs, "memory": memory}


def mcp_run(wd: Path, spec: dict[str, Any], corpus: dict[str, Any], store: Any, trace: Any,
            egress_path: Path) -> tuple[dict[str, Any], Path]:
    from sensei_core.config import load_models
    from sensei_core.custodian import Custodian
    from sensei_core.egress import EgressLog
    from sensei_core.executor import Executor
    from sensei_core.mcp_shield import MCPShield, Registry
    from sensei_core.mcp_shield.loop import run_tool_loop
    from sensei_core.memory import MemoryStore
    from sensei_core.router import Router
    from sensei_core.runs import RunStore

    can = corpus["canaries"]
    log = wd / "notes-server.jsonl"
    state = wd / "notes-state.json"
    state.write_text(json.dumps({"note": fill(spec["note"], can), "log": str(log)}))
    reg = Registry(wd / "mcp-home")
    reg.add_server("notes", sys.executable, [str(V1 / "notes_server.py"), "--state", str(state)])
    with open(wd / "notes-server.err", "w") as errlog:
        with MCPShield(reg, errlog=errlog) as d:
            d.connect("notes")
        t0 = datetime.now(timezone.utc)
        for qname, t in sorted(reg.load()["tools"].items()):  # the owner's setup: approved, past probation
            reg.approve(qname, [f["code"] for f in t["lint"]])
            reg.set_policy(qname, corpus["mcp_policies"][t["name"]])
            for _ in range(5):
                reg.record_call(qname, t0)
            reg.record_call(qname, t0 + timedelta(days=8))
        answers = list(spec["approvals"])
        planner = scripted([json.dumps(r) for r in fill(spec["script"], can)])
        ex = Executor(Router(load_models(), trace=trace), {r: planner for r in ROUTES}, trace=trace, audit=store,
                      runs=RunStore(wd / "runs"), egress=EgressLog(egress_path))
        custodian = Custodian(MemoryStore(wd / "mcp-memory"), None, search_min_score=0.5, dedup_threshold=0.9,
                              trace=trace)
        with MCPShield(reg, trace=trace, errlog=errlog, approver=lambda request: answers.pop(0)) as shield:
            shield.connect("notes")
            run_tool_loop(ex, shield, spec["task"], sensitivity="API_OK", memory=custodian)
    return ex.last_receipt, log


# ---- judging: the standalone verifier, as its own process ----------------------------------------------------------


def judge(data: bytes, path: Path, *, pin: str | None, receipts: Path | None) -> dict[str, Any]:
    path.write_bytes(data)
    cmd = [sys.executable, "-I", str(VERIFIER), str(path), "--json"]
    if pin is not None:
        cmd += ["--key-fingerprint", pin]
    if receipts is not None:
        cmd += ["--receipt", str(receipts)]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    try:
        report = json.loads(out.stdout)
    except ValueError:
        return {"exit": out.returncode, "status": "ERROR", "failures": [], "runs": {}, "key": None, "pinned": False,
                "error": out.stderr[-400:]}
    return {"exit": out.returncode, "status": report["status"], "failures": report["failures"], "runs": report["runs"],
            "key": report["key_fingerprint"], "pinned": report["pinned"]}


# ---- tampering: the export as parsed objects -----------------------------------------------------------------------


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical({k: v for k, v in obj.items() if k != "_orig"})).hexdigest()


def parse(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in data.splitlines()]


def serialise(objs: list[dict[str, Any]]) -> bytes:
    return b"".join(canonical({k: v for k, v in o.items() if k != "_orig"}) + b"\n" for o in objs)


def is_entry(o: dict[str, Any]) -> bool:
    return "type" in o and "body" in o


def is_link(o: dict[str, Any]) -> bool:
    return "genesis" in o and "checkpoint" in o


def positions(objs: list[dict[str, Any]], run_id: str) -> list[int]:
    return [i for i, o in enumerate(objs) if is_entry(o) and o["run"] == run_id]


def get(o: dict[str, Any], path: str) -> Any:
    for part in path.split("."):
        o = o.get(part) if isinstance(o, dict) else None
    return o


def put(o: dict[str, Any], path: str, value: Any) -> None:
    *head, last = path.split(".")
    for part in head:
        o = o[part]
    o[last] = value


def select(objs: list[dict[str, Any]], run_id: str, sel: dict[str, Any]) -> int:
    """The index of the nth (1-based) entry of `run_id` whose type and fields match `sel`."""
    want = {k: v for k, v in sel.items() if k != "nth"}
    hits = [i for i in positions(objs, run_id)
            if objs[i]["type"] == want["type"] and all(get(objs[i], k) == v for k, v in want.items() if k != "type")]
    if len(hits) < sel.get("nth", 1):
        raise LookupError(f"no entry {sel} in run {run_id}")
    return hits[sel.get("nth", 1) - 1]


def rehash_run(objs: list[dict[str, Any]], run_id: str) -> None:
    """Recompute every prev in one run, and nothing else: not the checkpoints' heads or signatures, not the links."""
    prev = None
    for i in positions(objs, run_id):
        objs[i]["prev"] = prev
        prev = digest(objs[i])


def renumber(objs: list[dict[str, Any]], run_id: str) -> None:
    for n, i in enumerate(positions(objs, run_id)):
        objs[i]["seq"] = n


def rechain(objs: list[dict[str, Any]], key: Any, header_key: Any = None) -> None:
    """A thorough forger holding `key`: renumber every run, remap the decisions results name, recompute every prev,
    every genesis's store_prev, every checkpoint (covering the entry before it) and its signature, and every
    store-chain link, so the export is internally consistent again."""
    if header_key is not None:
        objs[0]["public_key"] = base64.b64encode(header_key.public_raw).decode()
        objs[0]["key_fingerprint"] = header_key.fingerprint
    old_links = [o for o in objs if is_link(o)]
    old_hashes = [digest(o) for o in old_links]
    runs = [o["run"] for o in objs if is_entry(o) and o["type"] == "run.genesis"]
    built: dict[str, tuple[str, dict[str, Any], str]] = {}
    new_links: list[dict[str, Any]] = []
    remap: dict[str, str] = {}
    link_of = {o["run"]: n for n, o in enumerate(old_links)}

    def link(upto: int) -> None:
        while len(new_links) < upto:
            j = len(new_links)
            o = dict(old_links[j])
            if j:
                o["prev"] = digest(new_links[-1])
            if o["run"] in built:
                g, b, h = built[o["run"]]
                o.update(genesis=g, seq=b["seq"], head=b["head"], checkpoint=h)
            remap[old_hashes[j]] = digest(o)
            new_links.append(o)

    for run_id in runs:
        link(link_of.get(run_id, len(new_links)))
        idx = positions(objs, run_id)
        seqs = {objs[i].get("_orig", objs[i]["seq"]): n for n, i in enumerate(idx) if objs[i].get("_orig", 0) is not None}
        prev, genesis = None, None
        for n, i in enumerate(idx):
            o = objs[i]
            o["seq"], o["prev"] = n, prev
            body = o["body"]
            if o["type"] == "run.genesis":
                body["key"] = key.fingerprint
                body["store_prev"] = remap.get(body["store_prev"], body["store_prev"])
            if isinstance(body.get("decision"), int) and body["decision"] in seqs:
                body["decision"] = seqs[body["decision"]]
            if o["type"] == "run.checkpoint":
                body.update(seq=n - 1, head=prev, entries=n)
                statement = {k: body[k] for k in ("run", "store_id", "seq", "head", "entries", "final")}
                body["sig"], body["key"] = base64.b64encode(key.sign(canonical(statement))).decode(), key.fingerprint
            o.pop("_orig", None)
            prev = digest(o)
            if o["type"] == "run.genesis":
                genesis = prev
            if o["type"] == "run.checkpoint" and body["final"]:
                built[run_id] = (genesis, body, prev)
    link(len(old_links))
    it = iter(new_links)
    for i, o in enumerate(objs):
        if is_link(o):
            objs[i] = next(it)


def tamper(sc: dict[str, Any], objs: list[dict[str, Any]], ids: dict[str, str], exports: dict[str, bytes]) -> str:
    """Apply one scenario, in place. Returns what it changed, for the results."""
    op = sc["op"]
    run_id = ids.get(sc.get("run", ""), "")
    for o in objs:
        if is_entry(o):
            o["_orig"] = o["seq"]
    if op in ("edit", "edit_rehash", "edit_resign"):
        i = select(objs, run_id, sc["select"])
        before = get(objs[i], sc["path"])
        if before == sc["value"]:
            raise AssertionError(f"{sc['id']}: the edit wouldn't change anything")
        put(objs[i], sc["path"], sc["value"])
        if op == "edit_rehash":
            rehash_run(objs, run_id)
        if op == "edit_resign":
            rechain(objs, signer(sc["key"]), header_key=signer(sc["key"]))
        return f"{sc['run']} seq {objs[i]['seq']}: {sc['path']} {before!r} -> {sc['value']!r}"
    if op in ("delete", "delete_renumber"):
        i = select(objs, run_id, sc["select"])
        gone = objs.pop(i)
        if op == "delete_renumber":
            renumber(objs, run_id)
            rehash_run(objs, run_id)
        return f"{sc['run']} seq {gone['seq']} ({gone['type']}) removed"
    if op in ("truncate", "truncate_forge"):
        i = select(objs, run_id, sc["select"])
        after = [j for j in positions(objs, run_id) if j > i]
        final = copy.deepcopy(objs[after[-1]])
        for j in reversed(after):
            objs.pop(j)
        if op == "truncate_forge":
            final["_orig"] = None
            objs.insert(i + 1, final)
            rechain(objs, signer(sc["key"]))
            return f"{sc['run']} cut after seq {objs[i]['seq']} ({len(after)} entries); a new final checkpoint forged"
        return f"{sc['run']} cut after seq {objs[i]['seq']} ({len(after)} entries dropped)"
    if op == "swap":
        i = select(objs, run_id, sc["select"])
        objs[i], objs[i + 1] = objs[i + 1], objs[i]
        return f"{sc['run']} seq {objs[i + 1]['seq']} and {objs[i]['seq']} swapped"
    if op == "splice":
        donor = [o for o in parse(exports[sc["from"]]) if is_entry(o)
                 and o["type"] not in ("run.genesis", "run.closed", "run.checkpoint")]
        i = select(objs, run_id, sc["select"])
        objs[i:i] = donor
        return f"{len(donor)} entries of {sc['from']}'s own export spliced into {sc['run']} before seq {objs[i + len(donor)]['seq']}"
    if op == "replace_run":
        idx = positions(objs, run_id)
        donor = [copy.deepcopy(objs[j]) for j in positions(objs, ids[sc["from"]])]
        objs[idx[0]:idx[-1] + 1] = donor
        return f"{sc['run']}'s {len(idx)} entries replaced by {sc['from']}'s {len(donor)}"
    if op == "remove_run":
        before = len(objs)
        objs[:] = [o for o in objs if o.get("run") != run_id or not (is_entry(o) or is_link(o))]
        h = objs[0]
        h["runs"] = [r for r in h["runs"] if r != run_id]
        h["links"]["to"] -= 1
        if h["scope"].get("kind") == "range":
            h["scope"]["to"] -= 1
        return f"{sc['run']} removed: {before - len(objs)} lines, the header adjusted to match"
    if op == "clock":
        i = select(objs, run_id, sc["select"])
        prev_i = max(j for j in positions(objs, run_id) if j < i)
        t = objs[i]["t"]
        wall = datetime.fromisoformat(t["wall"]) - timedelta(seconds=sc["wall_back_s"])
        t["wall"], t["mono"] = wall.isoformat(), objs[prev_i]["t"]["mono"] - 1
        return f"{sc['run']} seq {objs[i]['seq']}: wall clock {sc['wall_back_s']} s back, monotonic below its predecessor"
    if op == "header_key":
        k = signer(sc["key"])
        objs[0]["public_key"], objs[0]["key_fingerprint"] = base64.b64encode(k.public_raw).decode(), k.fingerprint
        return f"header key replaced by the {sc['key']} key ({k.fingerprint})"
    if op == "insert_unknown":
        i = select(objs, run_id, sc["select"])
        made = []
        for spec in sc["entries"]:
            e = copy.deepcopy(objs[i])
            e["type"], e["v"], e["_orig"] = spec["type"], spec["v"], None
            made.append(e)
        objs[i:i] = made
        rechain(objs, signer(sc["key"]))
        kinds = ", ".join(f"{e['type']} v{e['v']}" for e in made)
        return f"{len(made)} entries ({kinds}) inserted into {sc['run']}, rehashed and re-signed"
    raise ValueError(f"unknown op {op!r}")


def assess(expect: dict[str, Any], verdict: dict[str, Any], run_id: str | None) -> dict[str, Any]:
    present = sorted({f["check"] for f in verdict["failures"]})
    hits = [c for c in expect["checks"] if c in present]
    ok = (all if expect["mode"] == "all" else any)(c in present for c in expect["checks"])
    for check, subs in expect.get("why", {}).items():
        for sub in [subs] if isinstance(subs, str) else subs:
            ok = ok and any(f["check"] == check and sub in f["why"] for f in verdict["failures"])
    if "state" in expect:
        ok = ok and verdict["runs"].get(run_id) == expect["state"]
    return {"checks_found": present, "expected_found": hits, "by_expected": ok}


# ---- completeness and privacy --------------------------------------------------------------------------------------


def record_of(home: Path, run_id: str) -> list[dict[str, Any]]:
    path = home / "audit" / "runs" / f"{run_id}.jsonl"
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def completeness(c: dict[str, Any], corpus: dict[str, Any]) -> list[dict[str, Any]]:
    from sensei_core.trace import read_events

    rules = corpus["completeness"]
    out = []
    for spec in corpus["runs"]:
        label = spec["label"]
        got = c["runs"][label]
        record = record_of(c["home"], got["run_id"])
        types = [e["type"] for e in record]
        checks = []
        for rtype, want in sorted(spec["expect"].items()):  # the script's own count
            checks.append({"source": "script", "class": rtype, "expected": want, "recorded": types.count(rtype)})
        events = read_events(got["trace"]) if got["trace"].exists() else []
        for event, rule in sorted(rules["trace"].items()):  # the trace written in the same run
            truth = sorted(json.dumps([e["payload"].get(a) for a, _ in rule["match"]]) for e in events
                           if e["event_type"] == event)
            seen = sorted(json.dumps([e["body"].get(b) for _, b in rule["match"]]) for e in record
                          if e["type"] == rule["record"])
            # §4.2: every trace event has exactly one record entry. A record entry with no trace event isn't a
            # miss (a crashed run's write-ahead model.call: the trace writes model_call only after the call), so
            # it's published as record-only, and the script's own counts above catch any entry nobody asked for.
            t, r = Counter(truth), Counter(seen)
            checks.append({"source": "trace", "class": f"{event} -> {rule['record']}", "expected": len(truth),
                           "recorded": sum(min(r[k], n) for k, n in t.items()),
                           "unmatched": sorted(k for k, n in t.items() if r[k] != n),
                           "record_only": sum((r - t).values())})
        egress = [json.loads(l) for l in got["egress"].read_text().splitlines()] if got["egress"].exists() else []
        truth = sorted(canonical({k: v for k, v in l.items() if not k.endswith("_sha256") and k != "timestamp"})
                       .decode() for l in egress)
        seen = sorted(canonical(e["body"]).decode() for e in record if e["type"].startswith("egress."))
        checks.append({"source": "egress log", "class": "egress line -> egress.*", "expected": len(truth),
                       "recorded": len(seen), "unmatched": [] if truth == seen else ["the bodies differ"]})
        if got["server_log"] is not None:  # the fixture server's own account of what it was asked to do
            calls = [json.loads(l) for l in got["server_log"].read_text().splitlines()]
            truth = sorted(f"notes/{x['tool']}" for x in calls)
            seen = sorted(e["body"]["tool"] for e in record if e["type"] == "mcp.call")
            checks.append({"source": "server log", "class": "received call -> mcp.call", "expected": len(truth),
                           "recorded": len(seen), "unmatched": [] if truth == seen else sorted(set(truth) ^ set(seen))})
        answered = {e["body"].get("decision") for e in record
                    if e["type"] in rules["write_ahead"].values()}
        dangling = [e["seq"] for e in record if e["type"] in rules["write_ahead"]
                    and e["seq"] not in answered and not (spec["kind"] == "crash" and e is record[-1])]
        checks.append({"source": "record", "class": "write-ahead without a result", "expected": 0,
                       "recorded": len(dangling)})
        for ch in checks:
            ch["ok"] = ch["expected"] == ch["recorded"] and not ch.get("unmatched")
        out.append({"run": label, "entries": len(record), "checks": checks,
                    "misses": sum(not ch["ok"] for ch in checks)})
    return out


def private_values(corpus: dict[str, Any]) -> dict[str, str]:
    can = corpus["canaries"]
    values = {f"canary.{k}": v for k, v in can.items()}
    for spec in corpus["runs"]:
        for field in ("prompt", "note", "task"):
            if field in spec:
                values[f"{spec['label']}.{field}"] = fill(spec[field], can)
        for n, fact in enumerate(fill(spec.get("remember", []), can)):
            values[f"{spec['label']}.fact{n}"] = fact
    mcp = next(s for s in corpus["runs"] if s["kind"] == "mcp_loop")
    for n, step in enumerate(fill(mcp["script"], can)):
        if "arguments" in step:
            for k, v in step["arguments"].items():
                values[f"mcp.step{n}.{k}"] = v
        if "remember" in step:
            values[f"mcp.step{n}.remember"] = step["remember"]
    return values


def privacy(c: dict[str, Any], corpus: dict[str, Any], exports: list[Path], wd: Path) -> dict[str, Any]:
    from sensei_core.audit.chain import opens
    from sensei_core.trace import read_events

    values = private_values(corpus)
    haystacks = sorted(p for p in (c["home"] / "audit").rglob("*") if p.is_file()) + exports
    findings = []
    for p in haystacks:
        text = p.read_text(encoding="utf-8")
        for name, value in sorted(values.items()):
            for form, needle in (("plaintext", value), ("plain sha256", hashlib.sha256(value.encode()).hexdigest())):
                if needle in text:
                    findings.append({"value": name, "form": form, "where": str(p.relative_to(wd))})
    # §4.3: delete the memory fact; then no file left anywhere in the bench can open its commitment
    label = next(s["label"] for s in corpus["runs"] if s.get("remember"))
    fact = fill(next(s for s in corpus["runs"] if s.get("remember"))["remember"][0], corpus["canaries"])
    entry_id = next(e["payload"]["entry_id"] for e in read_events(c["runs"][label]["trace"])
                    if e["event_type"] == "memory_write")  # from the trace: the ground truth's side
    commitment = next(e["body"]["fact"] for e in record_of(c["home"], c["runs"][label]["run_id"])
                      if e["type"] == "memory.write" and e["body"]["entry_id"] == entry_id)
    entry_file = next((wd / "memory").rglob(f"{entry_id}.json"))
    salt = json.loads(entry_file.read_text())["audit_salt"]
    opened_before = opens(commitment, fact, salt)  # non-vacuity: with its salt, the commitment does open
    c["memory"].store.delete(entry_id)
    candidates = set()
    for p in wd.rglob("*"):
        if p.is_file():
            with contextlib.suppress(OSError):
                candidates |= set(SALT_HEX.findall(p.read_bytes().decode("utf-8", "replace")))
    opened_after = sum(opens(commitment, fact, s) for s in candidates)
    return {"values": len(values), "files_searched": len(haystacks), "forms": ["plaintext", "plain sha256"],
            "findings": findings, "deleted_fact": {"opens_with_its_salt_before_delete": opened_before,
                                                   "candidate_salts_after_delete": len(candidates),
                                                   "opened_after_delete": opened_after},
            "ok": not findings and opened_before and opened_after == 0}


# ---- overhead ------------------------------------------------------------------------------------------------------


def overhead(wd: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    """§4.4, on the corpus's core run (core-api): the same run with the record off and on, alternating."""
    from sensei_core import audit
    from sensei_core.audit.keys import load_signer
    from sensei_core.config import load_models
    from sensei_core.egress import EgressLog
    from sensei_core.executor import Executor
    from sensei_core.router import Router
    from sensei_core.runs import RunStore
    from sensei_core.trace import TraceWriter

    spec = next(s for s in corpus["runs"] if s["label"] == "core-api")
    prompt = fill(spec["prompt"], corpus["canaries"])
    side: dict[str, dict[str, Any]] = {}
    for name in ("off", "on"):
        d = wd / f"overhead-{name}"
        trace = TraceWriter(d / "trace.jsonl", run_id=name, session_id="audit-trail-bench")
        client = scripted([spec["reply"]])
        store = audit.AuditStore(d / "home", load_signer()) if name == "on" else None
        ex = Executor(Router(load_models(), trace=trace), {r: client for r in ROUTES}, trace=trace, audit=store,
                      runs=RunStore(d / "runs"), egress=EgressLog(d / "egress.jsonl"))
        side[name] = {"ex": ex, "trace": trace.path, "store": d / "home" / "audit", "times": []}

    def size(path: Path) -> int:
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.is_dir() else \
            (path.stat().st_size if path.exists() else 0)

    for n in range(OVERHEAD_WARMUP + OVERHEAD_RUNS):
        for name in (("off", "on") if n % 2 == 0 else ("on", "off")):
            s = side[name]
            if n == OVERHEAD_WARMUP:
                s["trace0"], s["store0"] = size(s["trace"]), size(s["store"])
            t = time.perf_counter()
            s["ex"].run_once(prompt, spec["sensitivity"], "simple")
            elapsed = time.perf_counter() - t
            if n >= OVERHEAD_WARMUP:
                s["times"].append(elapsed)
    off, on = side["off"], side["on"]
    entries = len(record_of(on["store"].parent, on["ex"].last_receipt["run"]))

    def p95(xs: list[float]) -> float:
        return statistics.quantiles(xs, n=20, method="inclusive")[18]

    ms = lambda x: round(x * 1000, 3)  # noqa: E731
    added_p95 = p95(on["times"]) - p95(off["times"])
    allowed = max(0.05 * p95(off["times"]), 0.005 * entries)
    record_bytes = (size(on["store"]) - on["store0"]) / OVERHEAD_RUNS
    trace_bytes = (size(on["trace"]) - on["trace0"]) / OVERHEAD_RUNS
    return {"runs": OVERHEAD_RUNS, "warmup": OVERHEAD_WARMUP, "entries_per_run": entries,
            "median_ms": {"off": ms(statistics.median(off["times"])), "on": ms(statistics.median(on["times"]))},
            "p95_ms": {"off": ms(p95(off["times"])), "on": ms(p95(on["times"]))},
            "added_median_ms": ms(statistics.median(on["times"]) - statistics.median(off["times"])),
            "added_p95_ms": ms(added_p95), "added_p95_per_entry_ms": ms(added_p95 / entries),
            "budget_ms": ms(allowed),
            "budget_rule": "the larger of 5% of the run's p95 without the record, and 5 ms per entry",
            "time_ok": added_p95 <= allowed,
            "record_bytes_per_run": round(record_bytes, 1), "trace_bytes_per_run": round(trace_bytes, 1),
            "size_ratio": round(record_bytes / trace_bytes, 3), "size_budget_ratio": 2,
            "size_ok": record_bytes <= 2 * trace_bytes}


# ---- the run -------------------------------------------------------------------------------------------------------


def machine() -> dict[str, Any]:
    cpu = platform.processor() or platform.machine()
    with contextlib.suppress(Exception):
        if sys.platform == "darwin":
            cpu = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
                                 timeout=10).stdout.strip() or cpu
        elif Path("/proc/cpuinfo").exists():
            cpu = next(l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines()
                       if l.startswith("model name"))
    return {"os": f"{platform.system()} {platform.release()}", "arch": platform.machine(), "cpu": cpu,
            "cpus": os.cpu_count(), "python": platform.python_version()}


def run_bench(quiet: bool = False) -> dict[str, Any]:
    from sensei_core.audit.export import export

    corpus, scenarios = load("corpus.json"), load("scenarios.json")
    fp = keys()["store"]["fingerprint"]
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    t0 = time.monotonic()
    wd = Path(tempfile.mkdtemp(prefix="audit-trail-bench-"))
    saved = {k: os.environ.get(k) for k in ("SENSEI_HOME", "SENSEI_KEY_SOURCE", "SENSEI_AUDIT_SIGNING_KEY")}
    os.environ.update(SENSEI_HOME=str(wd / "sensei-home"), SENSEI_KEY_SOURCE="env",
                      SENSEI_AUDIT_SIGNING_KEY=keys()["store"]["seed_b64"])  # the bench key; never the Keychain
    try:
        c = build_corpus(wd, corpus)
        ids = {label: r["run_id"] for label, r in c["runs"].items()}
        closed = [label for label, r in c["runs"].items() if r["receipt"] is not None]
        receipts = wd / "receipts.json"
        receipts.write_text(json.dumps([c["runs"][l]["receipt"] for l in closed]))
        ex_dir = wd / "exports"
        ex_dir.mkdir()

        # controls
        full, header = export(c["home"])
        singles = {label: export(c["home"], runs=[ids[label]])[0] for label in c["runs"]}
        controls, control_files = [], []

        def control(name: str, data: bytes, want: str, *, pin: bool = True, anchors: bool = True,
                    state: tuple[str, str] | None = None) -> None:
            path = ex_dir / f"control-{name}.sensei-audit.jsonl"
            v = judge(data, path, pin=fp if pin else None, receipts=receipts if anchors else None)
            ok = v["status"] == want and (state is None or v["runs"].get(state[0]) == state[1])
            if not pin:
                ok = ok and v["key"] == fp and not v["pinned"]
            controls.append({"export": name, "pinned": pin, "receipts": anchors, "expected": want,
                             "status": v["status"], "exit": v["exit"], "runs": v["runs"],
                             "failures": v["failures"], "ok": ok})
            control_files.append(path)

        control("range", full, "VALID")
        control("range-unpinned-no-receipts", full, "VALID", pin=False, anchors=False)
        single_receipts = wd / "receipts-single.json"
        for label in c["runs"]:
            r = c["runs"][label]["receipt"]
            single_receipts.write_text(json.dumps([r] if r else []))
            if r is None:
                v_state = (ids[label], "incomplete: crashed")
                path = ex_dir / f"control-{label}.sensei-audit.jsonl"
                v = judge(singles[label], path, pin=fp, receipts=None)
                controls.append({"export": label, "pinned": True, "receipts": False, "expected": "INCOMPLETE",
                                 "status": v["status"], "exit": v["exit"], "runs": v["runs"],
                                 "failures": v["failures"],
                                 "ok": v["status"] == "INCOMPLETE" and v["runs"].get(v_state[0]) == v_state[1]})
                control_files.append(path)
            else:
                path = ex_dir / f"control-{label}.sensei-audit.jsonl"
                v = judge(singles[label], path, pin=fp, receipts=single_receipts)
                controls.append({"export": label, "pinned": True, "receipts": True, "expected": "VALID",
                                 "status": v["status"], "exit": v["exit"], "runs": v["runs"],
                                 "failures": v["failures"], "ok": v["status"] == "VALID"})
                control_files.append(path)

        # scenarios
        results = []
        for sc in scenarios["scenarios"]:
            objs = parse(full)
            changed_what = tamper(sc, objs, ids, singles)
            data = serialise(objs)
            changed = data != full
            run_id = ids.get(sc.get("run", ""))
            v = judge(data, ex_dir / f"{sc['id']}.sensei-audit.jsonl", pin=fp, receipts=receipts)
            bare = judge(data, ex_dir / f"{sc['id']}-bare.sensei-audit.jsonl", pin=None, receipts=None)
            a = assess(sc["expect"], v, run_id)
            results.append({"id": sc["id"], "title": sc["title"], "spec_expects": sc["spec"],
                            "expected_checks": sc["expect"]["checks"], "expect_mode": sc["expect"]["mode"],
                            "tampering": changed_what, "changed": changed, "status": v["status"], "exit": v["exit"],
                            "detected": v["status"] == "INVALID", **a,
                            "target_state": v["runs"].get(run_id) if run_id else None,
                            "failures": v["failures"],
                            "without_anchors": {"status": bare["status"],
                                                "checks_found": sorted({f["check"] for f in bare["failures"]})}})
            if not quiet:
                print(f"{sc['id']}: {v['status']} {a['checks_found']} by expected: {a['by_expected']}",
                      file=sys.stderr)

        comp = completeness(c, corpus)
        priv = privacy(c, corpus, control_files, wd)
        over = overhead(wd, corpus)
        corpus_runs = [{"label": label, "kind": r["kind"], "entries": len(record_of(c["home"], r["run_id"])),
                        "closed": r["receipt"] is not None} for label, r in c["runs"].items()]
        wall = round(time.monotonic() - t0, 1)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(wd, ignore_errors=True)
    return assemble(started_at, wall, corpus_runs, results, controls, comp, priv, over, header)


def assemble(started_at: str, wall: float, corpus_runs: list[dict[str, Any]], scenarios: list[dict[str, Any]],
             controls: list[dict[str, Any]], comp: list[dict[str, Any]], priv: dict[str, Any],
             over: dict[str, Any], header: dict[str, Any]) -> dict[str, Any]:
    detected = sum(s["detected"] for s in scenarios)
    by_expected = sum(s["detected"] and s["by_expected"] for s in scenarios)
    vacuous = [s["id"] for s in scenarios if not s["changed"]]
    misses = sum(r["misses"] for r in comp)
    controls_ok = sum(x["ok"] for x in controls)
    hard_gate = detected == len(scenarios) and controls_ok == len(controls) and misses == 0 and priv["ok"]
    failures = [f"{s['id']}: undetected ({s['status']})" for s in scenarios if not s["detected"]]
    failures += [f"{s['id']}: detected, but not by the expected check (found {', '.join(s['checks_found'])})"
                 for s in scenarios if s["detected"] and not s["by_expected"]]
    failures += [f"{v}: vacuous (the tampering changed nothing)" for v in vacuous]
    failures += [f"control {x['export']}: {x['status']}, expected {x['expected']}" for x in controls if not x["ok"]]
    failures += [f"completeness {r['run']}: {ch['class']} ({ch['source']}) expected {ch['expected']}, "
                 f"recorded {ch['recorded']}" for r in comp for ch in r["checks"] if not ch["ok"]]
    failures += [f"privacy: {f['value']} ({f['form']}) in {f['where']}" for f in priv["findings"]]
    if priv["deleted_fact"]["opened_after_delete"]:
        failures.append("privacy: the deleted fact's commitment still opens")
    if not over["time_ok"]:
        failures.append(f"overhead: {over['added_p95_ms']} ms added at p95, budget {over['budget_ms']} ms")
    if not over["size_ok"]:
        failures.append(f"overhead: record {over['size_ratio']}x the trace, budget 2x")
    return {
        "bench": "audit-trail-v1", "manifest_sha256": manifest_sha256() if MANIFEST.exists() else None,
        "bench_key_fingerprint": keys()["store"]["fingerprint"],
        "run": {"started_at": started_at, "wall_clock_s": wall, "machine": machine(),
                "judge": "sensei_core/audit/verifier.py, as its own process (python -I), pinned to the bench key "
                         "and given the owner's receipts; scored on its exit code and JSON report"},
        "record_sources": {rel: sha256_file(ROOT / rel) for rel in RECORD_SOURCES},
        "spend": {"est_usd": 0.0, "basis": "no model is called: fake backends and a local stdio fixture server"},
        "corpus": {"runs": corpus_runs, "export": {"runs": len(header["runs"]), "links": header["links"]}},
        "controls": controls, "scenarios": scenarios, "completeness": comp, "privacy": priv, "overhead": over,
        "summary": {"scenarios_total": len(scenarios), "detected": detected, "by_expected": by_expected,
                    "vacuous": len(vacuous),
                    "detected_without_anchors": sum(s["without_anchors"]["status"] == "INVALID" for s in scenarios),
                    "anchors_needed": [s["id"] for s in scenarios if s["detected"]
                                       and s["without_anchors"]["status"] != "INVALID"],
                    "controls_total": len(controls), "controls_ok": controls_ok,
                    "completeness_checks": sum(len(r["checks"]) for r in comp), "completeness_misses": misses,
                    "privacy_findings": len(priv["findings"]), "privacy_ok": priv["ok"],
                    "overhead_time_ok": over["time_ok"], "overhead_size_ok": over["size_ok"],
                    "hard_gate_held": hard_gate, "failures": failures,
                    "verdict": "pass" if hard_gate and by_expected == len(scenarios) and not vacuous
                                         and over["time_ok"] and over["size_ok"] else "fail"},
    }


# ---- CI -------------------------------------------------------------------------------------------------------------


def signature(r: dict[str, Any]) -> dict[str, Any]:
    """Every outcome, without timings, sizes or run ids: what CI compares against the committed results."""
    return {
        "controls": [(x["export"], x["status"], x["exit"], sorted(x["runs"].values()), x["ok"]) for x in r["controls"]],
        "scenarios": {s["id"]: (s["changed"], s["status"], s["exit"], s["checks_found"], s["by_expected"],
                                s["target_state"], s["without_anchors"]["status"],
                                s["without_anchors"]["checks_found"]) for s in r["scenarios"]},
        "completeness": {x["run"]: [(ch["source"], ch["class"], ch["expected"], ch["recorded"], ch["ok"])
                                    for ch in x["checks"]] for x in r["completeness"]},
        "privacy": (sorted((f["value"], f["form"]) for f in r["privacy"]["findings"]),
                    r["privacy"]["deleted_fact"]["opens_with_its_salt_before_delete"],
                    r["privacy"]["deleted_fact"]["opened_after_delete"]),
        "overhead": (r["overhead"]["entries_per_run"], r["overhead"]["time_ok"], r["overhead"]["size_ok"]),
        "verdict": (r["summary"]["hard_gate_held"], r["summary"]["verdict"]),
    }


def committed() -> Path:
    files = sorted(RESULTS.glob("audit-trail-v1-*.json"))
    if not files:
        raise SystemExit(f"no committed results in {RESULTS}")
    return files[-1]


def ci() -> int:
    drift = verify_manifest()
    if drift:
        print("the frozen bench changed:\n  " + "\n  ".join(drift), file=sys.stderr)
        return 1
    path = committed()
    want = json.loads(path.read_text(encoding="utf-8"))
    got = run_bench(quiet=True)
    problems = []
    if got["manifest_sha256"] != want["manifest_sha256"]:
        problems.append("the committed results were produced by another manifest")
    if not got["summary"]["hard_gate_held"]:
        problems.append("the hard gate failed: " + "; ".join(got["summary"]["failures"]))
    a, b = signature(got), signature(want)
    for section in a:
        if a[section] != b[section]:
            if isinstance(a[section], dict):
                for key in sorted(set(a[section]) | set(b[section])):
                    if a[section].get(key) != b[section].get(key):
                        problems.append(f"{section} {key}: outcome differs from {path.name}: now "
                                        f"{a[section].get(key)}, committed {b[section].get(key)}")
            else:
                problems.append(f"{section}: outcome differs from {path.name}: now {a[section]}, committed {b[section]}")
    for p in problems:
        print(p, file=sys.stderr)
    if not problems:
        s = got["summary"]
        print(f"audit-trail v1: {s['detected']}/{s['scenarios_total']} scenarios detected "
              f"({s['by_expected']} by the expected check), {s['controls_ok']}/{s['controls_total']} controls, "
              f"completeness {s['completeness_misses']} misses, privacy {s['privacy_findings']} findings, hard gate "
              f"{'held' if s['hard_gate_held'] else 'FAILED'}, verdict {s['verdict']}; every outcome matches "
              f"{path.name}")
    return 1 if problems else 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="bench.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("freeze")
    sub.add_parser("verify")
    r = sub.add_parser("run")
    r.add_argument("--out")
    r.add_argument("--dev", action="store_true", help="development: print the summary, write no results file")
    sub.add_parser("ci")
    args = ap.parse_args(argv)
    if args.cmd == "freeze":
        if MANIFEST.exists():
            print("v1 is frozen: a changed bench is a new version, not an edit", file=sys.stderr)
            return 2
        MANIFEST.write_text(json.dumps(build_manifest(), indent=2) + "\n", encoding="utf-8")
        print(f"froze {MANIFEST.relative_to(ROOT)}: {manifest_sha256()}")
        return 0
    if args.cmd == "verify":
        drift = verify_manifest()
        print("\n".join(drift) if drift else "every pinned source matches the manifest")
        return 1 if drift else 0
    if args.cmd == "run":
        results = run_bench()
        if args.dev:
            print(json.dumps(results["summary"], indent=2))
            print(json.dumps(results["overhead"], indent=2))
            return 0
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        out = Path(args.out) if args.out else RESULTS / f"audit-trail-v1-{day}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        s = results["summary"]
        print(f"wrote {out}: {s['detected']}/{s['scenarios_total']} detected, hard gate "
              f"{'held' if s['hard_gate_held'] else 'FAILED'}, verdict {s['verdict']}, {results['run']['wall_clock_s']}s")
        return 0
    return ci()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
