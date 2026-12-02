"""Audit Trail bench v1's REPORT.md (#75): every number regenerates from the committed results file."""

import report


def test_report_md_matches_its_evidence():
    assert report.check() == []


def test_the_template_holds_no_bare_numbers_and_the_detector_works():
    assert report.bare_numbers(report.TEMPLATE.read_text()) == []
    assert report.bare_numbers("held 16 of 16") == ["line 1: bare number '16': use a {{placeholder}} from report.py"] * 2
    assert report.bare_numbers("T16, D4, #75, §4.1, Slice 3") == []


def test_every_number_names_the_file_it_came_from():
    for key, (value, src) in report.numbers().items():
        assert src.startswith("evals/audit-trail/results/"), key


def test_the_results_file_is_the_frozen_manifest_s():
    import bench

    assert report.load(report.FILE)["manifest_sha256"] == bench.manifest_sha256()
    assert report.FILE.endswith(bench.committed().name)
