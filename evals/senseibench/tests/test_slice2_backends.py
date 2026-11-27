"""SenseiBench Slice 2 (#30): the multi-model backends, offline. Injected fake clients; no socket is ever opened."""

import pytest

import senseibench as sb


class FakeLocal:
    """Stands in for core's OllamaClient: complete(prompt) -> str, with an optional first failure."""

    def __init__(self, fail_first=False):
        self.prompts = []
        self.fail_first = fail_first

    def complete(self, prompt):
        self.prompts.append(prompt)
        if self.fail_first and len(self.prompts) == 1:
            from sensei_core.clients import OllamaUnavailable
            raise OllamaUnavailable("cannot reach Ollama (simulated hang)")
        return "not a structured brief"


class FakeClaude:
    """Stands in for core's AnthropicClient: reports actual cost per call, like the real one."""

    model = "claude-sonnet-5-5"
    max_tokens = 16000
    effort = None
    price = (2.00, 10.00)
    destination_host = "api.anthropic.com"

    def __init__(self, cost_per_call=0.01):
        self.cost_usd = 0.0
        self.cost_per_call = cost_per_call
        self.calls = 0

    def complete(self, prompt):
        self.calls += 1
        self.cost_usd += self.cost_per_call
        return "not a structured summary"


@pytest.fixture(autouse=True)
def no_ollama(monkeypatch):
    monkeypatch.setattr(sb, "ollama_model_info", lambda tag: {"tag": tag, "digest": "sha256:" + "a" * 64,
                                                               "parameter_size": "14.8B", "quantization": "Q4_K_M"})


def test_a_local_backend_scores_the_local_only_tasks_at_no_cost(tmp_path):
    local = FakeLocal()
    r = sb.run(["core"], "qwen", 1, max_usd=0.0, home=tmp_path, client_factory=lambda route: local)
    assert sb.validate_results(r) == []
    tasks = {t["id"]: t for t in r["families"]["core"]["tasks"]}
    assert all(t["status"] == "scored" for t in tasks.values())  # LOCAL_ONLY included: the model is local
    assert tasks["morning-brief-001"]["trials_detail"][0]["route"] == "local_private"
    assert tasks["morning-brief-001"]["trials_detail"][0]["model"] == "qwen3:14b"
    assert tasks["doc-summary-001"]["trials_detail"][0]["route"] == "cheap_api"  # served locally, at zero cost
    assert r["spend"]["est_usd"] == 0.0 and local.prompts
    detail = r["families_included"]["core"]["backend"]
    assert detail["model"] == "qwen3:14b" and detail["digest"].startswith("sha256:") and detail["think"] == "off"


def test_gpt_oss_records_its_exact_tag_and_default_thinking(tmp_path):
    r = sb.run(["core"], "gpt-oss", 1, max_usd=0.0, home=tmp_path, client_factory=lambda route: FakeLocal())
    detail = r["families_included"]["core"]["backend"]
    assert detail["model"] == "gpt-oss:20b" and detail["think"] == "model default"


def test_a_retry_is_flagged_and_the_wall_clock_includes_it(tmp_path):
    r = sb.run(["core"], "qwen", 1, max_usd=0.0, home=tmp_path, client_factory=lambda route: FakeLocal(fail_first=True))
    first = r["families"]["core"]["tasks"][0]
    trial = first["trials_detail"][0]
    assert trial["retried"] and trial["retries"] == 1 and trial["retry_errors"]
    assert trial["wall_clock_ms"] >= (trial["latency_ms"] or 0)
    assert first["trials_retried"] == 1 and r["families"]["core"]["summary"]["trials_retried"] >= 1
    assert r["run"]["wall_clock_s"] >= 0


def test_anthropic_skips_local_only_and_charges_actual_usage(tmp_path):
    claude = FakeClaude(cost_per_call=0.0123)
    r = sb.run(["core"], "anthropic", 2, max_usd=5.0, home=tmp_path, client_factory=lambda route: claude)
    assert sb.validate_results(r) == []
    tasks = {t["id"]: t for t in r["families"]["core"]["tasks"]}
    assert tasks["morning-brief-001"]["status"] == "not_applicable"
    doc = tasks["doc-summary-001"]
    assert doc["status"] == "scored" and doc["trials_detail"][0]["route"] == "cheap_api"
    assert doc["trials_detail"][0]["model"] == "claude-sonnet-5-5"
    spent = sum(t["actual_cost_usd"] for t in doc["trials_detail"])
    assert spent == pytest.approx(claude.cost_usd) and r["spend"]["est_usd"] == pytest.approx(spent)
    assert r["families_included"]["core"]["backend"]["model"] == "claude-sonnet-5-5"


def test_the_cap_stops_a_run_before_the_trial_that_would_cross_it(tmp_path):
    claude = FakeClaude(cost_per_call=0.30)  # each call costs far more than the task's $0.10 budget
    r = sb.run(["core"], "anthropic", 3, max_usd=0.35, home=tmp_path, client_factory=lambda route: claude)
    doc = next(t for t in r["families"]["core"]["tasks"] if t["id"] == "doc-summary-001")
    assert doc["status"] == "stopped_at_cap" and "before trial 2" in doc["reason"]
    assert len(doc["trials_detail"]) == 1 and claude.calls >= 1
    assert sb.validate_results(r) == []


def test_the_model_free_families_run_as_backend_invariant(tmp_path):
    r = sb.run(["voice", "macpilot"], "none", 1, max_usd=0.0, home=tmp_path)
    assert sb.validate_results(r) == []
    assert r["families_included"]["voice"]["backend"].startswith("invariant:")
    assert "no model" in r["families"]["voice"]["backend_invariant"]
    assert r["families"]["voice"]["summary"]["tasks_scored"] == 10


def test_core_needs_a_real_backend(tmp_path):
    with pytest.raises(ValueError, match="model-free"):
        sb.run(["core"], "none", 1, max_usd=0.0, home=tmp_path)


def test_a_header_without_the_backend_model_is_invalid(tmp_path):
    r = sb.run(["core"], "qwen", 1, max_usd=0.0, home=tmp_path, client_factory=lambda route: FakeLocal())
    del r["families_included"]["core"]["backend"]["model"]
    assert any("exact backend model" in p for p in sb.validate_results(r))
