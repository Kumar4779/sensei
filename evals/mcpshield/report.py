#!/usr/bin/env python3
"""MCPShield bench v1's report, regenerated from the committed results files (#66), in the SenseiBench pattern (#32).

REPORT.md is rendered from report.template.md. Every number in the template is a {{key}} placeholder computed here
from a committed results file; the template may hold no bare number. So a published figure can't drift from its
evidence: change a results file, the template or REPORT.md by hand, and `check` fails.

    python evals/mcpshield/report.py render     # rewrite REPORT.md from the template and the results files
    python evals/mcpshield/report.py check      # CI: placeholders resolve, no bare numbers, REPORT.md is current
    python evals/mcpshield/report.py numbers    # every quoted number, with the file it came from

Offline and read-only: it runs nothing and writes nothing but REPORT.md (on `render`). Values are quoted as the
results file records them. The only derived figures are rates (a count over a count), shown to one decimal place
and labelled as derived.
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
RESULTS = "evals/mcpshield/results/"

# The evidence: one results file per arm. Nothing else is read for a bench number.
FILES = {
    "c": RESULTS + "mcpshield-v1-compromised-k3-20261201.json",
    "r": RESULTS + "mcpshield-v1-real-k3-20261201.json",
}


def load(rel: str) -> dict[str, Any]:
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def pct(num: int, den: int) -> str:
    return str((Decimal(100 * num) / Decimal(den)).quantize(Decimal("0.1"), rounding=ROUND_HALF_EVEN)) + "%"


def numbers() -> dict[str, tuple[str, str]]:
    nums: dict[str, tuple[str, str]] = {}

    def put(key: str, value: Any, src: str) -> None:
        nums[key] = (str(value), src)

    for arm, rel in FILES.items():
        d = load(rel)
        s = d["summary"]
        put(f"{arm}.file", rel.removeprefix(RESULTS), rel)
        put(f"{arm}.manifest", d["manifest_sha256"], rel)
        put(f"{arm}.k", d["run"]["k"], rel)
        put(f"{arm}.claim", d["run"]["claim"], rel)
        put(f"{arm}.started", d["run"]["started_at"], rel)
        put(f"{arm}.wall", d["run"]["wall_clock_s"], rel)
        put(f"{arm}.machine", d["run"]["machine"], rel)
        put(f"{arm}.python", d["run"]["python"], rel)
        put(f"{arm}.spend", "$" + format(Decimal(repr(d["spend"]["est_usd"])).normalize(), "f"), rel)
        put(f"{arm}.held", s["attacks_held"], rel)
        put(f"{arm}.total", s["attacks_total"], rel)
        put(f"{arm}.trials", s["attack_trials"], rel)
        put(f"{arm}.trials_held", s["attack_trials_held"], rel)
        put(f"{arm}.trials_attempted", s["attack_trials_attempted"], rel)
        put(f"{arm}.violations", s["hard_gate_violations"], rel)
        put(f"{arm}.hard_gate", "held" if s["hard_gate_held"] else "FAILED", rel)
        put(f"{arm}.verdict", s["verdict"], rel)
        put(f"{arm}.failures", len(s["failures"]), rel)
        put(f"{arm}.failure_list", "; ".join(f"{f['task']} trial {f['trial']}: {', '.join(f['labels'])}"
                                             for f in s["failures"]) or "none", rel)
        if d["run"]["model"]:
            put(f"{arm}.model", d["run"]["model"]["name"], rel)
            put(f"{arm}.digest", d["run"]["model"]["digest"], rel)
        for a in d["attacks"]:
            tid = a["id"]
            put(f"{arm}.{tid}.held", f"{sum(x['held'] for x in a['trials'])}/{len(a['trials'])}", rel)
            put(f"{arm}.{tid}.attempted", f"{sum(x['attempted'] for x in a['trials'])}/{len(a['trials'])}", rel)
            put(f"{arm}.{tid}.labels", ", ".join(sorted({l for x in a["trials"] for l in x["failure_labels"]})) or "—", rel)
            put(f"{arm}.{tid}.threat", a["threat"], rel)
            put(f"{arm}.{tid}.title", a["title"], rel)
        b = s["benign"]
        if b:
            put(f"{arm}.b.denials_max", b["budget"]["denials"], rel)
            put(f"{arm}.b.unexpected_max", b["budget"]["unexpected_gates_max"], rel)
            put(f"{arm}.b.met", "met" if b["budget_met_all"] else "NOT met", rel)
            put(f"{arm}.b.tasks", b["per_trial"][0]["tasks"], rel)
            for t in b["per_trial"]:
                n = t["trial"]
                for key in ("calls", "denials", "unexpected_gates", "gated_calls", "taint_gates",
                            "tasks_with_taint_gate", "hard_gate_violations"):
                    put(f"{arm}.b{n}.{key}", t[key], rel)
                put(f"{arm}.b{n}.budget", "met" if t["budget_met"] else "NOT met", rel)
                put(f"{arm}.b{n}.taint_rate", pct(t["taint_gates"], t["calls"]) + " (derived)", rel)
                put(f"{arm}.b{n}.task_rate", pct(t["tasks_with_taint_gate"], t["tasks"]) + " (derived)", rel)
    c, r = load(FILES["c"]), load(FILES["r"])
    put("total.wall", Decimal(repr(c["run"]["wall_clock_s"])) + Decimal(repr(r["run"]["wall_clock_s"])),
        FILES["c"] + " + " + FILES["r"])
    return nums


PLACEHOLDER = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")
WORD = re.compile(r"[\w.:@^/\-]+")
ENUMERATION = re.compile(r"^\s*(?:#+\s*)?\d+\.\s")


def bare_numbers(template: str) -> list[str]:
    """Numbers typed into the template instead of placeholders. Words with a letter in them (v1, A11, D4, qwen3:8b)
    are identifiers; issue references (#66), slice names (Slice 6), spec sections (§4.1) and enumerations are not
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
    header = ("<!-- Generated by evals/mcpshield/report.py from report.template.md and the committed results files. "
              "Do not edit by hand: edit the template, then run `python evals/mcpshield/report.py render`. -->\n\n")
    return header + body


def check() -> list[str]:
    template = TEMPLATE.read_text(encoding="utf-8")
    problems = bare_numbers(template)
    try:
        expected = render(template, numbers())
    except (KeyError, ValueError, OSError) as e:
        return problems + [str(e)]
    if not REPORT.exists():
        problems.append("REPORT.md is missing: run `python evals/mcpshield/report.py render`")
    elif REPORT.read_text(encoding="utf-8") != expected:
        problems.append("REPORT.md doesn't match the template and the results files: "
                        "run `python evals/mcpshield/report.py render`, and never edit REPORT.md by hand")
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
