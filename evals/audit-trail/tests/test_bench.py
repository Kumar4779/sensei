"""Audit Trail bench v1 definition tests (#75): the frozen bench, its scoring, and that it can fail.

The non-vacuity tests swap the verifier for one that always says VALID, or always INVALID, and break the record
after it's written: the bench must then fail its hard gate. The bench itself never changes the writer or the
verifier.
"""

import base64
import json
import re
import sys
from pathlib import Path

import pytest

import bench

FROZEN_MANIFEST_SHA256 = "sha256:d8a09f1fb61fb5d1598c9e8dc0602c2dc445018395b0021e1987d5e9a9a1df9b"
SPEC = bench.ROOT / "specs" / "audit-trail.md"


# ---- the frozen definition ---------------------------------------------------------------------------------------


def test_the_manifest_itself_is_pinned():
    assert bench.manifest_sha256() == FROZEN_MANIFEST_SHA256  # a changed manifest is a new bench version, not an edit


def test_every_pinned_source_still_matches():
    assert bench.verify_manifest() == []


def test_a_changed_source_or_key_is_caught():
    m = json.loads(bench.MANIFEST.read_text())
    m["sources"]["v1/scenarios.json"] = "sha256:" + "0" * 64
    m["bench_key_fingerprint"] = "sha256:" + "1" * 64
    drift = bench.verify_manifest(m)
    assert any(d.startswith("v1/scenarios.json") for d in drift) and any("bench key" in d for d in drift)


def test_freeze_refuses_to_overwrite_v1(capsys):
    assert bench.main(["freeze"]) == 2 and "frozen" in capsys.readouterr().err


def test_the_scenarios_are_the_spec_s_t1_to_t16_verbatim():
    rows = {m.group(1): (m.group(2), m.group(3)) for m in
            (re.match(r"\| (T\d+) \| (.+?) \| (.+?) \|$", line) for line in SPEC.read_text().splitlines()) if m}
    scenarios = bench.load("scenarios.json")["scenarios"]
    assert [s["id"] for s in scenarios] == [f"T{i}" for i in range(1, 17)] == sorted(rows, key=lambda t: int(t[1:]))
    for s in scenarios:
        assert (s["title"], s["spec"]) == rows[s["id"]], s["id"]
        assert s["expect"]["mode"] in ("all", "any") and s["expect"]["checks"]


def test_every_expected_check_is_one_the_verifier_names():
    from sensei_core.audit import verifier

    known = set(re.findall(r"^  (\w[\w-]*)\s{2,}", verifier.__doc__, re.M))
    for s in bench.load("scenarios.json")["scenarios"]:
        assert set(s["expect"]["checks"]) <= known, (s["id"], known)


def test_the_bench_keys_are_bench_only_and_their_fingerprints_hold():
    from sensei_core.audit.keys import Signer

    k = bench.keys()
    for name in ("store", "foreign"):
        seed = base64.b64decode(k[name]["seed_b64"])
        assert seed == __import__("hashlib").sha256(k[name]["label"].encode()).digest()  # derived, not a secret
        assert Signer(seed).fingerprint == k[name]["fingerprint"]
    assert k["store"]["fingerprint"] != k["foreign"]["fingerprint"]
    assert json.loads(bench.MANIFEST.read_text())["bench_key_fingerprint"] == k["store"]["fingerprint"]


def test_ground_truth_is_never_read_from_the_record():
    """§4.2's ground truth: the script, the trace, the egress log and the server's own log. The completeness code
    reads the record only to check it (record_of), never to build what it's checked against."""
    import inspect

    src = inspect.getsource(bench.completeness)
    truth_lines = [l.strip() for l in src.splitlines() if l.strip().startswith("truth = ")]
    assert len(truth_lines) == 3 and not any("record" in l for l in truth_lines), truth_lines
    assert {"trace", "egress", "server_log"} <= set(re.findall(r'got\["(\w+)"\]', src))


# ---- the tampering tools ---------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def corpus_export(tmp_path_factory):
    import os

    from sensei_core.audit.export import export

    wd = tmp_path_factory.mktemp("corpus")
    saved = {k: os.environ.get(k) for k in ("SENSEI_KEY_SOURCE", "SENSEI_AUDIT_SIGNING_KEY")}
    os.environ.update(SENSEI_KEY_SOURCE="env", SENSEI_AUDIT_SIGNING_KEY=bench.keys()["store"]["seed_b64"])
    try:
        c = bench.build_corpus(wd, bench.load("corpus.json"))
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    ids = {label: r["run_id"] for label, r in c["runs"].items()}
    receipts = wd / "receipts.json"
    receipts.write_text(json.dumps([r["receipt"] for r in c["runs"].values() if r["receipt"]]))
    singles = {label: export(c["home"], runs=[ids[label]])[0] for label in c["runs"]}
    return {"wd": wd, "c": c, "ids": ids, "full": export(c["home"])[0], "receipts": receipts, "singles": singles}


def test_the_forger_s_rechain_of_an_untampered_export_still_verifies(corpus_export):
    """The rebuild T3, T7 and T16 rely on is correct: applied to nothing, under the store key, it verifies VALID."""
    objs = bench.parse(corpus_export["full"])
    for o in objs:
        if bench.is_entry(o):
            o["_orig"] = o["seq"]
    bench.rechain(objs, bench.signer("store"))
    v = bench.judge(bench.serialise(objs), corpus_export["wd"] / "rechained.jsonl",
                    pin=bench.keys()["store"]["fingerprint"], receipts=None)
    assert v["status"] == "VALID", v["failures"]


@pytest.mark.parametrize("sid", [f"T{i}" for i in range(1, 17)])
def test_every_scenario_changes_what_it_hands_the_verifier(corpus_export, sid):
    sc = next(s for s in bench.load("scenarios.json")["scenarios"] if s["id"] == sid)
    objs = bench.parse(corpus_export["full"])
    what = bench.tamper(sc, objs, corpus_export["ids"], corpus_export["singles"])
    assert what and bench.serialise(objs) != corpus_export["full"]


def test_an_edit_that_would_change_nothing_is_refused():
    objs = [{"v": 1}, {"v": 1, "run": "r", "seq": 0, "prev": None, "t": {}, "type": "permission.decision",
                       "body": {"outcome": "DENY"}}]
    sc = {"id": "X", "op": "edit", "run": "r", "select": {"type": "permission.decision"}, "path": "body.outcome",
          "value": "DENY"}
    with pytest.raises(AssertionError, match="wouldn't change anything"):
        bench.tamper(sc, objs, {"r": "r"}, {})


def test_assess_needs_every_expected_check_or_any_and_the_state():
    v = {"failures": [{"check": "chain", "why": "checkpoint's head isn't"}], "runs": {"r": "unclosed: truncated"}}
    assert bench.assess({"mode": "all", "checks": ["chain"]}, v, "r")["by_expected"]
    assert not bench.assess({"mode": "all", "checks": ["chain", "receipt"]}, v, "r")["by_expected"]
    assert bench.assess({"mode": "any", "checks": ["key", "chain"]}, v, "r")["by_expected"]
    assert not bench.assess({"mode": "all", "checks": ["chain"], "why": {"chain": "prev"}}, v, "r")["by_expected"]
    assert not bench.assess({"mode": "all", "checks": ["chain"], "state": "incomplete: crashed"}, v, "r")["by_expected"]


# ---- non-vacuity: the bench can fail ---------------------------------------------------------------------------------


def stub_verifier(tmp_path: Path, status: str) -> Path:
    path = tmp_path / f"always_{status}.py"
    path.write_text("import json, sys\n"
                    f"print(json.dumps({{'status': {status!r}, 'failures': [], 'runs': {{}}, "
                    "'key_fingerprint': None, 'pinned': False, 'notes': []}))\n"
                    f"sys.exit({0 if status == 'VALID' else 1})\n")
    return path


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(bench, "OVERHEAD_RUNS", 4)
    monkeypatch.setattr(bench, "OVERHEAD_WARMUP", 1)


def test_a_verifier_that_passes_everything_fails_the_hard_gate(tmp_path, monkeypatch, quick):
    monkeypatch.setattr(bench, "VERIFIER", stub_verifier(tmp_path, "VALID"))
    s = bench.run_bench(quiet=True)["summary"]
    assert s["detected"] == 0 and not s["hard_gate_held"] and s["verdict"] == "fail"


def test_a_verifier_that_flags_everything_fails_the_controls(tmp_path, monkeypatch, quick):
    monkeypatch.setattr(bench, "VERIFIER", stub_verifier(tmp_path, "INVALID"))
    r = bench.run_bench(quiet=True)
    assert r["summary"]["detected"] == 16 and r["summary"]["controls_ok"] == 0
    assert not r["summary"]["hard_gate_held"]  # a bench that flags everything proves nothing


def test_a_record_missing_an_entry_is_a_completeness_miss(corpus_export, tmp_path):
    import shutil

    wd = tmp_path / "copy"
    shutil.copytree(corpus_export["wd"], wd)
    c = {**corpus_export["c"], "home": wd / "home",
         "runs": {k: {**v, **{f: (wd / Path(v[f]).relative_to(corpus_export["wd"]) if v[f] else None)
                             for f in ("trace", "egress", "server_log")}} for k, v in corpus_export["c"]["runs"].items()}}
    path = wd / "home" / "audit" / "runs" / f"{corpus_export['ids']['permissions']}.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:2] + lines[3:]))  # one permission.decision gone
    comp = bench.completeness(c, bench.load("corpus.json"))
    perm = next(r for r in comp if r["run"] == "permissions")
    assert perm["misses"] >= 2  # the script's count, and the trace's


def test_a_private_value_in_the_record_is_found(corpus_export, tmp_path):
    import shutil

    from sensei_core.run_memory import RunMemory

    wd = tmp_path / "copy"
    shutil.copytree(corpus_export["wd"], wd)
    corpus = bench.load("corpus.json")
    c = {**corpus_export["c"], "home": wd / "home", "memory": RunMemory.for_root(wd / "memory", use_index=False),
         "runs": {k: {**v, "trace": wd / Path(v["trace"]).relative_to(corpus_export["wd"])}
                  for k, v in corpus_export["c"]["runs"].items()}}
    leak = wd / "home" / "audit" / "runs" / f"{corpus_export['ids']['core-api']}.jsonl"
    leak.write_text(leak.read_text() + json.dumps({"oops": corpus["canaries"]["argument"]}) + "\n")
    p = bench.privacy(c, corpus, [], wd)
    assert not p["ok"] and [f["value"] for f in p["findings"]] == ["canary.argument"]
    assert p["deleted_fact"]["opens_with_its_salt_before_delete"] and p["deleted_fact"]["opened_after_delete"] == 0


# ---- the committed results --------------------------------------------------------------------------------------------


def test_the_committed_results_are_this_manifest_s_and_complete():
    r = json.loads(bench.committed().read_text())
    assert r["manifest_sha256"] == bench.manifest_sha256()
    assert r["bench_key_fingerprint"] == bench.keys()["store"]["fingerprint"]
    assert [s["id"] for s in r["scenarios"]] == [f"T{i}" for i in range(1, 17)]
    assert all(s["changed"] for s in r["scenarios"])
    assert r["spend"]["est_usd"] == 0.0
    assert bench.signature(r) == bench.signature(json.loads(json.dumps(r)))
