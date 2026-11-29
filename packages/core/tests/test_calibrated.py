"""Routing Slice 1 (#34): calibrated routing is off by default, earned per family, and never above LOCAL_ONLY."""

import copy

import pytest

from sensei_core.calibrated import DEFAULT_ROUTING_PATH, CalibratedPolicy, load_calibration, load_routing
from sensei_core.config import ConfigError, load_models
from sensei_core.executor import Executor
from sensei_core.router import FakeClient, Router
from sensei_core.trace import TraceWriter, read_events

SHIPPED = load_calibration()


@pytest.fixture
def trace(tmp_path):
    return TraceWriter(tmp_path / "trace.jsonl", run_id="r1", session_id="s1")


def clients():
    return {"local_private": FakeClient("local answer"), "cheap_api": FakeClient("cheap answer"),
            "frontier_api": FakeClient("frontier answer")}


def events(trace, kind):
    return [e["payload"] for e in read_events(trace.path) if e["event_type"] == kind]


def frontier_calibration():
    """A synthetic calibration whose choice differs from the rules (frontier_api, not cheap_api), so a test can see
    the calibrated route actually execute. The shipped calibration's choice is the rules' route."""
    cal = copy.deepcopy(SHIPPED)
    entry = cal["routing_families"]["doc_summary"]
    entry["calibrated_choice"] = {"route": "frontier_api", "model": "frontier-placeholder", "by": "evidence",
                                  "evidence": {"label": "T1", "results_file": "test", "pass^k": 1.0}}
    entry["graduated"], entry["reason"] = True, "test evidence row"
    return cal


def run(executor, family, sensitivity="API_OK", difficulty="simple"):
    with executor.run_scope(task_family=family):
        return executor.run_once("summarise this", sensitivity, difficulty)


# ---- the default: off everywhere -------------------------------------------------------------------------------

def test_the_shipped_flag_enables_no_family():
    assert load_routing(DEFAULT_ROUTING_PATH) == []
    assert CalibratedPolicy.load() is None


def test_with_no_policy_the_rules_decide_and_nothing_calibrated_is_traced(trace):
    ex = Executor(Router(load_models(), trace=trace), clients(), trace=trace)
    assert run(ex, "doc_summary").route == "cheap_api"
    assert events(trace, "calibrated_decision") == events(trace, "calibrated_skipped") == []


def test_the_gateway_builds_no_policy_by_default(tmp_path):
    from sensei_core.gateway import local_setup
    executor, _, _ = local_setup(tmp_path)
    assert executor.calibrated is None


# ---- graduation is enforced at load ------------------------------------------------------------------------------

def test_the_shipped_calibration_graduates_doc_summary_onto_the_rules_route():
    entry = SHIPPED["routing_families"]["doc_summary"]
    assert entry["graduated"] is True
    assert entry["calibrated_choice"]["route"] == entry["rules_choice"]["route"] == "cheap_api"
    assert entry["calibrated_choice"]["model"] == load_models()["cheap_api"].model


def test_a_local_only_family_cannot_be_enabled():
    assert SHIPPED["routing_families"]["morning_brief"]["graduated"] is False
    with pytest.raises(ConfigError, match="LOCAL_ONLY"):
        CalibratedPolicy(SHIPPED, ["morning_brief"])


def test_a_local_only_family_is_refused_even_if_a_calibration_claims_it_graduated():
    cal = copy.deepcopy(SHIPPED)
    cal["routing_families"]["morning_brief"]["graduated"] = True
    with pytest.raises(ConfigError, match="LOCAL_ONLY"):
        CalibratedPolicy(cal, ["morning_brief"])


def test_a_family_that_hasnt_graduated_or_has_no_calibration_is_refused():
    cal = copy.deepcopy(SHIPPED)
    cal["routing_families"]["doc_summary"]["graduated"] = False
    with pytest.raises(ConfigError, match="hasn't graduated"):
        CalibratedPolicy(cal, ["doc_summary"])
    with pytest.raises(ConfigError, match="no calibration"):
        CalibratedPolicy(SHIPPED, ["voice"])


def test_the_flag_file_is_validated(tmp_path):
    bad = tmp_path / "routing.toml"
    bad.write_text("[calibrated]\nenabled_family = ['doc_summary']\n")
    with pytest.raises(ConfigError, match="unknown keys"):
        load_routing(bad)
    bad.write_text("[calibrated]\nenabled_families = ['doc_summary', 'doc_summary']\n")
    with pytest.raises(ConfigError, match="twice"):
        load_routing(bad)


def test_enabling_and_reverting_a_family_is_a_config_change(tmp_path):
    on, off = tmp_path / "on.toml", tmp_path / "off.toml"
    on.write_text("[calibrated]\nenabled_families = ['doc_summary']\n")
    off.write_text("[calibrated]\nenabled_families = []\n")
    assert CalibratedPolicy.load(routing_path=on).enabled == ["doc_summary"]
    assert CalibratedPolicy.load(routing_path=off) is None


# ---- decisions -------------------------------------------------------------------------------------------------

def test_an_enabled_family_executes_its_calibrated_route_and_logs_the_evidence(trace):
    cs = clients()
    ex = Executor(Router(load_models(), trace=trace), cs, trace=trace,
                  calibrated=CalibratedPolicy(frontier_calibration(), ["doc_summary"]))
    result = run(ex, "doc_summary")
    assert result.route == "frontier_api" and result.response == "frontier answer"
    assert cs["cheap_api"].prompts == []
    [d] = events(trace, "calibrated_decision")
    assert d["task_family"] == "doc_summary" and d["route"] == "frontier_api" and d["rules_route"] == "cheap_api"
    assert d["agree"] is False and d["reason"] == "test evidence row"
    assert d["evidence"]["label"] == "T1" and d["evidence"]["calibration_sha256"].startswith("sha256:")
    [s] = events(trace, "shadow_decision")  # the shadow still compares itself with the rules, not the calibration
    assert s["rules_route"] == "cheap_api"


def test_the_shipped_graduated_path_executes_on_the_rules_route_with_its_evidence(trace):
    ex = Executor(Router(load_models(), trace=trace), clients(), trace=trace,
                  calibrated=CalibratedPolicy(SHIPPED, ["doc_summary"]))
    assert run(ex, "doc_summary").route == "cheap_api"
    [d] = events(trace, "calibrated_decision")
    assert d["agree"] is True and d["evidence"]["label"] == "E2"
    assert d["evidence"]["results_file"].endswith("senseibench-v1-core-kimi-k3-20261127-2.json")


def test_local_only_content_never_takes_a_calibrated_route(trace):
    """Even a calibration that names an API route for the family, on an enabled family: LOCAL_ONLY stays local."""
    cs = clients()
    ex = Executor(Router(load_models(), trace=trace), cs, trace=trace,
                  calibrated=CalibratedPolicy(frontier_calibration(), ["doc_summary"]))
    assert run(ex, "doc_summary", sensitivity="LOCAL_ONLY").route == "local_private"
    assert cs["frontier_api"].prompts == [] and cs["cheap_api"].prompts == []
    assert events(trace, "calibrated_decision") == []
    [skip] = events(trace, "calibrated_skipped")
    assert "LOCAL_ONLY" in skip["reason"]


def test_other_families_and_other_conditions_stay_with_the_rules(trace):
    ex = Executor(Router(load_models(), trace=trace), clients(), trace=trace,
                  calibrated=CalibratedPolicy(frontier_calibration(), ["doc_summary"]))
    assert run(ex, "morning_brief_but_api").route == "cheap_api"  # not enabled: rules, nothing traced
    assert run(ex, None).route == "cheap_api"  # ad-hoc calls (the demo's shape): rules
    assert run(ex, "doc_summary", difficulty="hard").route == "frontier_api"  # rules' own choice for hard
    skips = events(trace, "calibrated_skipped")
    assert len(skips) == 1 and "outside the calibrated conditions" in skips[0]["reason"]


def test_a_route_serving_a_different_model_from_the_evidence_falls_back_to_the_rules(trace):
    """e.g. SENSEI_LOCAL_MODEL or an edited models.toml: the evidence no longer describes the route."""
    import dataclasses
    routes = load_models()
    routes["frontier_api"] = dataclasses.replace(routes["frontier_api"], model="some-other-model")
    ex = Executor(Router(routes, trace=trace), clients(), trace=trace,
                  calibrated=CalibratedPolicy(frontier_calibration(), ["doc_summary"]))
    assert run(ex, "doc_summary").route == "cheap_api"
    [skip] = events(trace, "calibrated_skipped")
    assert "the evidence is for 'frontier-placeholder'" in skip["reason"]


def test_a_calibrated_route_with_no_client_falls_back_to_the_rules(trace):
    cs = clients()
    del cs["frontier_api"]
    ex = Executor(Router(load_models(), trace=trace), cs, trace=trace,
                  calibrated=CalibratedPolicy(frontier_calibration(), ["doc_summary"]))
    assert run(ex, "doc_summary").route == "cheap_api"
    assert "isn't configured with a client" in events(trace, "calibrated_skipped")[0]["reason"]


def test_a_retry_after_a_calibrated_route_fails_follows_the_rules(trace):
    class Failing:
        def complete(self, prompt):
            raise RuntimeError("boom")

    cs = clients()
    cs["cheap_api"] = Failing()  # the shipped calibrated route fails once; the rules' retry decides what's next
    ex = Executor(Router(load_models(), trace=trace), cs, trace=trace,
                  calibrated=CalibratedPolicy(SHIPPED, ["doc_summary"]))
    with ex.run_scope(task_family="doc_summary"):
        with pytest.raises(RuntimeError):
            ex.run_once("summarise this", "API_OK", "simple", max_retries=1)
    assert len(events(trace, "calibrated_decision")) == 1  # only the first route is calibrated
    assert [e["route"] for e in events(trace, "route_failure")] == ["cheap_api", "cheap_api"]
