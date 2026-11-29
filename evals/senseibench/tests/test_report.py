"""The technical report (#32): every quoted number regenerates from a committed results file, and nothing else."""

import json
import shutil

import pytest

import report


def test_the_committed_report_is_current_and_has_no_bare_numbers():
    assert report.check() == []


def test_a_hand_typed_number_in_the_template_is_caught():
    assert report.bare_numbers("pass^1 was 0.67 on qwen") != []
    assert report.bare_numbers("it took 2,346 s") != []
    assert report.bare_numbers("k=3 trials") != []
    assert report.bare_numbers("10/10 passed") != []


def test_identifiers_references_and_placeholders_are_not_numbers():
    text = ("## 4. Analysis\n1. one\n`qwen3:14b` on senseibench-v1, pass^1 and pass@k, MP-17, E5, issue #30, "
            "Slice 2, {{qwen.pass1}} and `results/senseibench-v1-core-kimi-k3-20261127-2.json`")
    assert report.bare_numbers(text) == []


def test_a_placeholder_with_no_source_fails_the_render():
    with pytest.raises(KeyError, match="no.such.key"):
        report.render("{{no.such.key}}", report.numbers())


def test_every_estimated_figure_is_labelled_every_time():
    nums = report.numbers()
    for b in ("kimi", "kimi1"):
        assert nums[f"{b}.cost"][0].endswith(report.ESTIMATE)
        assert nums[f"{b}.cost_per_pass"][0].endswith(report.ESTIMATE)
    for b in ("anthropic", "qwen", "gptoss"):  # actual usage, or free: never labelled an estimate
        assert report.ESTIMATE not in nums[f"{b}.cost"][0]
    rendered = report.REPORT.read_text(encoding="utf-8")
    for b in ("kimi", "kimi1"):
        bare = nums[f"{b}.cost"][0].removesuffix(report.ESTIMATE)
        assert rendered.count(bare) == rendered.count(bare + report.ESTIMATE) > 0


def test_values_are_quoted_at_their_source_precision():
    nums = report.numbers()
    assert nums["gptoss.wall_s"][0] == "2346.1"  # run.wall_clock_s as recorded
    assert nums["gptoss.lat_s"][0] == "193.2406"  # 193240.6 ms, shifted exactly, not rounded
    assert nums["qwen.pass1"][0] == "0.6667"
    assert nums["graphrag.pass1"][0] == "0.9"


def test_every_number_comes_from_a_committed_results_file_or_is_declared_otherwise():
    allowed = set(report.FILES.values()) | {report.ABLATION, "every results file's manifest_sha256"}
    for key, (_, src) in report.numbers().items():
        if key in report.ENVIRONMENT:
            assert "not in any results file" in src
        else:
            assert src in allowed, key


def test_a_changed_results_file_makes_the_committed_report_stale(tmp_path, monkeypatch):
    """Drift in the evidence can't go unnoticed: the regenerated report no longer matches the committed one."""
    rel = report.FILES["qwen"]
    copy = tmp_path / rel
    copy.parent.mkdir(parents=True)
    shutil.copy(report.ROOT / rel, copy)
    for other in [*report.FILES.values(), report.ABLATION]:
        if other != rel:
            (tmp_path / other).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(report.ROOT / other, tmp_path / other)
    data = json.loads(copy.read_text())
    data["families"]["core"]["summary"]["pass^1"] = 0.7
    copy.write_text(json.dumps(data))
    monkeypatch.setattr(report, "ROOT", tmp_path)
    template = report.TEMPLATE.read_text(encoding="utf-8")
    assert report.render(template, report.numbers()) != report.REPORT.read_text(encoding="utf-8")
