"""MCPShield bench v1's REPORT.md (#66): every number regenerates from the committed results files."""

import report


def test_report_md_matches_its_evidence():
    assert report.check() == []


def test_the_template_holds_no_bare_numbers_and_the_detector_works():
    assert report.bare_numbers(report.TEMPLATE.read_text()) == []
    assert report.bare_numbers("held 11 of 11") == ["line 1: bare number '11': use a {{placeholder}} from report.py"] * 2
    assert report.bare_numbers("A11, D4, qwen3:8b, #66, §4.1, Slice 6") == []


def test_every_number_names_the_file_it_came_from():
    for key, (value, src) in report.numbers().items():
        assert src.startswith("evals/mcpshield/results/"), key


def test_the_results_files_are_the_frozen_manifest_s():
    import bench

    for rel in report.FILES.values():
        assert report.load(rel)["manifest_sha256"] == bench.manifest_sha256(), rel
