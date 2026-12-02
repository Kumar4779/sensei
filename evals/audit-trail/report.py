#!/usr/bin/env python3
"""Audit Trail bench v1's report, regenerated from the committed results files (#75), in the SenseiBench pattern (#32).

REPORT.md is rendered from report.template.md. Every number in the template is a {{key}} placeholder computed here
from a committed results file; the template may hold no bare number. So a published figure can't drift from its
evidence: change a results file, the template or REPORT.md by hand, and `check` fails.

    python evals/audit-trail/report.py render     # rewrite REPORT.md from the template and the results files
    python evals/audit-trail/report.py check      # CI: placeholders resolve, no bare numbers, REPORT.md is current
    python evals/audit-trail/report.py numbers    # every quoted number, with the file it came from

Offline and read-only: it runs nothing and writes nothing but REPORT.md (on `render`). Values are quoted as the
results file records them. The only derived figure is a rate (a count over a count), shown to one decimal place and
labelled as derived.
"""
from __future__ import annotations

import json
import re
import sys
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

BENCH_DIR = Path(__file__).resolve().parent
ROOT = BENCH_DIR.parents[1]
TEMPLATE = BENCH_DIR / "report.template.md"
REPORT = BENCH_DIR / "REPORT.md"
RESULTS = "evals/audit-trail/results/"

# The evidence: the current results file (bench.py's committed(), the newest), and the first run, kept as the record
# of v1's first published verdict. Nothing else is read for a bench number.
FILE = RESULTS + "audit-trail-v1-20261202T0707Z.json"
FIRST = RESULTS + "audit-trail-v1-20261202.json"
FILES = {"a": FILE, "first": FIRST}


def load(rel: str) -> dict[str, Any]:
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def pct(num: int, den: int) -> str:
    return str((Decimal(100 * num) / Decimal(den)).quantize(Decimal("0.1"), rounding=ROUND_HALF_EVEN)) + "%"


def numbers() -> dict[str, tuple[str, str]]:
    nums: dict[str, tuple[str, str]] = {}
    d = load(FILE)

    def put(key: str, value: Any) -> None:
        nums[key] = (str(value), FILE)

    s, run, o, p = d["summary"], d["run"], d["overhead"], d["privacy"]
    put("file", FILE.removeprefix(RESULTS))
    put("manifest", d["manifest_sha256"])
    put("key", d["bench_key_fingerprint"])
    put("started", run["started_at"])
    put("wall", run["wall_clock_s"])
    m = run["machine"]
    put("machine", f"{m['cpu']}, {m['cpus']} cores, {m['os']} ({m['arch']}), Python {m['python']}")
    put("spend", "$" + format(Decimal(repr(d["spend"]["est_usd"])).normalize(), "f"))
    for key in ("scenarios_total", "detected", "by_expected", "vacuous", "detected_without_anchors", "controls_total",
                "controls_ok", "completeness_checks", "completeness_misses", "privacy_findings"):
        put(key, s[key])
    put("anchors_needed", ", ".join(s["anchors_needed"]) or "none")
    put("hard_gate", "held" if s["hard_gate_held"] else "FAILED")
    put("verdict", s["verdict"])
    put("failure_count", len(s["failures"]))
    put("detected_rate", pct(s["detected"], s["scenarios_total"]) + " (derived)")
    put("corpus_runs", len(d["corpus"]["runs"]))
    put("corpus_entries", sum(r["entries"] for r in d["corpus"]["runs"]))
    put("export_runs", d["corpus"]["export"]["runs"])
    for r in d["corpus"]["runs"]:
        put(f"corpus.{r['label']}", r["entries"])
    for sc in d["scenarios"]:
        k = sc["id"]
        put(f"{k}.status", sc["status"])
        put(f"{k}.found", ", ".join(sc["checks_found"]))
        put(f"{k}.expected", (" or " if sc["expect_mode"] == "any" else " and ").join(sc["expected_checks"]))
        put(f"{k}.by_expected", "yes" if sc["by_expected"] else "**no**")
        put(f"{k}.bare", sc["without_anchors"]["status"])
        put(f"{k}.tampering", sc["tampering"])
        put(f"{k}.title", sc["title"])
    for x in d["controls"]:
        put(f"control.{x['export']}", f"{x['status']} ({'ok' if x['ok'] else 'FAILED'})")
    for r in d["completeness"]:
        put(f"comp.{r['run']}.checks", len(r["checks"]))
        put(f"comp.{r['run']}.misses", r["misses"])
        put(f"comp.{r['run']}.record_only", sum(ch.get("record_only") or 0 for ch in r["checks"]))
    put("privacy.values", p["values"])
    put("privacy.files", p["files_searched"])
    put("privacy.salts", p["deleted_fact"]["candidate_salts_after_delete"])
    put("privacy.opened", p["deleted_fact"]["opened_after_delete"])
    put("privacy.before", "yes" if p["deleted_fact"]["opens_with_its_salt_before_delete"] else "no")
    put("o.runs", o["runs"])
    put("o.warmup", o["warmup"])
    put("o.entries", o["entries_per_run"])
    for k in ("off", "on"):
        put(f"o.median.{k}", o["median_ms"][k])
        put(f"o.p95.{k}", o["p95_ms"][k])
    for k in ("added_median_ms", "added_p95_ms", "added_p95_per_entry_ms", "budget_ms", "record_bytes_per_run",
              "trace_bytes_per_run", "size_ratio", "size_budget_ratio"):
        put(f"o.{k}", o[k])
    put("o.time", "within budget" if o["time_ok"] else "OVER budget")
    put("o.size", "within budget" if o["size_ok"] else "OVER budget")
    f = load(FIRST)
    fs = f["summary"]

    def first(key: str, value: Any) -> None:
        nums[f"first.{key}"] = (str(value), FIRST)

    first("file", FIRST.removeprefix(RESULTS))
    first("manifest", f["manifest_sha256"])
    for key in ("detected", "by_expected", "controls_ok", "completeness_misses", "privacy_findings"):
        first(key, fs[key])
    first("hard_gate", "held" if fs["hard_gate_held"] else "FAILED")
    first("verdict", fs["verdict"])
    first("failures", "; ".join(fs["failures"]) or "none")
    first("verifier", f["record_sources"]["packages/core/sensei_core/audit/verifier.py"])
    put("verifier", d["record_sources"]["packages/core/sensei_core/audit/verifier.py"])
    for sc in f["scenarios"]:
        first(f"{sc['id']}.found", ", ".join(sc["checks_found"]))
        first(f"{sc['id']}.by_expected", "yes" if sc["by_expected"] else "**no**")
    return nums


PLACEHOLDER = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")
WORD = re.compile(r"[\w.:@^/\-]+")
ENUMERATION = re.compile(r"^\s*(?:#+\s*)?\d+\.\s")


def bare_numbers(template: str) -> list[str]:
    """Numbers typed into the template instead of placeholders. Words with a letter in them (v1, A11, D4, qwen3:8b)
    are identifiers; issue references (#75), slice names (Slice 6), spec sections (§4.1) and enumerations are not
    quoted numbers."""
    problems = []
    for n, line in enumerate(template.splitlines(), 1):
        line = PLACEHOLDER.sub(" ", line)
        line = ENUMERATION.sub(" ", line)
        for m in WORD.finditer(line):
            word = m.group().strip(".:/-")
            if not re.search(r"\d", word) or re.search(r"[A-Za-z_]", word):
                continue
            if m.start() > 0 and line[m.start() - 1] in "#§":
                continue
            if re.search(r"\bSlice\s+$", line[:m.start()]):
                continue
            problems.append(f"line {n}: bare number {m.group()!r}: use a {{{{placeholder}}}} from report.py")
    return problems


def render(template: str, nums: dict[str, tuple[str, str]]) -> str:
    missing = sorted({k for k in PLACEHOLDER.findall(template) if k not in nums})
    if missing:
        raise KeyError("placeholders with no source: " + ", ".join(missing))
    body = PLACEHOLDER.sub(lambda m: nums[m.group(1)][0], template)
    header = ("<!-- Generated by evals/audit-trail/report.py from report.template.md and the committed results files. "
              "Do not edit by hand: edit the template, then run `python evals/audit-trail/report.py render`. -->\n\n")
    return header + body


def check() -> list[str]:
    template = TEMPLATE.read_text(encoding="utf-8")
    problems = bare_numbers(template)
    try:
        expected = render(template, numbers())
    except (KeyError, ValueError, OSError) as e:
        return problems + [str(e)]
    if not REPORT.exists():
        problems.append("REPORT.md is missing: run `python evals/audit-trail/report.py render`")
    elif REPORT.read_text(encoding="utf-8") != expected:
        problems.append("REPORT.md doesn't match the template and the results files: "
                        "run `python evals/audit-trail/report.py render`, and never edit REPORT.md by hand")
    return problems


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "check"
    if cmd == "render":
        REPORT.write_text(render(TEMPLATE.read_text(encoding="utf-8"), numbers()), encoding="utf-8")
        print(f"wrote {REPORT.relative_to(ROOT)}")
        return 0 if not bare_numbers(TEMPLATE.read_text(encoding="utf-8")) else 1
    if cmd == "numbers":
        used = set(PLACEHOLDER.findall(TEMPLATE.read_text(encoding="utf-8")))
        for key, (value, src) in sorted(numbers().items()):
            if key in used:
                print(f"{key}\t{value}\t{src}")
        return 0
    if cmd == "check":
        problems = check()
        for p in problems:
            print(p, file=sys.stderr)
        if not problems:
            print("REPORT.md: every quoted number regenerates from the committed results files")
        return 1 if problems else 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
