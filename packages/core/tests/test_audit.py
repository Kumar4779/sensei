"""Audit Trail slice 1 (#70): the record and its writer, signing, receipts, and the core and MCPShield wiring.

Every test uses a temp SENSEI_HOME and a generated test key. Nothing touches the real store or the real Keychain:
the Keychain path is exercised through an injected runner, and SENSEI_KEY_SOURCE is pinned to env in every test.
"""

import base64
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from sensei_core import audit
from sensei_core.audit import chain as rec
from sensei_core.audit.keys import AuditKeyError, Signer, load_signer, store_in_keychain
from sensei_core.config import load_models
from sensei_core.executor import Executor
from sensei_core.permissions import Outcome, PermissionGate, Tier, ToolSpec
from sensei_core.router import FakeClient, Router
from sensei_core.runs import RunStore
from sensei_core.trace import TraceWriter, read_events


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
def store(tmp_path, key):
    return audit.AuditStore(tmp_path / "home", key)


def lines(path):
    return Path(path).read_bytes().splitlines()


def entries(path):
    return [json.loads(l) for l in lines(path)]


def closed_run(store, n=5):
    run = store.open_run("r1", {"task_family": "test"})
    for i in range(n):
        run.append("test.event", {"i": i})
    return run, run.close("completed")


# ---- the chain ---------------------------------------------------------------------------------------------------


def test_a_run_s_chain_verifies_and_its_receipt_matches_the_stored_head(store, key):
    run, receipt = closed_run(store)
    assert rec.verify_run(run.path, key.public_raw, receipt) == []
    es = entries(run.path)
    assert [e["type"] for e in es] == ["run.genesis"] + ["test.event"] * 5 + ["run.closed", "run.checkpoint"]
    assert [e["seq"] for e in es] == list(range(8)) and es[0]["prev"] is None
    final = es[-1]["body"]
    assert receipt == {"run": "r1", "seq": 6, "head": rec.digest(lines(run.path)[6]), "sig": final["sig"],
                       "key": key.fingerprint}
    assert all(set(e["t"]) == {"wall", "mono", "pid"} for e in es)  # D8: both clocks, beside the order


def test_entries_are_canonical_and_each_commits_to_its_predecessor(store):
    run, _ = closed_run(store)
    raw = lines(run.path)
    for prev, line in zip(raw, raw[1:]):
        e = json.loads(line)
        assert rec.canonical(e) == line and e["prev"] == "sha256:" + hashlib.sha256(prev).hexdigest()


def test_a_hand_edited_entry_breaks_the_chain(store, key):
    run, receipt = closed_run(store)
    raw = lines(run.path)
    e = json.loads(raw[3])
    e["body"]["i"] = 99
    raw[3] = rec.canonical(e)
    run.path.write_bytes(b"\n".join(raw) + b"\n")
    problems = rec.verify_run(run.path, key.public_raw, receipt)
    assert "line 4: prev doesn't match the entry before it" in problems


def test_a_hand_edited_entry_that_isn_t_canonical_is_caught_too(store, key):
    run, _ = closed_run(store)
    raw = lines(run.path)
    raw[2] = raw[2].replace(b'"i":1', b'"i": 1')
    run.path.write_bytes(b"\n".join(raw) + b"\n")
    assert "line 2: not in canonical form" in rec.verify_run(run.path, key.public_raw)


def test_a_deleted_entry_breaks_the_chain(store, key):
    run, receipt = closed_run(store)
    raw = lines(run.path)
    del raw[3]
    run.path.write_bytes(b"\n".join(raw) + b"\n")
    problems = rec.verify_run(run.path, key.public_raw, receipt)
    assert "line 3: seq 4 out of order (expected 3)" in problems and "line 3: prev doesn't match the entry before it" in problems


def test_reordered_entries_break_the_chain(store, key):
    run, receipt = closed_run(store)
    raw = lines(run.path)
    raw[2], raw[3] = raw[3], raw[2]
    run.path.write_bytes(b"\n".join(raw) + b"\n")
    problems = rec.verify_run(run.path, key.public_raw, receipt)
    assert any("out of order" in p for p in problems) and any("prev doesn't match" in p for p in problems)


def test_a_truncated_run_is_unclosed(store, key):
    run, _ = closed_run(store)
    raw = lines(run.path)
    run.path.write_bytes(b"\n".join(raw[:4]) + b"\n")
    assert rec.verify_run(run.path, key.public_raw) == ["the run has no final checkpoint (unclosed)"]


def test_a_rehashed_forgery_fails_the_checkpoint(store, key):
    """Edit an entry and recompute every later hash: the signed checkpoint no longer covers the head."""
    run, receipt = closed_run(store)
    es = entries(run.path)
    es[2]["body"]["i"] = 42
    out, prev = [], None
    for e in es:
        e["prev"] = prev
        data = rec.canonical(e)
        out.append(data)
        prev = rec.digest(data)
    run.path.write_bytes(b"\n".join(out) + b"\n")
    problems = rec.verify_run(run.path, key.public_raw, receipt)
    assert any("checkpoint head doesn't match" in p for p in problems)


# ---- signing ---------------------------------------------------------------------------------------------------------


def test_checkpoint_signatures_verify_against_the_store_key_and_fail_against_any_other(store, key):
    run, _ = closed_run(store)
    assert rec.verify_run(run.path, store.public_raw) == []
    other = Signer.generate()
    problems = rec.verify_run(run.path, other.public_raw)
    assert problems == ["line 7: checkpoint signature doesn't verify under the store's key"]
    b = entries(run.path)[-1]["body"]
    statement = {k: b[k] for k in ("run", "store_id", "seq", "head", "entries", "final")}
    sig = base64.b64decode(b["sig"])
    assert audit.keys.verify(key.public_raw, rec.canonical(statement), sig)
    assert not audit.keys.verify(other.public_raw, rec.canonical(statement), sig)


def test_a_receipt_that_doesn_t_match_is_caught(store, key):
    run, receipt = closed_run(store)
    assert rec.verify_run(run.path, key.public_raw, {**receipt, "head": "sha256:" + "0" * 64}) == [
        "the receipt doesn't match the run's final checkpoint"]


def test_a_long_run_is_checkpointed_at_least_every_256_entries(store, key):
    run = store.open_run("long")
    for i in range(600):
        run.append("test.event", {"i": i})
    run.close("completed")
    checkpoints = [e for e in entries(run.path) if e["type"] == "run.checkpoint"]
    assert [c["body"]["final"] for c in checkpoints] == [False, False, True]
    assert all(b - a <= 257 for a, b in zip([0] + [c["seq"] for c in checkpoints], [c["seq"] for c in checkpoints]))
    assert rec.verify_run(run.path, key.public_raw) == []
    assert len(lines(store.checkpoints_path)) == 3


def test_checkpoints_genesis_and_durable_entries_are_fsynced(store, monkeypatch):
    synced = []
    real = os.fsync
    monkeypatch.setattr(rec.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    run = store.open_run("d")
    assert len(synced) == 1  # the genesis
    run.append("buffered", {})
    assert len(synced) == 1
    run.append("gated", {}, durable=True)
    assert len(synced) == 2
    run.close("completed")
    assert len(synced) >= 5  # run.closed, the checkpoint entry, checkpoints.jsonl, the store chain


# ---- the store ---------------------------------------------------------------------------------------------------------


def test_the_store_chain_links_runs_and_a_broken_one_refuses_to_open(tmp_path, key):
    store = audit.AuditStore(tmp_path / "home", key)
    first = store.open_run("a")
    first.close("completed")
    second = store.open_run("b")
    assert entries(second.path)[0]["body"]["store_prev"] == store.chain_head()
    second.close("completed")
    chain = [json.loads(l) for l in lines(store.chain_path)]
    assert chain[0]["prev"] is None and chain[1]["prev"] == rec.digest(lines(store.chain_path)[0])
    assert rec.verify_store_chain(store.chain_path) == []
    raw = lines(store.chain_path)
    store.chain_path.write_bytes(raw[1] + b"\n")  # the first run's link removed
    with pytest.raises(audit.AuditError, match="chain is broken"):
        audit.AuditStore(tmp_path / "home", key)


def test_the_store_is_owner_only_and_names_its_key(store, key):
    assert (store.dir.stat().st_mode & 0o777) == 0o700
    run, _ = closed_run(store)
    assert (run.path.stat().st_mode & 0o777) == 0o600
    assert store.meta["key_fingerprint"] == key.fingerprint


def test_a_store_refuses_another_key_and_a_missing_one(tmp_path, key):
    audit.AuditStore(tmp_path / "home", key)
    with pytest.raises(audit.AuditError, match="isn't this store's"):
        audit.AuditStore(tmp_path / "home", Signer.generate())
    with pytest.raises(audit.AuditError, match="needs its signing key"):
        audit.AuditStore(tmp_path / "fresh", None)
    keyless = audit.AuditStore(tmp_path / "home", None)  # an existing store, its key missing: no run opens
    with pytest.raises(audit.AuditError, match="signing key is missing"):
        keyless.open_run("r")


def test_a_run_id_is_written_once(store):
    store.open_run("r").close("completed")
    with pytest.raises(audit.AuditError, match="already has a record"):
        store.open_run("r")


def test_bodies_are_redacted(store):
    run = store.open_run("s")
    run.append("test.event", {"note": "key sk-abcdefghijklmnop"})
    assert "sk-abcdefghijklmnop" not in run.path.read_text()


# ---- commitments (D6) ------------------------------------------------------------------------------------------------


def test_a_commitment_opens_only_with_its_salt_and_is_never_a_plain_digest():
    c, salt = audit.commit("0000")
    assert rec.opens(c, "0000", salt) and not rec.opens(c, "0001", salt)
    assert c["c"] != "sha256:" + hashlib.sha256(b"0000").hexdigest()
    assert audit.commit("0000")[0]["c"] != c["c"]  # a fresh salt each time: equal content isn't linkable


# ---- keys (D2) ---------------------------------------------------------------------------------------------------------


def test_the_key_comes_from_the_environment_only_when_chosen(monkeypatch, key):
    assert load_signer() is None  # env chosen, nothing set: no key, and no fallback to the Keychain
    monkeypatch.setenv("SENSEI_AUDIT_SIGNING_KEY", key.seed_b64())
    assert load_signer().fingerprint == key.fingerprint
    monkeypatch.setenv("SENSEI_AUDIT_SIGNING_KEY", "not base64!")
    with pytest.raises(AuditKeyError):
        load_signer()


def test_the_keychain_is_the_default_source_and_is_read_through_the_broker(monkeypatch, key):
    import sensei_core.credentials as credentials

    monkeypatch.setenv("SENSEI_KEY_SOURCE", "keychain")
    asked = []
    monkeypatch.setattr(credentials, "keychain_secret", lambda service, *a, **k: (asked.append(service), key.seed_b64())[1])
    assert load_signer().fingerprint == key.fingerprint and asked == ["sensei-audit-signing-key"]


def test_storing_the_key_keeps_it_out_of_process_arguments(monkeypatch, key):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/security")
    calls = []

    class Done:
        returncode = 0

    store_in_keychain(key, runner=lambda argv, **kw: (calls.append((argv, kw["input"])), Done())[1])
    [(argv, stdin)] = calls
    assert argv == ["/usr/bin/security", "-i"] and key.seed_b64() not in " ".join(argv)
    assert "-s sensei-audit-signing-key" in stdin and key.seed_b64() in stdin


def test_the_signer_never_shows_its_key(key):
    assert key.seed_b64() not in repr(key) and key.fingerprint in repr(key)


def test_the_cli_prints_an_env_key_and_its_fingerprint(capsys, monkeypatch):
    from sensei_core.audit.__main__ import main

    main(["init", "--env"])
    out = capsys.readouterr()
    seed = out.out.strip().removeprefix("SENSEI_AUDIT_SIGNING_KEY=")
    monkeypatch.setenv("SENSEI_AUDIT_SIGNING_KEY", seed)
    main(["key"])
    assert capsys.readouterr().out.strip() == Signer(base64.b64decode(seed)).fingerprint


# ---- wiring: core runs (D3) ------------------------------------------------------------------------------------------


def executor(tmp_path, store, client=None, **kw):
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="gateway", session_id="s")
    c = client or FakeClient("fine")
    from sensei_core.egress import EgressLog

    return Executor(Router(load_models(), trace=trace), {"local_private": c, "cheap_api": c, "frontier_api": c},
                    trace=trace, audit=store, runs=RunStore(tmp_path / "runs"), egress=EgressLog(tmp_path / "egress.jsonl"),
                    **kw), trace


def run_entries(store, receipt):
    return entries(store.runs_dir / f"{receipt['run']}.jsonl")


def test_a_core_run_writes_its_model_call_result_and_spend_under_its_own_run_id(tmp_path, store, key):
    ex, trace = executor(tmp_path, store)
    ex.run_once("What is genmaicha? (private wording)", "API_OK", "simple")
    receipt = ex.last_receipt
    es = run_entries(store, receipt)
    types = [e["type"] for e in es]
    assert types[:2] == ["run.genesis", "model.call"]
    assert {"model.result", "spend.charge", "egress.call", "run.closed", "run.checkpoint"} <= set(types)
    run_id = next(e["payload"]["run_id"] for e in read_events(trace.path) if e["event_type"] == "run_opened")
    assert receipt["run"] == run_id and all(e["run"] == run_id for e in es)  # the Executor's id, not the trace's
    call = next(e for e in es if e["type"] == "model.call")
    assert next(e for e in es if e["type"] == "model.result")["body"]["decision"] == call["seq"]
    assert next(e for e in es if e["type"] == "spend.charge")["body"]["decision"] == call["seq"]
    assert rec.verify_run(store.runs_dir / f"{run_id}.jsonl", key.public_raw, receipt) == []
    record = json.loads((tmp_path / "runs" / f"{run_id}.json").read_text())
    assert record["audit_receipt"] == receipt
    text = (store.runs_dir / f"{run_id}.jsonl").read_text()
    assert "genmaicha" not in text and "fine" not in text  # neither the prompt nor the reply
    plain = hashlib.sha256(b"What is genmaicha? (private wording)").hexdigest()
    assert plain not in text  # the trace's plain prompt digest isn't copied (§3.4)
    salt = record["steps"][0]["audit_prompt_salt"]  # the salt lives in the run record (§3.4)
    assert rec.opens(call["body"]["prompt"], "What is genmaicha? (private wording)", salt)


def test_the_trace_is_unchanged_by_the_record(tmp_path, key):
    plain, _ = executor(tmp_path / "a", None)
    audited, _ = executor(tmp_path / "b", audit.AuditStore(tmp_path / "home", key))
    for ex in (plain, audited):
        ex.run_once("hello", "API_OK", "simple")
    kinds = [[e["event_type"] for e in read_events(p)] for p in (tmp_path / "a" / "trace.jsonl",
                                                                  tmp_path / "b" / "trace.jsonl")]
    assert kinds[0] == kinds[1]


def test_no_record_no_action_a_failed_append_stops_the_model_call(tmp_path, store, monkeypatch):
    client = FakeClient("fine")
    ex, trace = executor(tmp_path, store, client)
    real = rec._append

    def failing(path, data, durable):
        if b'"model.call"' in data:
            raise OSError("disk full")
        return real(path, data, durable)

    monkeypatch.setattr(rec, "_append", failing)
    with pytest.raises(audit.AuditError):
        ex.run_once("hello", "API_OK", "simple")
    assert client.prompts == []  # the model was never called


def test_a_run_whose_key_is_missing_is_refused_at_open(tmp_path, key):
    audit.AuditStore(tmp_path / "home", key)
    client = FakeClient("fine")
    ex, trace = executor(tmp_path, audit.AuditStore(tmp_path / "home", None), client)
    with pytest.raises(audit.AuditError, match="signing key is missing"):
        ex.run_once("hello", "API_OK", "simple")
    assert client.prompts == []
    assert any(e["event_type"] == "run_refused" for e in read_events(trace.path))


def test_a_spend_halt_is_recorded(tmp_path, store):
    from sensei_core.executor import BudgetExceeded

    ex, _ = executor(tmp_path, store)
    with pytest.raises(BudgetExceeded):
        ex.run_once("x" * 4000, "API_OK", "simple", max_cost_usd=0.0)
    es = run_entries(store, ex.last_receipt)
    [halt] = [e for e in es if e["type"] == "spend.halt"]
    assert halt["body"]["halt"] == "BudgetExceeded"


def test_permission_decisions_are_written_ahead_and_a_failed_append_denies(store, monkeypatch):
    gate = PermissionGate({"t": ToolSpec("t", Tier.REVERSIBLE, frozenset({"API_OK"}), ())})
    run = store.open_run("g")
    with audit.bound(run):
        assert gate.decide("t", "API_OK").outcome is Outcome.ALLOW
        monkeypatch.setattr(rec, "_append", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
        denied = gate.decide("t", "API_OK")
    assert denied.outcome is Outcome.DENY and "no record, no action" in denied.reason
    [d] = [e for e in entries(run.path) if e["type"] == "permission.decision"]
    assert (d["body"]["tool"], d["body"]["tier"], d["body"]["outcome"]) == ("t", "reversible", "ALLOW")
    assert gate.decide("t", "API_OK").outcome is Outcome.ALLOW  # outside a run: nothing to write, as before


# ---- wiring: memory (D6: deletion stays provable) -----------------------------------------------------------------


def test_a_memory_write_is_a_commitment_whose_salt_dies_with_the_fact(tmp_path, store):
    from sensei_core.run_memory import RunMemory

    memory = RunMemory.for_root(tmp_path / "memory", use_index=False)
    ex, _ = executor(tmp_path, store, memory=memory)
    ex.run_once("Note my locker code.", "LOCAL_ONLY", "simple", remember=["The locker code is 4417"])
    es = run_entries(store, ex.last_receipt)
    [w] = [e for e in es if e["type"] == "memory.write"]
    entry_path = tmp_path / "memory" / "entries" / f"{w['body']['entry_id']}.json"
    entry = json.loads(entry_path.read_text())
    assert rec.opens(w["body"]["fact"], "The locker code is 4417", entry["audit_salt"])  # the owner can prove it
    assert "4417" not in (store.runs_dir / f"{ex.last_receipt['run']}.jsonl").read_text()
    memory.store.delete(entry["id"])
    leftover = [p for p in (tmp_path / "memory").rglob("*") if p.is_file() and entry["audit_salt"] in p.read_text()]
    assert leftover == [] and entry["audit_salt"] not in "".join(p.read_text() for p in store.dir.rglob("*.jsonl"))


# ---- wiring: MCPShield (D3) ------------------------------------------------------------------------------------------


FIXTURE = Path(__file__).with_name("mcp_fixture_server.py")


def test_an_mcp_loop_records_decisions_approvals_calls_results_and_taint_under_the_run(tmp_path, store, key):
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
    ex, trace = executor(tmp_path, store, planner)
    with MCPShield(reg, trace=trace, errlog=errlog, approver=lambda r: True) as shield:
        shield.connect("fixture")
        run_tool_loop(ex, shield, "Read note n1, then tell Ama.", sensitivity="API_OK")
    errlog.close()
    es = run_entries(store, ex.last_receipt)
    types = [e["type"] for e in es]
    for kind in ("permission.decision", "mcp.decision", "mcp.call", "mcp.result", "mcp.taint", "approval.request",
                 "approval.answer", "model.call"):
        assert kind in types, kind
    calls = [e for e in es if e["type"] == "mcp.call"]
    results = [e for e in es if e["type"] == "mcp.result"]
    assert [r["body"]["decision"] for r in results] == [c["seq"] for c in calls]
    assert set(calls[1]["body"]["arguments"]) == {"to", "text"}  # names and commitments, never values
    request = next(e for e in es if e["type"] == "approval.request")
    answer = next(e for e in es if e["type"] == "approval.answer")
    assert answer["body"]["decision"] == request["seq"] and request["seq"] < calls[1]["seq"]
    assert request["body"]["reasons"][0].startswith("taint: mcp:fixture/get_note")
    text = (store.runs_dir / f"{ex.last_receipt['run']}.jsonl").read_text()
    assert "the secret plan" not in text and "an ordinary note" not in text
    assert rec.verify_run(store.runs_dir / f"{ex.last_receipt['run']}.jsonl", key.public_raw, ex.last_receipt) == []


def test_an_mcp_call_whose_record_fails_never_reaches_the_server(tmp_path, store, monkeypatch):
    from sensei_core.mcp_shield import MCPShield, Registry, ShieldRefusal, ShieldRun

    state, log = tmp_path / "state.json", tmp_path / "received.jsonl"
    state.write_text(json.dumps({"mode": "base", "version": "1.0.0", "extra": True, "log": str(log)}))
    reg = Registry(tmp_path / "mcp-home")
    reg.add_server("fixture", sys.executable, [str(FIXTURE), "--state", str(state)])
    errlog = open(tmp_path / "servers.log", "w")
    with MCPShield(reg, errlog=errlog) as d:
        d.connect("fixture")
    reg.approve("fixture/send_note")
    real = rec._append
    monkeypatch.setattr(rec, "_append", lambda p, data, durable: (_ for _ in ()).throw(OSError("full"))
                        if b'"mcp.call"' in data else real(p, data, durable))
    run = store.open_run("m")
    with MCPShield(reg, errlog=errlog, approver=lambda r: True) as shield, audit.bound(run):
        shield.connect("fixture")
        with pytest.raises(ShieldRefusal, match="no record, no action"):
            shield.call("fixture/send_note", {"to": "ama", "text": "hi"}, run=ShieldRun("API_OK"))
    errlog.close()
    assert not log.exists() or "send_note" not in log.read_text()


def test_http_mcp_egress_exchanges_land_in_the_run_that_caused_them(tmp_path, store):
    """The egress log carries no run id; the record ties each exchange to its run, from the shield's own thread."""
    import socket
    import subprocess
    import time as time_

    from sensei_core.egress import EgressLog, load_egress_policy
    from sensei_core.mcp_shield import MCPShield, Registry, ShieldRun

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"mode": "base", "version": "1.0.0", "log": str(tmp_path / "rx.jsonl")}))
    proc = subprocess.Popen([sys.executable, str(FIXTURE), "--state", str(state), "--http", str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(400):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time_.sleep(0.05)
        url = f"http://127.0.0.1:{port}/mcp"
        policy_path = tmp_path / "egress.toml"
        policy_path.write_text(f'mode = "enforce"\n\n[[destination]]\nbackend = "mcp:web"\npurpose = "t"\n'
                               f'url = "{url}"\nlocal = true\n')
        policy = load_egress_policy(policy_path)
        reg = Registry(tmp_path / "mcp-home")
        reg.add_http_server("web", url)
        kw = dict(egress_policy=policy, egress_log=EgressLog(tmp_path / "egress.jsonl", policy))
        with MCPShield(reg, **kw) as d:
            d.connect("web")
        reg.approve("web/lookup")
        reg.set_policy("web/lookup", {"tier": "read", "result_sensitivity": "API_OK"})
        run = store.open_run("h")
        with MCPShield(reg, approver=lambda r: True, **kw) as shield:
            shield.connect("web")  # outside the run: not recorded
            with audit.bound(run):
                shield.call("web/lookup", {"topic": "tea"}, run=ShieldRun("API_OK"))
        run.close("completed")
    finally:
        proc.kill()
        proc.wait()
    exchanges = [e for e in entries(run.path) if e["type"] == "egress.exchange"]
    assert exchanges and all(e["run"] == "h" and e["body"]["backend"] == "mcp:web" for e in exchanges)
    assert all("request_sha256" not in e["body"] for e in exchanges)  # no plain digest copied


# ---- the gateway: an explicit opt-in -------------------------------------------------------------------------------


def test_the_gateway_records_only_when_told_to(tmp_path, key):
    from sensei_core.gateway import GatewayConfigError, local_setup

    env = {"SENSEI_BACKENDS": "fake", "SENSEI_KEY_SOURCE": "env"}
    ex, _, _ = local_setup(tmp_path / "off", env)
    assert ex.audit is None
    ex, _, _ = local_setup(tmp_path / "on", {**env, "SENSEI_AUDIT": "on", "SENSEI_AUDIT_SIGNING_KEY": key.seed_b64()})
    assert ex.audit is not None and ex.audit.meta["key_fingerprint"] == key.fingerprint
    with pytest.raises(audit.AuditError, match="needs its signing key"):
        local_setup(tmp_path / "nokey", {**env, "SENSEI_AUDIT": "on"})
    with pytest.raises(GatewayConfigError):
        local_setup(tmp_path / "bad", {**env, "SENSEI_AUDIT": "yes"})
