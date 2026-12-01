"""The calibration (#34): generated from the committed SenseiBench results only, never drifting, never ranking an
estimate against an actual, and never putting LOCAL_ONLY above its rule."""

import json
import shutil

import pytest

import calibrate
import report


def pt(backend, pass_k, cost, basis, latency, route=None):
    return {"backend": backend, "model": backend + "-model", "pass^k": pass_k, "cost_per_solved_trial_usd": cost,
            "cost_basis": basis, "latency_ms_mean": latency, "passes": 3, "trials": 3, "route": route,
            "routable": route is not None, "evidence": {"label": "T"}, "scopes": ["t@v1"]}


# ---- drift ---------------------------------------------------------------------------------------------------

def test_the_committed_calibration_pareto_and_doc_match_the_evidence():
    assert calibrate.check() == []


def test_a_changed_results_file_makes_the_calibration_stale(tmp_path, monkeypatch):
    for rel in [*calibrate.evidence_files().values(), report.ABLATION,
                str(calibrate.SHADOW.relative_to(calibrate.ROOT))]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(report.ROOT / rel, tmp_path / rel)
    rel = report.FILES["kimi"]
    data = json.loads((tmp_path / rel).read_text())
    task = next(t for t in data["families"]["core"]["tasks"] if t["id"] == "doc-summary-001")
    task["pass^3"] = 0.0
    (tmp_path / rel).write_text(json.dumps(data))
    monkeypatch.setattr(report, "ROOT", tmp_path)
    assert calibrate.calibration_text(calibrate.build()) != calibrate.CALIBRATION.read_text(encoding="utf-8")


def test_a_hand_typed_number_in_the_doc_template_is_caught():
    assert report.bare_numbers("the shadow agreed 0 of 9 times") != []


def test_every_table_row_names_its_results_file_and_hash():
    cal = calibrate.build()
    for row in cal["table"]:
        ev = row["evidence"]
        assert ev["results_file"] in calibrate.evidence_files().values()
        assert ev["sha256"] == report.sha256(ev["results_file"])


# ---- an estimate is never ranked against an actual -----------------------------------------------------------

def test_a_pass_k_tie_across_an_estimate_and_an_actual_is_decided_on_latency_and_says_so():
    steps = []
    est = pt("kimi", 1.0, 0.02, "estimate", 10_000.0)
    act = pt("claude", 1.0, 0.01, "actual", 4_000.0)
    assert calibrate._pick([est, act], steps) is act
    assert "aren't comparable" in steps[-1] and "latency" in steps[-1]
    # And with the latencies the other way round, the cheaper-looking actual loses: cost never decided it.
    assert calibrate._pick([pt("kimi", 1.0, 0.02, "estimate", 1.0), pt("claude", 1.0, 0.01, "actual", 9.0)],
                           None)["backend"] == "kimi"


def test_a_tie_on_comparable_costs_is_decided_on_cost():
    a, b = pt("a", 1.0, 0.02, "actual", 1.0), pt("b", 1.0, 0.01, "free", 9.0)
    assert calibrate._pick([a, b], None) is b


def test_neither_side_of_an_estimate_actual_pair_dominates_on_cost():
    est, act = pt("kimi", 1.0, 0.02, "estimate", 1.0), pt("claude", 1.0, 0.001, "actual", 1.0)
    f = {p["backend"]: p for p in calibrate.frontier([est, act])["points"]}
    assert f["kimi"]["on_frontier"] and f["claude"]["on_frontier"]
    assert f["kimi"]["cost_not_comparable_with"] == ["claude"]


def test_a_backend_that_solved_nothing_is_dominated_whatever_the_basis():
    f = {p["backend"]: p for p in calibrate.frontier(
        [pt("kimi", 1.0, 0.02, "estimate", 1.0), pt("local", 0.0, None, "free", 1.0)])["points"]}
    assert not f["local"]["on_frontier"] and f["local"]["dominated_by"] == ["kimi"]


def test_graduation_refuses_a_cheaper_looking_choice_when_its_cost_is_an_actual_against_an_estimate(monkeypatch):
    """A calibrated choice other than the rules' graduates only on comparable costs."""
    from sensei_core.config import load_models
    rows = calibrate.build()["table"]
    routes = load_models(calibrate.MODELS)
    import dataclasses
    # Make the anthropic reference routable as frontier_api: it ties kimi on pass^k and is faster, so it's chosen,
    # but its actual cost can't be shown lower than kimi's estimate, so the family must stay in shadow.
    routes["frontier_api"] = dataclasses.replace(routes["frontier_api"], model="claude-sonnet-5-5")
    entry = calibrate.graduate(rows, routes)["doc_summary"]
    assert entry["calibrated_choice"]["route"] == "frontier_api"
    assert entry["graduated"] is False
    assert "isn't comparable" in entry["verdict"]
    assert any("aren't comparable" in s and "latency" in s for s in entry["reasoning"])


# ---- the shipped verdicts and the constraint -----------------------------------------------------------------

def test_local_only_families_never_graduate_and_their_choice_is_the_local_route():
    entry = calibrate.build()["routing_families"]["morning_brief"]
    assert entry["sensitivity_class"] == "LOCAL_ONLY" and entry["graduated"] is False
    assert entry["calibrated_choice"] == {"route": "local_private", "model": entry["rules_choice"]["model"],
                                          "by": "constraint", "evidence": None}


def test_a_candidate_is_routable_only_if_a_route_serves_exactly_its_model():
    entry = calibrate.build()["routing_families"]["doc_summary"]
    routable = {c["backend"]: c["routable"] for c in entry["candidates"]}
    # #48: the configured local model (qwen3-8b, Q1) is now measured, so it's a routable candidate. The rule is unchanged.
    assert routable == {"kimi": True, "anthropic": False, "qwen": False, "gpt-oss": False, "qwen3-8b": True}


def test_the_slice_1_run_corroborates_but_never_decides():
    cal = calibrate.build()
    assert all(not r["calibrating"] for r in cal["table"] if r["backend"] == "kimi (Slice 1)")
    for family in cal["routing_families"].values():
        assert all(c["evidence"]["label"] != "E1" for c in family["candidates"])


def test_uneven_coverage_is_stated_and_the_overall_frontier_uses_the_common_tasks_only():
    o = calibrate.build()["pareto"]["overall"]
    assert o["coverage_uneven"] is True and o["common_task_set"] == ["doc-summary-001@v1"]
    scopes = calibrate.build()["pareto"]["scopes"]
    assert scopes["morning-brief-001@v1"]["backends_without_data"] == ["kimi", "anthropic"]


# ---- shadow agreement ------------------------------------------------------------------------------------------

def test_shadow_decisions_logged_under_a_rewired_route_table_are_excluded_for_a_model_choice():
    a = calibrate.build()["shadow_agreement"]
    decisions = [json.loads(line) for line in calibrate.SHADOW.read_text().splitlines()]
    doc = [d for d in decisions if calibrate.routing_family(d["task_family"]) == "doc_summary"]
    shipped = calibrate.build()["routing_table"]["routes"]
    assert a["doc_summary"]["compared"] == sum(d["route_models"] == shipped for d in doc)
    assert a["doc_summary"]["compared"] + a["doc_summary"]["excluded"] == len(doc)
    assert a["morning_brief"]["excluded"] == 0  # a LOCAL_ONLY constraint is a route, so every decision compares


def test_the_shadow_extract_holds_no_prompt_sizes_or_content():
    for line in calibrate.SHADOW.read_text().splitlines():
        d = json.loads(line)
        assert set(d) == {*calibrate.SHADOW_FIELDS, "source", "timestamp", "route_models"}


def test_the_routing_difficulty_matches_what_the_shadow_router_logged():
    decisions = [json.loads(line) for line in calibrate.SHADOW.read_text().splitlines()]
    for d in decisions:
        fam = calibrate.routing_family(d["task_family"])
        if fam in calibrate.ROUTING_FAMILIES:
            assert d["difficulty"] == calibrate.ROUTING_FAMILIES[fam]["difficulty"]


# ---- #48: backend qualifications are evidence; the criteria are unchanged --------------------------


def test_a_qualified_backend_is_calibrating_evidence_with_its_own_label():
    cal = calibrate.build()
    q1 = [r for r in cal["table"] if r["evidence"]["label"] == "Q1"]
    assert {r["backend"] for r in q1} == {"qwen3-8b"} and all(r["calibrating"] for r in q1)
    assert all(r["evidence"]["results_file"].startswith("evals/backends/qwen3-8b/") for r in q1)
    assert cal["evidence"]["Q1"]["results_file"].startswith("evals/backends/")


def test_the_configured_local_model_now_backs_morning_briefs_rules_choice_and_the_verdict_holds():
    mb = calibrate.build()["routing_families"]["morning_brief"]
    assert mb["rules_choice"]["evidence"]["label"] == "Q1" and mb["rules_choice"]["evidence"]["pass^k"] == 1.0
    assert mb["graduated"] is False and mb["reason"] == "LOCAL_ONLY constraint"  # the constraint, not the evidence
    assert "evidence exists for it" in mb["reasoning"][1]


def test_doc_summary_sees_the_configured_local_model_as_routable_and_keeps_its_choice():
    ds = calibrate.build()["routing_families"]["doc_summary"]
    local = [c for c in ds["candidates"] if c["model"] == "qwen3:8b"]
    assert local and local[0]["routable"] and local[0]["route"] == "local_private" and local[0]["pass^k"] == 0.0
    assert ds["calibrated_choice"]["route"] == "cheap_api" and ds["graduated"] is True


def test_an_incomplete_qualification_is_not_evidence(tmp_path, monkeypatch):
    home = tmp_path / "backends" / "half-run"
    home.mkdir(parents=True)
    (home / "qualification.json").write_text(json.dumps({"backend": "half-run", "evidence_eligible": False,
                                                         "results_file": "nowhere.json"}))
    monkeypatch.setattr(calibrate, "QUALIFICATIONS", tmp_path / "backends")
    assert calibrate.qualified_evidence() == {}


def test_a_model_measured_twice_is_refused_so_nothing_is_counted_twice(tmp_path, monkeypatch):
    real = calibrate.qualified_evidence()
    dup = {**real, "q:qwen3-14b-again": {"backend": "qwen3-14b-again", "label": "Q2",
                                         "results_file": calibrate.report.FILES["qwen"]}}  # the Slice 2 qwen3:14b run
    monkeypatch.setattr(calibrate, "qualified_evidence", lambda root=None: dup)
    with pytest.raises(ValueError, match="more than one calibrating run"):
        calibrate.build()


def test_the_report_never_reads_qualifications():
    assert not [f for f in calibrate.report.FILES.values() if "evals/backends" in f]
