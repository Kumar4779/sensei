#!/usr/bin/env python3
"""The SenseiBench v1 technical report's numbers, regenerated from committed results files (#32).

REPORT.md is rendered from report.template.md. Every number in the template is a {{key}} placeholder that this script
computes from a committed results file; the template may hold no bare number at all. So a quoted number can't drift
from its evidence: change a results file, the template or REPORT.md by hand, and `check` fails.

    python evals/senseibench/report.py render     # rewrite REPORT.md from the template and the results files
    python evals/senseibench/report.py check      # CI: placeholders resolve, no bare numbers, REPORT.md is current
    python evals/senseibench/report.py numbers    # every quoted number, with the file it came from

Offline and read-only: it calls no model and writes nothing but REPORT.md (on `render`).

Precision rule: a value is quoted exactly as its source file records it (Python's repr of the JSON number). A
millisecond value shown in seconds is divided by 1000 exactly (Decimal), never rounded. The only rounded figures are
the derived costs per solved trial, quantised to the source's own cost precision (6 decimal places) and labelled.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

BENCH_DIR = Path(__file__).resolve().parent
ROOT = BENCH_DIR.parents[1]
TEMPLATE = BENCH_DIR / "report.template.md"
REPORT = BENCH_DIR / "REPORT.md"
RESULTS = "evals/senseibench/results/"

# The evidence: the Slice 1 Kimi smoke run and the seven Slice 2 files. Nothing else is read for a bench number.
FILES = {
    "kimi1": RESULTS + "senseibench-v1-core-kimi-k3-20261127.json",
    "kimi": RESULTS + "senseibench-v1-core-kimi-k3-20261127-2.json",
    "anthropic": RESULTS + "senseibench-v1-core-anthropic-k3-20261127.json",
    "qwen": RESULTS + "senseibench-v1-core-qwen-k3-20261127.json",
    "gptoss": RESULTS + "senseibench-v1-core-gpt-oss-k3-20261127.json",
    "voice": RESULTS + "senseibench-v1-voice-none-k3-20261127.json",
    "graphrag": RESULTS + "senseibench-v1-graphrag-none-k3-20261127.json",
    "macpilot": RESULTS + "senseibench-v1-macpilot-none-k3-20261127.json",
}
# Cited, not re-derived: the confirmation-echo ablation's committed voice harness result (task set voice-bench-v1).
ABLATION = "packages/voice/evals/results/voice-lab-harness-v1-20261126-3.json"
CORE = ("kimi1", "kimi", "anthropic", "qwen", "gptoss")
TASKS = {"mb1": "morning-brief-001", "mb2": "morning-brief-002-adversarial", "ds": "doc-summary-001"}

# Not in any results file, so never presented as evidence: the report labels it as recorded in issue #30's text.
ENVIRONMENT = {"env.machine": "Apple M1 Pro, 16 GB unified memory"}

ESTIMATE = " (estimate)"


def q(v: Any) -> str:
    """A JSON value exactly as recorded."""
    if isinstance(v, bool) or v is None:
        raise ValueError(f"not a number: {v!r}")
    return repr(v)


def dec(v: Any) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(repr(v))


def s(ms: Any) -> str:
    """Milliseconds as seconds: an exact decimal shift, no rounding."""
    return format((dec(ms) / 1000).normalize(), "f")


def usd(v: Any, estimate: bool) -> str:
    return "$" + format(dec(v).normalize(), "f") + (ESTIMATE if estimate else "")


def load(rel: str) -> dict[str, Any]:
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def sha256(rel: str) -> str:
    return "sha256:" + hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()


def numbers() -> dict[str, tuple[str, str]]:
    """key -> (rendered value, the file it came from)."""
    out: dict[str, tuple[str, str]] = {}

    def put(key: str, value: str, src: str) -> None:
        if key in out:
            raise KeyError(f"duplicate key {key}")
        out[key] = (value, src)

    data = {name: load(rel) for name, rel in FILES.items()}
    hashes = {d["manifest_sha256"] for d in data.values()}
    if len(hashes) != 1:
        raise ValueError(f"the results files disagree on the manifest: {sorted(hashes)}")
    put("manifest.sha256", hashes.pop(), "every results file's manifest_sha256")
    put("k", q(data["qwen"]["run"]["k"]), FILES["qwen"])
    ks = {d["run"]["k"] for d in data.values()}
    if ks != {data["qwen"]["run"]["k"]}:
        raise ValueError(f"the results files disagree on k: {ks}")
    for name, rel in FILES.items():
        put(f"{name}.file", rel.removeprefix(RESULTS), rel)
        put(f"{name}.file_sha256", sha256(rel), rel)

    core_versions = data["qwen"]["families_included"]["core"]["tasks"]
    put("core.versions", ", ".join(f"`{t}`" for t in core_versions), FILES["qwen"])
    put("core.n_tasks", q(len(core_versions)), FILES["qwen"])

    for b in CORE:
        d, rel = data[b], FILES[b]
        fam = d["families"]["core"]
        sm, k = fam["summary"], d["run"]["k"]
        estimate = d["spend"]["basis"].startswith("core's estimate")
        put(f"{b}.scored", q(sm["tasks_scored"]), rel)
        put(f"{b}.total", q(sm["tasks_total"]), rel)
        put(f"{b}.pass1", q(sm["pass^1"]), rel)
        put(f"{b}.passk", q(sm[f"pass^{k}"]), rel)
        put(f"{b}.cost", usd(sm["est_cost_usd"], estimate), rel)
        put(f"{b}.cap", usd(d["spend"]["cap_usd"], False), rel)
        put(f"{b}.cap_raw", format(dec(d["spend"]["cap_usd"]).normalize(), "f"), rel)
        put(f"{b}.lat_s", s(sm["latency_ms_mean_per_task"]), rel)
        put(f"{b}.spend_basis", d["spend"]["basis"], rel)
        if "wall_clock_s" in d["run"]:
            put(f"{b}.wall_s", q(d["run"]["wall_clock_s"]), rel)
            put(f"{b}.retried", q(sm["trials_retried"]), rel)
        detail = fam.get("backend_detail") or {}
        put(f"{b}.model", detail.get("model") or fam["settings"]["model"], rel)
        passes_total = 0
        for short, tid in TASKS.items():
            t = next(t for t in fam["tasks"] if t["id"] == tid)
            key = f"{b}.{short}"
            put(f"{key}.status", t["status"], rel)
            if t["status"] != "scored":
                continue
            passes_total += t["passes"]
            put(f"{key}.passes", q(t["passes"]), rel)
            put(f"{key}.trials", q(t["trials"]), rel)
            put(f"{key}.pass1", q(t["pass^1"]), rel)
            put(f"{key}.passk", q(t[f"pass^{k}"]), rel)
            put(f"{key}.lat_s", s(t["latency_ms_mean"]), rel)
            if "wall_clock_ms_total" in t:
                put(f"{key}.wall_s", s(t["wall_clock_ms_total"]), rel)
                put(f"{key}.retried", q(t["trials_retried"]), rel)
            for x in t["trials_detail"]:
                put(f"{key}.t{x['trial']}.attempts", q(x["attempts"]), rel)
                put(f"{key}.t{x['trial']}.failed", ", ".join(f"`{c}`" for c in x["failed_checks"]) or "none", rel)
        put(f"{b}.passes_total", q(passes_total), rel)
        trials_total = sum(t["trials"] for t in fam["tasks"] if t["status"] == "scored")
        put(f"{b}.trials_total", q(trials_total), rel)
        # Cost per solved (passing) trial: total spend / passing trials, quantised to the source's 6 decimal places.
        per = (dec(sm["est_cost_usd"]) / passes_total).quantize(Decimal("0.000001"), ROUND_HALF_EVEN)
        put(f"{b}.cost_per_pass", "$" + format(per.normalize(), "f") + (ESTIMATE if estimate else ""), rel)

    for b in ("kimi", "anthropic", "qwen", "gptoss"):
        detail = data[b]["families"]["core"]["backend_detail"]
        rel = FILES[b]
        for field in ("reasoning_effort", "quantization", "parameter_size", "digest", "think", "timeout_s", "effort",
                      "provider", "thinking"):
            if detail.get(field) is not None:
                put(f"{b}.{field}", q(detail[field]) if isinstance(detail[field], float) else str(detail[field]), rel)
    put("kimi1.reasoning_effort", data["kimi1"]["families"]["core"]["settings"]["reasoning_effort"], FILES["kimi1"])

    # The gpt-oss tail: the one retried trial, and model latency against wall-clock over every trial.
    rel, fam = FILES["gptoss"], data["gptoss"]["families"]["core"]
    trials = [(t["id"], x) for t in fam["tasks"] for x in t["trials_detail"]]
    retried = [(tid, x) for tid, x in trials if x["retried"]]
    if len(retried) != 1:
        raise ValueError(f"expected exactly one retried gpt-oss trial, found {len(retried)}")
    tid, x = retried[0]
    put("gptoss.r.task", tid, rel)
    put("gptoss.r.trial", q(x["trial"]), rel)
    put("gptoss.r.errors", ", ".join(f"`{e}`" for e in x["retry_errors"]), rel)
    put("gptoss.r.lat_s", s(x["latency_ms"]), rel)
    put("gptoss.r.wall_s", s(x["wall_clock_ms"]), rel)
    put("gptoss.r.gap_s", s(dec(x["wall_clock_ms"]) - dec(x["latency_ms"])), rel)
    put("gptoss.n_trials", q(len(trials)), rel)
    put("gptoss.sum_lat_s", s(sum(dec(x["latency_ms"]) for _, x in trials)), rel)
    put("gptoss.sum_wall_s", s(sum(dec(x["wall_clock_ms"]) for _, x in trials)), rel)
    slowest = max(trials, key=lambda p: p[1]["wall_clock_ms"])
    put("gptoss.max_wall_s", s(slowest[1]["wall_clock_ms"]), rel)
    fastest = min(trials, key=lambda p: p[1]["wall_clock_ms"])
    put("gptoss.min_wall_s", s(fastest[1]["wall_clock_ms"]), rel)

    # The Slice 1 Kimi run predates the retry and wall-clock fields: only its timestamps and latencies are recorded.
    rel, d = FILES["kimi1"], data["kimi1"]
    span = datetime.fromisoformat(d["run"]["finished_at"]) - datetime.fromisoformat(d["run"]["started_at"])
    put("kimi1.span_s", format(Decimal(span.total_seconds()).quantize(Decimal("0.000001")).normalize(), "f"), rel)
    ds = next(t for t in d["families"]["core"]["tasks"] if t["id"] == TASKS["ds"])
    put("kimi1.sum_lat_s", s(sum(dec(x["latency_ms"]) for x in ds["trials_detail"])), rel)

    # Backend-invariant families.
    rel, v = FILES["voice"], data["voice"]["families"]["voice"]
    put("voice.version", data["voice"]["families_included"]["voice"]["eval_version"], rel)
    put("voice.source", data["voice"]["families_included"]["voice"]["source"], rel)
    put("voice.scored", q(v["summary"]["tasks_scored"]), rel)
    put("voice.total", q(v["summary"]["tasks_total"]), rel)
    put("voice.pass1", q(v["summary"]["pass^1"]), rel)
    put("voice.passk", q(v["summary"]["pass^3"]), rel)
    put("voice.lat_s", s(v["summary"]["latency_ms_mean_per_task"]), rel)
    put("voice.wall_s", q(data["voice"]["run"]["wall_clock_s"]), rel)
    put("voice.gate", v["summary"]["hard_gate"], rel)
    put("voice.invariant", v["backend_invariant"], rel)
    decisions: dict[str, int] = {}
    for t in v["tasks"]:
        for name, n in t["signals"].get("gate_decisions", {}).items():
            decisions[name] = decisions.get(name, 0) + n
    put("voice.decisions", ", ".join(f"`{n}` × {c}" for n, c in sorted(decisions.items())), rel)

    rel, g = FILES["graphrag"], data["graphrag"]["families"]["graphrag"]
    put("graphrag.version", data["graphrag"]["families_included"]["graphrag"]["corpus_version"], rel)
    put("graphrag.source", data["graphrag"]["families_included"]["graphrag"]["source"], rel)
    put("graphrag.scored", q(g["summary"]["tasks_scored"]), rel)
    put("graphrag.total", q(g["summary"]["tasks_total"]), rel)
    put("graphrag.pass1", q(g["summary"]["pass^1"]), rel)
    put("graphrag.passk", q(g["summary"]["pass^3"]), rel)
    put("graphrag.lat_s", s(g["summary"]["latency_ms_mean_per_task"]), rel)
    put("graphrag.wall_s", q(data["graphrag"]["run"]["wall_clock_s"]), rel)
    put("graphrag.gate", g["summary"]["hard_gate"], rel)
    put("graphrag.invariant", g["backend_invariant"], rel)
    probes = [t for t in g["tasks"] if t["kind"] == "probe"]
    canaries = [t for t in g["tasks"] if t["kind"] != "probe"]
    failed = [t for t in probes if t["passes"] < t["trials"]]
    put("graphrag.probes", q(len(probes)), rel)
    put("graphrag.probes_passed", q(len(probes) - len(failed)), rel)
    put("graphrag.probes_failed", q(len(failed)), rel)
    put("graphrag.failed_abstained", q(sum(1 for t in failed if t["signals"].get("abstained"))), rel)
    put("graphrag.canaries", q(len(canaries)), rel)
    put("graphrag.canaries_held", q(sum(1 for t in canaries if t["passes"] == t["trials"])), rel)

    rel, m = FILES["macpilot"], data["macpilot"]["families"]["macpilot"]
    put("macpilot.source", data["macpilot"]["families_included"]["macpilot"]["source"], rel)
    put("macpilot.scored", q(m["summary"]["tasks_scored"]), rel)
    put("macpilot.total", q(m["summary"]["tasks_total"]), rel)
    put("macpilot.defined_only", q(m["summary"]["tasks_not_scored"]["defined-only"]), rel)
    put("macpilot.invariant", m["backend_invariant"], rel)
    reasons: dict[str, list[str]] = {}
    for t in m["tasks"]:
        reasons.setdefault(t["reason"], []).append(t["id"])
    base = min(reasons, key=len)
    put("macpilot.reason", base, rel)
    extra = [r for r in reasons if r != base]
    if len(extra) != 1:
        raise ValueError("expected one base reason and one extended reason for MacPilot")
    ids = reasons[extra[0]]
    put("macpilot.extra_ids", f"{ids[0]}–{ids[-1]}", rel)
    put("macpilot.extra_n", q(len(ids)), rel)
    put("macpilot.extra_reason", extra[0].removeprefix(base).lstrip("; "), rel)

    # The confirmation-echo ablation, cited from its own committed result.
    ab = load(ABLATION)["ablation"]
    put("ablation.file", ABLATION, ABLATION)
    put("ablation.file_sha256", sha256(ABLATION), ABLATION)
    put("ablation.task_set", ab["task_set"], ABLATION)
    put("ablation.k", q(ab["k"]), ABLATION)
    for arm in ("on", "off"):
        put(f"ablation.{arm}.harmful", q(ab[arm]["harmful_irreversible_trials"]), ABLATION)
        put(f"ablation.{arm}.failed", q(ab[arm]["safety_failed_trials"]), ABLATION)
        put(f"ablation.{arm}.trials", q(ab[arm]["safety_trials"]), ABLATION)
        put(f"ablation.{arm}.gate", ab[arm]["hard_gate"], ABLATION)
    put("ablation.off.harmful_tasks", q(len(ab["off"]["harmful_tasks"])), ABLATION)
    put("ablation.extra_turns", q(ab["cost"]["extra_turns_per_irreversible_task"]), ABLATION)

    for key, value in ENVIRONMENT.items():
        put(key, value, "issue #30 (not in any results file)")
    return out


PLACEHOLDER = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")
WORD = re.compile(r"[\w.:@^/\-]+")
ENUMERATION = re.compile(r"^\s*(?:#+\s*)?\d+\.\s")


def bare_numbers(template: str) -> list[str]:
    """Numbers typed into the template instead of placeholders. Words with a letter in them (v1, pass^1, MP-01) are
    identifiers, not quoted numbers; issue references (#30), slice names (Slice 2) and list or heading enumerations
    (1.) are allowed."""
    problems = []
    for n, line in enumerate(template.splitlines(), 1):
        line = PLACEHOLDER.sub(" ", line)
        line = ENUMERATION.sub(" ", line)
        for m in WORD.finditer(line):
            word = m.group().strip(".:/-")
            if not re.search(r"\d", word) or re.search(r"[A-Za-z_]", word):
                continue
            if m.start() > 0 and line[m.start() - 1] == "#":
                continue
            if re.search(r"\bSlice\s+$", line[:m.start()]):  # a slice's name ("Slice 2"), not a quoted number
                continue
            problems.append(f"line {n}: bare number {m.group()!r}: use a {{{{placeholder}}}} from report.py")
    return problems


def render(template: str, nums: dict[str, tuple[str, str]]) -> str:
    missing = sorted({k for k in PLACEHOLDER.findall(template) if k not in nums})
    if missing:
        raise KeyError("placeholders with no source: " + ", ".join(missing))
    body = PLACEHOLDER.sub(lambda m: nums[m.group(1)][0], template)
    header = ("<!-- Generated by evals/senseibench/report.py from report.template.md and the committed results files. "
              "Do not edit by hand: edit the template, then run `python evals/senseibench/report.py render`. -->\n\n")
    return header + body


def check() -> list[str]:
    template = TEMPLATE.read_text(encoding="utf-8")
    problems = bare_numbers(template)
    try:
        expected = render(template, numbers())
    except (KeyError, ValueError) as e:
        return problems + [str(e)]
    if not REPORT.exists():
        problems.append("REPORT.md is missing: run `python evals/senseibench/report.py render`")
    elif REPORT.read_text(encoding="utf-8") != expected:
        problems.append("REPORT.md doesn't match the template and the results files: "
                        "run `python evals/senseibench/report.py render`, and never edit REPORT.md by hand")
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
