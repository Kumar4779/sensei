"""Audit Trail slice 2 (#73): the export (§3.5, D4) and the independent verifier (§3.6).

Round trips first: real runs written by slice 1's writer (core runs, a permission run, memory, MCPShield), exported
and verified clean. Then tampering with the export, each case named by the failure it must produce. (The frozen
tamper bench, T1–T16, is a later slice.)

Every test uses a temp SENSEI_HOME and generated test keys. Nothing touches the real store or the real Keychain.
"""

import ast
import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sensei_core import audit
from sensei_core.audit import chain as rec
from sensei_core.audit import verifier
from sensei_core.audit.export import export, write_export
from sensei_core.audit.keys import Signer
from sensei_core.config import load_models
from sensei_core.egress import EgressLog
from sensei_core.executor import Executor
from sensei_core.permissions import PermissionGate, Tier, ToolSpec
from sensei_core.router import FakeClient, Router
from sensei_core.runs import RunStore
from sensei_core.trace import TraceWriter

VERIFIER = Path(verifier.__file__)
FIXTURE = Path(__file__).with_name("mcp_fixture_server.py")
PROMPT = "What is genmaicha? (private wording 7731)"
FACT = "The locker code is 4417"


@pytest.fixture(autouse=True)
def no_real_keychain(monkeypatch, tmp_path):
    """The standing lesson: tests never reach the real Keychain or the real SENSEI_HOME."""
    monkeypatch.setenv("SENSEI_KEY_SOURCE", "env")
    monkeypatch.delenv("SENSEI_AUDIT_SIGNING_KEY", raising=False)
    monkeypatch.setenv("SENSEI_HOME", str(tmp_path / "sensei-home"))
    import sensei_core.credentials as credentials

    monkeypatch.setattr(credentials, "keychain_secret", lambda *a, **k: pytest.fail("the real Keychain was read"))


@pytest.fixture
def key():
    return Signer.generate()


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


@pytest.fixture
def store(home, key):
    return audit.AuditStore(home, key)


def executor(tmp_path, store, client=None, **kw):
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="gateway", session_id="s")
    c = client or FakeClient("fine")
    ex = Executor(Router(load_models(), trace=trace), {"local_private": c, "cheap_api": c, "frontier_api": c},
                  trace=trace, audit=store, runs=RunStore(tmp_path / "runs"), egress=EgressLog(tmp_path / "eg.jsonl"),
                  **kw)
    ex.test_trace = trace
    return ex


@pytest.fixture
def corpus(tmp_path, store):
    """Three real runs, in store order: a core run, a permission-gate run, and a core run that writes memory.
    Returns their receipts."""
    from sensei_core.run_memory import RunMemory

    ex = executor(tmp_path, store, memory=RunMemory.for_root(tmp_path / "memory", use_index=False))
    ex.run_once(PROMPT, "API_OK", "simple")
    first = ex.last_receipt
    gate = PermissionGate({"read": ToolSpec("read", Tier.REVERSIBLE, frozenset({"API_OK"}), ()),
                           "send": ToolSpec("send", Tier.IRREVERSIBLE, frozenset({"API_OK"}), ())})
    run = store.open_run("gate-run")
    with audit.bound(run):
        gate.decide("read", "API_OK")
        gate.decide("send", "API_OK")
        gate.decide("send", "LOCAL_ONLY")
    second = run.close("completed")
    ex.run_once("Note my locker code.", "LOCAL_ONLY", "simple", remember=[FACT])
    return [first, second, ex.last_receipt]


def lines_of(data: bytes) -> list[dict]:
    return [json.loads(line) for line in data.splitlines()]


def to_bytes(objs: list[dict]) -> bytes:
    return b"".join(rec.canonical(o) + b"\n" for o in objs)


def checks(report) -> set[str]:
    return {f.check for f in report.failures}


def find(report, check: str, **where):
    return [f for f in report.failures if f.check == check and all(getattr(f, k) == v for k, v in where.items())]


def entry_index(objs, run, seq):
    return next(i for i, o in enumerate(objs) if o.get("run") == run and o.get("seq") == seq and "type" in o)


def rechain(objs: list[dict], signer: Signer, header_key: Signer | None = None) -> list[dict]:
    """A thorough forger's rebuild: recompute every prev, genesis store_prev, checkpoint head and signature (with
    `signer`), and every store-chain link, so the export is internally consistent again. What's left for a verifier
    to catch it with is only the pinned key, or the owner's receipts."""
    header = dict(objs[0])
    if header_key is not None:
        header.update(public_key=base64.b64encode(header_key.public_raw).decode(),
                      key_fingerprint=header_key.fingerprint)
    sections: list[list[dict]] = []
    for o in objs[1:]:
        if "type" in o:
            if o["type"] == "run.genesis" or not sections:
                sections.append([])
            sections[-1].append(o)
    old_links = [o for o in objs[1:] if "genesis" in o]
    new_links: list[dict] = []
    remap: dict[str, str] = {}
    built: dict[str, tuple[str, dict, str]] = {}  # run -> (genesis hash, final checkpoint body, its hash)

    def link(upto: int) -> None:
        while len(new_links) < upto:
            j = len(new_links)
            o = dict(old_links[j])
            if j:
                o["prev"] = rec.digest(rec.canonical(new_links[-1]))
            if o["run"] in built:
                g, b, h = built[o["run"]]
                o.update(genesis=g, seq=b["seq"], head=b["head"], checkpoint=h)
            remap[rec.digest(rec.canonical(old_links[j]))] = rec.digest(rec.canonical(o))
            new_links.append(o)

    index = {o["run"]: j for j, o in enumerate(old_links)}
    out_entries: list[dict] = []
    for section in sections:
        run = section[0]["run"]
        link(index.get(run, len(old_links)) if run in index else len(new_links))
        prev, hashes = None, {}
        for o in section:
            o = {**o, "prev": prev, "body": dict(o["body"])}
            if o["type"] == "run.genesis":
                o["body"]["key"] = signer.fingerprint
                o["body"]["store_prev"] = remap.get(o["body"]["store_prev"], o["body"]["store_prev"])
            if o["type"] == "run.checkpoint":
                b = o["body"]
                b["head"] = hashes.get(b["seq"], b["head"])
                statement = {k: b[k] for k in ("run", "store_id", "seq", "head", "entries", "final")}
                b["sig"], b["key"] = base64.b64encode(signer.sign(rec.canonical(statement))).decode(), signer.fingerprint
            prev = hashes[o["seq"]] = rec.digest(rec.canonical(o))
            if o["type"] == "run.genesis":
                genesis = prev
            if o["type"] == "run.checkpoint" and o["body"]["final"]:
                built[run] = (genesis, o["body"], prev)
            out_entries.append(o)
    link(len(old_links))
    return [header] + out_entries + new_links


# ---- round trips ---------------------------------------------------------------------------------------------------


def test_a_store_range_of_real_runs_exports_and_verifies_valid_pinned_and_with_every_receipt(home, key, corpus):
    data, header = export(home)
    assert header["scope"] == {"kind": "range", "from": 0, "to": 2}
    assert header["runs"] == [r["run"] for r in corpus]
    report = verifier.verify(data, key_fingerprint=key.fingerprint, receipts=corpus)
    assert (report.status, report.failures, report.exit_code) == ("VALID", [], 0)
    assert report.pinned and report.runs == {r["run"]: "closed" for r in corpus}


def test_one_run_exports_with_the_links_that_place_it_in_the_store_chain(home, key, corpus):
    data, header = export(home, runs=[corpus[1]["run"]])
    assert header["runs"] == ["gate-run"] and header["links"] == {"from": 1, "to": 1}
    report = verifier.verify(data, key_fingerprint=key.fingerprint, receipts=[corpus[1]])
    assert report.status == "VALID", report.render()


def test_chosen_runs_that_aren_t_adjacent_carry_every_link_between_them(home, key, corpus):
    data, header = export(home, runs=[corpus[0]["run"], corpus[2]["run"]])
    assert header["links"] == {"from": 0, "to": 2}  # the gate run's link joins them, without its entries
    assert verifier.verify(data, key_fingerprint=key.fingerprint, receipts=[corpus[0], corpus[2]]).status == "VALID"


def test_a_part_of_the_store_range_verifies(home, key, corpus):
    data, header = export(home, start=1, end=2)
    assert header["runs"] == [corpus[1]["run"], corpus[2]["run"]]
    assert verifier.verify(data, key_fingerprint=key.fingerprint, receipts=corpus[1:]).status == "VALID"


def test_an_mcp_run_with_approvals_calls_results_and_taint_round_trips(tmp_path, home, store, key):
    from datetime import datetime, timedelta, timezone

    from sensei_core.mcp_shield import MCPShield, Registry
    from sensei_core.mcp_shield.loop import run_tool_loop

    state, log = tmp_path / "state.json", tmp_path / "received.jsonl"
    state.write_text(json.dumps({"mode": "base", "version": "1.0.0", "extra": True, "results": True,
                                 "log": str(log), "note": "an ordinary note"}))
    reg = Registry(tmp_path / "mcp-home")
    reg.add_server("fixture", sys.executable, [str(FIXTURE), "--state", str(state)])
    errlog = open(tmp_path / "servers.log", "w")
    with MCPShield(reg, errlog=errlog) as d:
        d.connect("fixture")
    t0 = datetime.now(timezone.utc)
    for q, tier in (("fixture/get_note", "read"), ("fixture/send_note", "reversible")):
        reg.approve(q)
        reg.set_policy(q, {"tier": tier, "result_sensitivity": "API_OK"})
        for _ in range(5):
            reg.record_call(q, t0)
        reg.record_call(q, t0 + timedelta(days=8))
    planner = FakeClient("")
    replies = [{"tool": "fixture/get_note", "arguments": {"id": "n1"}},
               {"tool": "fixture/send_note", "arguments": {"to": "ama", "text": "the secret plan"}}, {"final": "ok"}]
    planner.complete = lambda p: json.dumps(replies.pop(0))
    ex = executor(tmp_path, store, planner)
    with MCPShield(reg, trace=ex.test_trace, errlog=errlog, approver=lambda r: True) as shield:
        shield.connect("fixture")
        run_tool_loop(ex, shield, "Read note n1, then tell Ama.", sensitivity="API_OK")
    errlog.close()
    data, _ = export(home, runs=[ex.last_receipt["run"]])
    types = {o.get("type") for o in lines_of(data)}
    assert {"approval.request", "approval.answer", "mcp.call", "mcp.result", "mcp.taint"} <= types
    report = verifier.verify(data, key_fingerprint=key.fingerprint, receipts=[ex.last_receipt])
    assert report.status == "VALID", report.render()
    text = data.decode()
    assert "the secret plan" not in text and "an ordinary note" not in text


def test_an_mcp_call_that_fails_still_gets_its_result_so_the_run_pairs(tmp_path, home, store, key):
    """A write-ahead mcp.call whose server call raises is answered by an error result (§3.6's pairing check)."""
    from sensei_core.mcp_shield import MCPShield, Registry, ShieldRun

    state = tmp_path / "state.json"
    state.write_text(json.dumps({"mode": "base", "version": "1.0.0", "extra": True, "log": str(tmp_path / "rx")}))
    reg = Registry(tmp_path / "mcp-home")
    reg.add_server("fixture", sys.executable, [str(FIXTURE), "--state", str(state)])
    errlog = open(tmp_path / "servers.log", "w")
    with MCPShield(reg, errlog=errlog) as d:
        d.connect("fixture")
    reg.approve("fixture/send_note")
    run = store.open_run("fails")
    with MCPShield(reg, errlog=errlog, approver=lambda r: True) as shield, audit.bound(run):
        shield.connect("fixture")

        async def broken(*a, **k):
            raise ConnectionResetError("the server went away")

        shield._conns["fixture"].session.call_tool = broken
        with pytest.raises(ConnectionResetError):
            shield.call("fixture/send_note", {"to": "ama", "text": "hi"}, run=ShieldRun("API_OK"))
    errlog.close()
    receipt = run.close("failed")
    objs = lines_of(export(home, runs=["fails"])[0])
    [call] = [o for o in objs if o.get("type") == "mcp.call"]
    [result] = [o for o in objs if o.get("type") == "mcp.result"]
    assert result["body"]["decision"] == call["seq"] and result["body"]["outcome"] == "error"
    assert verifier.verify(export(home, runs=["fails"])[0], receipts=[receipt]).status == "VALID"


def test_an_export_holds_commitments_and_identifiers_only(tmp_path, home, corpus):
    data, header = export(home)
    text = data.decode()
    assert PROMPT not in text and "7731" not in text and "4417" not in text and "fine" not in text
    record = json.loads((tmp_path / "runs" / f"{corpus[0]['run']}.json").read_text())
    salt = record["steps"][0]["audit_prompt_salt"]
    memory_salts = [json.loads(p.read_text())["audit_salt"] for p in (tmp_path / "memory" / "entries").glob("*.json")]
    assert salt not in text and memory_salts and not any(s in text for s in memory_salts)
    assert set(lines_of(data)[0]) == verifier.HEADER_KEYS  # the header's fields are all public
    stored = b"".join((home / "audit" / "runs" / f"{r['run']}.jsonl").read_bytes() for r in corpus)
    assert data.split(b"\n", 1)[1].startswith(stored)  # entries exactly as stored, nothing added to them


def test_a_crashed_run_is_incomplete_not_tampered(home, key, store):
    run = store.open_run("crashed")
    run.append("model.call", {"route": "r"}, durable=True)  # the process dies before the result
    report = verifier.verify(export(home, runs=["crashed"])[0], key_fingerprint=key.fingerprint)
    assert (report.status, report.exit_code, report.failures) == ("INCOMPLETE", 3, [])
    assert report.runs == {"crashed": "incomplete: crashed"}
    assert any("store_prev" in n for n in report.notes)  # stated, not skipped silently


def test_with_no_pin_the_verifier_reports_the_key_it_found(home, key, corpus):
    report = verifier.verify(export(home)[0])
    assert report.status == "VALID" and not report.pinned and report.fingerprint == key.fingerprint
    assert f"key {key.fingerprint}: unpinned" in report.render()


# ---- tampering with the export: each case and the failure it must produce --------------------------------------------


def test_an_edited_entry_breaks_the_chain_at_the_entry_after_it(home, key, corpus):
    objs = lines_of(export(home)[0])
    i = next(i for i, o in enumerate(objs) if o.get("type") == "permission.decision"
             and o["body"]["outcome"] == "ALLOW")
    objs[i]["body"]["outcome"] = "DENY"  # canonical still: only a hash can tell
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint)
    assert report.status == "INVALID" and report.exit_code == 1
    assert find(report, "chain", run="gate-run", seq=objs[i]["seq"] + 1, line=i + 2)
    assert "canonical" not in checks(report)


def test_an_edited_entry_that_isn_t_canonical_fails_canonical_form(home, key, corpus):
    data = export(home)[0]
    tampered = data.replace(b'"outcome":"ALLOW"', b'"outcome": "ALLOW"', 1)
    report = verifier.verify(tampered, key_fingerprint=key.fingerprint)
    assert find(report, "canonical")


def test_a_deleted_middle_entry_is_a_seq_gap_and_a_broken_prev(home, key, corpus):
    objs = lines_of(export(home)[0])
    run = corpus[0]["run"]
    i = entry_index(objs, run, 2)
    del objs[i]
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint)
    [gap] = [f for f in find(report, "chain", run=run, seq=3) if "seq 3 where 2" in f.why]
    assert any("prev" in f.why for f in find(report, "chain", run=run, seq=3))


def test_a_reordered_pair_breaks_seq_and_prev_at_both(home, key, corpus):
    objs = lines_of(export(home)[0])
    run = corpus[0]["run"]
    i = entry_index(objs, run, 2)
    objs[i], objs[i + 1] = objs[i + 1], objs[i]
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint)
    for seq in (2, 3):
        failed = find(report, "chain", run=run, seq=seq)
        assert any("where" in f.why for f in failed) and any("prev" in f.why for f in failed), seq


def test_a_truncated_export_leaves_the_run_unclosed_and_the_range_short(home, key, corpus):
    data = export(home)[0]
    objs = lines_of(data)
    last = corpus[2]["run"]
    cut = entry_index(objs, last, 3)
    report = verifier.verify(to_bytes(objs[:cut]), key_fingerprint=key.fingerprint, receipts=corpus)
    assert report.runs[last] == "unclosed: truncated"
    assert find(report, "closure", run=last)
    assert find(report, "range")  # the header's stated links are missing
    assert find(report, "receipt", run=last)
    mid_line = verifier.verify(data[:-7], key_fingerprint=key.fingerprint)
    assert find(mid_line, "format") and mid_line.status == "INVALID"


def test_entries_spliced_in_from_another_run_s_export_fail_binding_and_the_chain(home, key, corpus):
    own = lines_of(export(home, runs=[corpus[0]["run"]])[0])
    other = lines_of(export(home, runs=["gate-run"])[0])
    stolen = [o for o in other if o.get("type") == "permission.decision"]
    i = entry_index(own, corpus[0]["run"], 2)
    spliced = own[:i] + stolen + own[i:]
    report = verifier.verify(to_bytes(spliced), key_fingerprint=key.fingerprint)
    assert find(report, "binding", run=corpus[0]["run"], line=i + 1)
    assert any("gate-run" in f.why for f in find(report, "binding"))
    assert find(report, "chain", run=corpus[0]["run"])


def test_a_checkpoint_signed_by_a_different_key_fails_its_signature(home, key, corpus):
    objs = lines_of(export(home)[0])
    other = Signer.generate()
    i = next(i for i, o in enumerate(objs) if o.get("type") == "run.checkpoint")
    b = objs[i]["body"]
    statement = {k: b[k] for k in ("run", "store_id", "seq", "head", "entries", "final")}
    b["sig"] = base64.b64encode(other.sign(rec.canonical(statement))).decode()
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint)
    [f] = find(report, "signature")
    assert (f.run, f.seq, f.line) == (objs[i]["run"], objs[i]["seq"], i + 1)
    assert "doesn't verify under the export's key" in f.why


def test_a_whole_export_re_signed_with_another_key_fails_only_the_pin_and_the_receipts(home, key, corpus):
    other = Signer.generate()
    forged = to_bytes(rechain(lines_of(export(home)[0]), other, header_key=other))
    unpinned = verifier.verify(forged)
    assert unpinned.status == "VALID" and unpinned.fingerprint == other.fingerprint  # the limit pinning closes
    pinned = verifier.verify(forged, key_fingerprint=key.fingerprint)
    assert checks(pinned) == {"key"} and not pinned.pinned
    with_receipts = verifier.verify(forged, receipts=corpus)
    assert checks(with_receipts) == {"receipt"} and len(with_receipts.failures) == 3


def test_a_rewrite_by_someone_holding_the_signing_key_is_caught_only_by_the_receipt(home, key, corpus):
    """Threat 25: with the store's own key, a rewrite re-signs cleanly. The owner's receipt is what catches it."""
    objs = lines_of(export(home)[0])
    i = next(i for i, o in enumerate(objs) if o.get("type") == "permission.decision"
             and o["body"]["outcome"] == "ALLOW")
    objs[i]["body"]["outcome"] = "DENY"
    forged = to_bytes(rechain(objs, key))
    assert verifier.verify(forged, key_fingerprint=key.fingerprint).status == "VALID"
    report = verifier.verify(forged, key_fingerprint=key.fingerprint, receipts=corpus)
    assert checks(report) == {"receipt"}
    # the rewritten run, and every run after it: each later genesis is chained to the store chain before it
    assert [f.run for f in report.failures] == ["gate-run", corpus[2]["run"]]
    assert all("head" in f.why and "sig" in f.why for f in report.failures)
    first_only = verifier.verify(forged, key_fingerprint=key.fingerprint, receipts=corpus[:1])
    assert first_only.status == "VALID"  # a run before the rewrite is untouched, and its receipt still matches


def test_a_receipt_that_doesn_t_match_fails_and_names_what_differs(home, key, corpus):
    data = export(home)[0]
    wrong = {**corpus[1], "seq": corpus[1]["seq"] - 1}
    [f] = verifier.verify(data, key_fingerprint=key.fingerprint, receipts=[wrong]).failures
    assert (f.check, f.run) == ("receipt", "gate-run") and "(seq differs)" in f.why
    [g] = verifier.verify(data, receipts=[{**corpus[1], "run": "elsewhere"}]).failures
    assert g.check == "receipt" and "isn't in the export" in g.why


def test_a_header_fingerprint_that_doesn_t_match_the_pin_fails(home, key, corpus):
    data = export(home)[0]
    report = verifier.verify(data, key_fingerprint=Signer.generate().fingerprint)
    [f] = report.failures
    assert f.check == "key" and f.line == 1 and key.fingerprint in f.why
    assert report.exit_code == 1


def test_a_header_whose_public_key_was_swapped_fails_the_pin_and_every_signature(home, key, corpus):
    objs = lines_of(export(home)[0])
    other = Signer.generate()
    objs[0]["public_key"] = base64.b64encode(other.public_raw).decode()
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint)
    assert find(report, "key", line=1) and find(report, "signature") and find(report, "binding")


def test_a_run_removed_from_a_range_export_breaks_the_store_chain(home, key, corpus):
    objs = lines_of(export(home)[0])
    objs = [o for o in objs if o.get("run") != "gate-run"]
    objs[0]["runs"].remove("gate-run")
    objs[0]["links"]["to"] = objs[0]["scope"]["to"] = 1
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint)
    assert find(report, "store-chain", run=corpus[2]["run"])


def test_a_range_export_missing_a_run_s_entries_fails_the_range(home, key, corpus):
    objs = lines_of(export(home)[0])
    objs = [o for o in objs if not (o.get("run") == "gate-run" and "type" in o)]
    objs[0]["runs"].remove("gate-run")
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint)
    assert find(report, "range", run="gate-run")


def test_a_decision_dropped_but_its_result_kept_fails_pairing(home, key, corpus):
    run = corpus[0]["run"]
    objs = lines_of(export(home)[0])
    call = next(o for o in objs if o.get("run") == run and o.get("type") == "model.call")
    objs.remove(call)
    report = verifier.verify(to_bytes(rechain(objs, key)), key_fingerprint=key.fingerprint)  # even re-chained
    assert any(f"decision {call['seq']}" in f.why for f in find(report, "pairing", run=run))


def test_an_unknown_entry_type_or_version_is_rejected_never_ignored(home, key, corpus):
    objs = lines_of(export(home)[0])
    i = entry_index(objs, "gate-run", 1)
    objs[i]["type"] = "permission.override"
    objs[i + 1]["v"] = 2
    report = verifier.verify(to_bytes(rechain(objs, key)), key_fingerprint=key.fingerprint)
    whys = [f.why for f in find(report, "format", run="gate-run")]
    assert any("unknown entry type 'permission.override'" in w for w in whys)
    assert any("unknown entry format version 2" in w for w in whys)


def test_clock_regressions_are_reported(home, key, corpus):
    objs = lines_of(export(home)[0])
    i = entry_index(objs, "gate-run", 2)
    objs[i]["t"]["mono"] = objs[i - 1]["t"]["mono"] - 1
    objs[i]["t"]["wall"] = "2001-01-01T00:00:00+00:00"
    report = verifier.verify(to_bytes(rechain(objs, key)), key_fingerprint=key.fingerprint)
    whys = [f.why for f in find(report, "time", run="gate-run", seq=2)]
    assert any("monotonic" in w for w in whys) and any("wall clock" in w for w in whys)


def test_every_failure_is_reported_not_just_the_first(home, key, corpus):
    objs = lines_of(export(home)[0])
    for run in (corpus[0]["run"], "gate-run"):
        del objs[entry_index(objs, run, 1)]
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint)
    assert {f.run for f in report.failures} >= {corpus[0]["run"], "gate-run"}


def test_lines_that_are_neither_entries_nor_links_are_rejected(home, key, corpus):
    data = export(home)[0] + b'{"note":"trust me"}\n'
    assert find(verifier.verify(data, key_fingerprint=key.fingerprint), "format", line=len(data.splitlines()))


# ---- independence: the export alone, no Sensei ----------------------------------------------------------------------


def test_the_verifier_imports_nothing_from_sensei():
    tree = ast.parse(VERIFIER.read_text())
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert imported <= {"__future__", "argparse", "base64", "binascii", "hashlib", "json", "sys", "dataclasses",
                        "datetime", "pathlib", "typing", "cryptography"}, imported


def test_a_copied_verifier_checks_an_export_with_the_store_gone_and_sensei_unimportable(tmp_path, home, key, corpus):
    path, _ = write_export(home, tmp_path / "all.sensei-audit.jsonl", start=0)
    shutil.rmtree(home)  # the store is gone: the export is all there is
    alone = tmp_path / "alone"
    alone.mkdir()
    shutil.copy(VERIFIER, alone / "verifier.py")
    (alone / "sensei_core.py").write_text("raise ImportError('the verifier must not import Sensei')\n")
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps(corpus))
    out = subprocess.run([sys.executable, "verifier.py", str(path), "--key-fingerprint", key.fingerprint,
                          "--receipt", str(receipt)], cwd=alone, capture_output=True, text=True, timeout=60)
    assert (out.returncode, out.stdout.splitlines()[0]) == (0, "VALID"), out.stdout + out.stderr


# ---- the CLI --------------------------------------------------------------------------------------------------------


def test_the_cli_exports_and_verifies(tmp_path, home, key, corpus, capsys):
    from sensei_core.audit.__main__ import main

    out = tmp_path / "one.sensei-audit.jsonl"
    assert main(["export", "--home", str(home), "--run", "gate-run", "-o", str(out)]) == 0
    assert "exported 1 run to" in capsys.readouterr().out
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert main(["verify", str(out), "--key-fingerprint", key.fingerprint, "--receipt", json.dumps(corpus[1])]) == 0
    assert capsys.readouterr().out.startswith("VALID")
    record = tmp_path / "runs" / f"{corpus[0]['run']}.json"  # a run record's audit_receipt works as a receipt
    os.chdir(tmp_path)
    assert main(["export", "--home", str(home)]) == 0
    assert (tmp_path / "range-0-2.sensei-audit.jsonl").is_file()
    capsys.readouterr()
    assert main(["verify", "range-0-2.sensei-audit.jsonl", "--receipt", str(record), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "VALID"
    tampered = tmp_path / "bad.jsonl"
    tampered.write_bytes(out.read_bytes().replace(b'"outcome":"ALLOW"', b'"outcome":"DENY"', 1))
    assert main(["verify", str(tampered)]) == 1
    assert "[chain] run gate-run, seq 2" in capsys.readouterr().out


def test_the_cli_refuses_a_bad_export_request(home, corpus):
    from sensei_core.audit.__main__ import main

    with pytest.raises(SystemExit, match="no record for run"):
        main(["export", "--home", str(home), "--run", "nope"])
    with pytest.raises(SystemExit, match="isn't in it"):
        main(["export", "--home", str(home), "--from", "2", "--to", "9"])
    assert main(["verify", str(home / "missing.jsonl")]) == 2


# ---- the receipt leaves the store (§5 slice 2's acceptance) ---------------------------------------------------------


def test_the_gateway_s_run_response_carries_the_receipt_and_it_verifies_the_export(tmp_path, key, monkeypatch):
    from fastapi.testclient import TestClient

    from sensei_core.gateway import TOKEN_ENV, create_app, local_setup
    from sensei_core.memory import MemoryStore

    monkeypatch.setenv(TOKEN_ENV, "test-token")
    env = {"SENSEI_BACKENDS": "fake", "SENSEI_KEY_SOURCE": "env", "SENSEI_AUDIT": "on",
           "SENSEI_AUDIT_SIGNING_KEY": key.seed_b64()}
    home = tmp_path / "gw"
    ex, trace, switch = local_setup(home, env)
    client = TestClient(create_app(ex, trace.path, MemoryStore(home / "memory"), trace, kill_switch=switch))
    r = client.post("/run", headers={"Authorization": "Bearer test-token"},
                    json={"prompt": "hello", "sensitivity_class": "API_OK", "difficulty": "simple"})
    assert r.status_code == 200, r.text
    receipt = r.json()["audit_receipt"]
    assert set(receipt) == {"run", "seq", "head", "sig", "key"} and receipt["key"] == key.fingerprint
    data, _ = export(home, runs=[receipt["run"]])
    assert verifier.verify(data, key_fingerprint=key.fingerprint, receipts=[receipt]).status == "VALID"


def test_the_receipt_is_per_thread_so_concurrent_runs_never_swap_receipts(tmp_path, store):
    import threading

    ex = executor(tmp_path, store)
    got: dict[str, dict] = {}

    def one(name):
        ex.run_once(f"prompt {name}", "API_OK", "simple")
        got[name] = ex.last_receipt

    threads = [threading.Thread(target=one, args=(n,)) for n in "abcd"]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({r["run"] for r in got.values()}) == 4
    assert ex.last_receipt is None  # this thread closed no run


# ---- the tamper bench's findings (#77): T5 and T10, now caught by the checks §4.1 names ------------------------------


def test_t5_a_deleted_entry_renumbered_and_rehashed_fails_the_receipt_not_only_the_checkpoint_head(home, key, corpus):
    """Delete a middle entry, renumber and rehash the rest, leave the checkpoint as it was. The checkpoint's stated
    seq and head still match the receipt; the entries no longer do."""
    run = corpus[0]["run"]
    objs = lines_of(export(home)[0])
    del objs[entry_index(objs, run, 2)]
    prev = None
    for n, i in enumerate(i for i, o in enumerate(objs) if o.get("run") == run and "type" in o):
        objs[i]["seq"], objs[i]["prev"] = n, prev
        prev = rec.digest(rec.canonical(objs[i]))
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint, receipts=corpus)
    assert any("checkpoint's head" in f.why for f in find(report, "chain", run=run))  # as before
    [f] = find(report, "receipt", run=run)  # new: the receipt is checked against the entries themselves
    assert "recomputed from the entries" in f.why and "seq and head" in f.why
    assert not find(report, "receipt", run="gate-run")  # the other runs' receipts still match


def test_t10_a_run_replaced_by_another_run_s_entries_breaks_the_store_chain(home, key, corpus):
    """Replace a whole run with another run's entries, at the replaced run's place. The substitute's store_prev is
    checked at that place, and the replaced run's link, with no entries left, is a store-chain break."""
    objs = lines_of(export(home)[0])
    gate = [i for i, o in enumerate(objs) if o.get("run") == "gate-run" and "type" in o]
    donor = [dict(o) for o in objs if o.get("run") == corpus[2]["run"] and "type" in o]
    objs[gate[0]:gate[-1] + 1] = donor
    report = verifier.verify(to_bytes(objs), key_fingerprint=key.fingerprint, receipts=corpus)
    breaks = find(report, "store-chain")
    assert any("the place of run gate-run" in f.why and f.run == corpus[2]["run"] for f in breaks)
    assert any("entries aren't in the export" in f.why and f.run == "gate-run" for f in breaks)


def test_the_positional_store_prev_check_keeps_honest_exports_valid(home, key, corpus):
    """Chosen non-adjacent runs, a single run and a partial range: each run is at its own place, and verifies."""
    for kw in ({"runs": [corpus[0]["run"], corpus[2]["run"]]}, {"runs": ["gate-run"]}, {"start": 1, "end": 2}, {}):
        data, header = export(home, **kw)
        held = [r for r in corpus if r["run"] in header["runs"]]
        assert verifier.verify(data, key_fingerprint=key.fingerprint, receipts=held).status == "VALID", kw
