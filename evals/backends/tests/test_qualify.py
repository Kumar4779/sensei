"""The qualification harness (#48), offline: a scripted backend stands in for a model."""

import dataclasses
import json
from pathlib import Path

import pytest

import qualify
import senseibench as sb

HERE = Path(__file__).resolve().parents[1]


class Echo:
    """A scripted 'local model': answers every prompt the same way (it won't pass the checkers, and needn't)."""

    destination_host = "localhost"

    def __init__(self):
        self.prompts = []

    def complete(self, prompt):
        self.prompts.append(prompt)
        return "a reply"


def spec(**kw):
    base = qualify.BackendSpec("test-local", "scripted (test)", "test-model:1b", "local", "local_private",
                               ("ollama", "http://localhost:11434"), lambda: None, client=lambda route: Echo(),
                               notes="a scripted stand-in")
    return dataclasses.replace(base, **kw)


@pytest.fixture
def no_ollama_info(monkeypatch):
    monkeypatch.setattr(sb, "ollama_model_info", lambda tag: {})


# ---- the committed qualification ---------------------------------------------------------------


def test_the_committed_qualifications_match_their_evidence():
    assert qualify.check() == []


def test_the_qwen3_8b_qualification_is_the_configured_route_measured_as_configured():
    q = qualify.qualified()["qwen3-8b"]
    assert q["model"] == "qwen3:8b" and q["route"] == "local_private" and q["evidence_eligible"] is True
    assert q["manifest_sha256"] == sb.manifest_sha256()  # the frozen manifest, unchanged
    assert q["backend_detail"]["think"] == "off"  # models.toml: local_private think = false
    results = json.loads((HERE.parents[1] / q["results_file"]).read_text())
    assert sb.validate_results(results) == [] and results["run"]["k"] == 3
    assert q["cost"]["basis"] == "free" and q["cost"]["total_usd"] == 0.0
    assert [t["status"] for t in q["tasks"]] == ["scored"] * 3


def test_qualification_results_never_land_in_the_frozen_benchmarks_results():
    for q in qualify.qualified().values():
        assert q["results_file"].startswith("evals/backends/") and "evals/senseibench/results" not in q["results_file"]


# ---- a run, end to end, with a scripted backend --------------------------------------------------


def test_a_qualification_writes_valid_results_and_a_generated_summary(tmp_path, no_ollama_info, monkeypatch):
    monkeypatch.setattr(qualify, "ROOT", tmp_path)
    path = qualify.qualify(spec(), out_root=tmp_path / "backends", home=tmp_path / "home")
    assert path.parent == tmp_path / "backends" / "test-local"
    results = json.loads(path.read_text())
    assert sb.validate_results(results) == []
    assert results["run"]["backend"] == "test-local" and results["families"]["core"]["backend"] == "test-local"
    assert results["run"]["qualification"]["standing_rules"] == [
        "spend caps checked before every trial", "SDK retries off", "a refusal is a failure", "never a fallback"]
    s = json.loads((path.parent / "qualification.json").read_text())
    assert s["cost"]["basis"] == "free" and s["evidence_eligible"] is True
    assert {t["status"] for t in s["tasks"]} == {"scored"}
    assert qualify.check(tmp_path / "backends") == []
    assert "Do not edit by hand" in (path.parent / "QUALIFICATION.md").read_text()


def test_a_tampered_results_file_or_summary_is_caught(tmp_path, no_ollama_info, monkeypatch):
    monkeypatch.setattr(qualify, "ROOT", tmp_path)
    path = qualify.qualify(spec(), out_root=tmp_path / "backends", home=tmp_path / "home")
    assert qualify.check(tmp_path / "backends") == []
    md = path.parent / "QUALIFICATION.md"
    md.write_text(md.read_text().replace("scored", "SCORED"))
    assert any("QUALIFICATION.md doesn't match" in p for p in qualify.check(tmp_path / "backends"))
    data = json.loads(path.read_text())
    data["families"]["core"]["tasks"][0]["pass^3"] = 1.0
    path.write_text(json.dumps(data))
    assert any("changed since its summary" in p for p in qualify.check(tmp_path / "backends"))


# ---- the standing rules, before anything runs -----------------------------------------------------


@pytest.mark.parametrize("kw, max_usd, why", [
    ({"path": "api-estimate"}, 0.0, "paid backend: give an explicit --max-usd"),
    ({}, 0.26, "between 0 and 0.25"),
    ({}, -1.0, "between 0 and 0.25"),
    ({"egress": ("ollama", "http://gpu-box.example:11434")}, 0.0, "egress.toml doesn't list"),
    ({"preflight": lambda: "no key in the Keychain"}, 0.0, "no key in the Keychain"),
])
def test_a_run_that_breaks_a_standing_rule_never_starts(tmp_path, kw, max_usd, why):
    with pytest.raises(SystemExit, match=why):
        qualify.qualify(spec(**kw), max_usd=max_usd, out_root=tmp_path)
    assert not (tmp_path / "test-local").exists()


def test_a_local_spec_whose_route_thinks_differently_from_the_runner_is_refused(monkeypatch):
    monkeypatch.setattr(qualify, "_ollama_has", lambda tag: None)
    assert qualify._local_preflight("qwen3:8b", True)().startswith("the route configures think=True")
    assert qualify._local_preflight("qwen3:8b", False)() is None


def test_the_registry_is_the_backends_core_can_configure_and_the_first_is_the_configured_local_route():
    from sensei_core.config import load_models

    reg = qualify.registry()
    assert list(reg) == ["qwen3-8b", "qwen3-14b", "kimi-k3", "claude-sonnet-5-5"]
    first = reg["qwen3-8b"]
    route = load_models()["local_private"]
    assert (first.model, first.route, first.think) == (route.model, "local_private", route.think)
    assert {s.cost_basis for s in reg.values()} == {"free", "estimate", "actual"}
    assert not [s for s in reg.values() if "bedrock" in s.id or "azure" in s.id]  # no speculative cloud clients


def test_the_summary_never_blends_cost_bases(tmp_path, no_ollama_info, monkeypatch):
    monkeypatch.setattr(qualify, "ROOT", tmp_path)
    path = qualify.qualify(spec(), out_root=tmp_path / "backends", home=tmp_path / "home")
    md = (path.parent / "QUALIFICATION.md").read_text()
    assert "(estimate)" not in md and "(actual)" not in md and "Basis: free" in md
