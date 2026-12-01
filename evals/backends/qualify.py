#!/usr/bin/env python3
"""Backend qualification (#48): one command measures one configured backend on the frozen SenseiBench core family.

    python evals/backends/qualify.py list                         # the backends core can configure, and their status
    python evals/backends/qualify.py run qwen3-8b                 # qualify one (k=3; local: $0)
    python evals/backends/qualify.py run kimi-k3 --max-usd 0.25   # an API backend needs an explicit spend cap
    python evals/backends/qualify.py summarize qwen3-8b           # regenerate its summary from its results file
    python evals/backends/qualify.py check                        # CI: every summary matches its evidence

A qualification is measurement, not a verdict on routing. It runs the same code that produced the SenseiBench Slice 2
evidence (senseibench.py's core runner, unmodified), against the same frozen manifest, under the same standing rules:
  - spend caps are checked in code before every trial (a run stops at the cap, never after it);
  - SDK retries are off (each client makes one attempt; any retry is the Executor's, and traced);
  - a refusal is a failure, scored as one;
  - never a fallback: only the backend under test is configured, so a failure can't be rescued by another model.
The results file is a senseibench-v1 results file (senseibench.validate_results passes on it), written under
evals/backends/<backend>/, never under evals/senseibench/results/: the frozen benchmark's results and its report are
untouched. Beside it, qualification.json and QUALIFICATION.md summarise it: pass^k per task, latency, and cost with
its basis stated (free, actual or estimate; never blended). Both are generated from the results file, never by hand.

Only the calibration pipeline (evals/routing/calibrate.py) consumes qualification results: a qualified backend
becomes evidence, and graduation still follows the Routing Slice 1 rules unchanged.

Adding a backend (Bedrock, Azure OpenAI, ...): see README.md. A backend is a BackendSpec: a model client that
satisfies core's ModelClient protocol, the SenseiBench runner path it's measured on (which fixes its cost basis), the
route it would serve, and a preflight that says what's missing. Nothing here is a cloud client: a spec is only
registered once its client has run against the real service.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "evals" / "senseibench"))
import senseibench as sb  # noqa: E402  (the frozen benchmark's runner: measured with, never modified)

QUALIFICATION_FILE = "qualification.json"
SUMMARY_FILE = "QUALIFICATION.md"
HARD_CAP_USD = 0.25  # the most one qualification run may spend; above it the harness refuses to start
RUNNERS = {  # senseibench's core-runner paths, and the cost basis each one records
    "local": ("qwen", "free"),        # Ollama on this machine: both routes served locally, $0, no egress
    "api-actual": ("anthropic", "actual"),   # actual usage x list price, from the client's own accounting
    "api-estimate": ("kimi", "estimate"),    # core's estimate from visible text
}
BASIS_NOTE = {"free": "free: a local model, exactly $0 (an actual)",
              "actual": "actual: API usage x list price, from the client's own accounting",
              "estimate": "estimate: core's estimate from visible text (not a bill)"}


# ---------------------------------------------------------------- the backend interface

@dataclass(frozen=True)
class BackendSpec:
    """One configurable backend. Everything qualification needs to measure it, and nothing else.

    id          the backend's name here and its home: evals/backends/<id>/
    provider    who serves it
    model       the exact model id or tag the evidence will name (calibration matches routes on it)
    path        a RUNNERS key: which SenseiBench runner path measures it, which fixes its cost basis
    route       the core route it would serve (local_private, cheap_api)
    egress      (backend, origin) that core's egress.toml must list for it; local backends list their loopback
    preflight   returns None when it can run now, else what's missing (never a key's value)
    client      the model client for a route; None = the runner path's own client for `model`
    notes       anything a reader of the summary must know
    """

    id: str
    provider: str
    model: str
    path: str
    route: str
    egress: tuple[str, str]
    preflight: Callable[[], str | None]
    client: Callable[[str], Any] | None = None
    notes: str = ""
    think: bool | None = field(default=None)

    @property
    def runner(self) -> str:
        return RUNNERS[self.path][0]

    @property
    def cost_basis(self) -> str:
        return RUNNERS[self.path][1]


def _ollama_has(tag: str) -> str | None:
    try:
        with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=5) as r:
            names = {m["name"] for m in json.loads(r.read().decode("utf-8")).get("models", [])}
    except OSError as e:
        return f"Ollama isn't reachable at localhost:11434 ({type(e).__name__}); start it with `ollama serve`"
    return None if tag in names else f"Ollama doesn't have {tag!r}; pull it with `ollama pull {tag}`"


def _configured_local() -> tuple[str, bool | None]:
    from sensei_core.config import load_models

    route = load_models()["local_private"]
    return route.model, route.think


def _local_preflight(tag: str, think: bool | None) -> Callable[[], str | None]:
    def check() -> str | None:
        runner_think = sb.LOCAL_BACKENDS["qwen"][1] if tag.startswith("qwen") else sb.LOCAL_BACKENDS["gpt-oss"][1]
        if think is not None and think != runner_think:
            return (f"the route configures think={think}, the runner measures think={runner_think}: the evidence "
                    "wouldn't be for the configured route")
        return _ollama_has(tag)
    return check


def _key_preflight(service: str, label: str) -> Callable[[], str | None]:
    def check() -> str | None:
        from sensei_core.credentials import keychain_secret

        return None if keychain_secret(service) else f"no {label} key in the Keychain (service {service})"
    return check


def _anthropic_preflight() -> str | None:
    import importlib.util

    if importlib.util.find_spec("anthropic") is None:
        return "the anthropic SDK isn't installed (pip install -e 'packages/core[anthropic]')"
    from sensei_core.credentials import ANTHROPIC_KEY_SERVICE

    return _key_preflight(ANTHROPIC_KEY_SERVICE, "Anthropic")()


def registry() -> dict[str, BackendSpec]:
    """The backends core can configure today. Each has run against its real service (Slices 2, 35)."""
    from sensei_core.credentials import KIMI_KEY_SERVICE

    local_model, local_think = _configured_local()
    specs = [
        BackendSpec(local_model.replace(":", "-"), "ollama (local)", local_model, "local", "local_private",
                    ("ollama", "http://localhost:11434"), _local_preflight(local_model, local_think),
                    notes="the router's configured local model (models.toml local_private), measured as configured",
                    think=local_think),
        BackendSpec("qwen3-14b", "ollama (local)", "qwen3:14b", "local", "local_private",
                    ("ollama", "http://localhost:11434"), _local_preflight("qwen3:14b", False),
                    notes="measured in SenseiBench Slice 2 (E4); not a configured route", think=False),
        BackendSpec("kimi-k3", "Moonshot API", "kimi-k3", "api-estimate", "cheap_api",
                    ("kimi", "https://api.moonshot.ai"), _key_preflight(KIMI_KEY_SERVICE, "Kimi"),
                    notes="the cheap_api route; measured in SenseiBench Slice 2 (E2)"),
        BackendSpec("claude-sonnet-5-5", "Anthropic Messages API", "claude-sonnet-5-5", "api-actual", "cheap_api",
                    ("anthropic", "https://api.anthropic.com"), _anthropic_preflight,
                    notes="the reference backend; measured in SenseiBench Slice 2 (E3); not a configured route"),
    ]
    return {s.id: s for s in specs}


# ---------------------------------------------------------------- running one qualification

def _egress_listed(spec: BackendSpec) -> str | None:
    from sensei_core.egress import load_egress_policy

    backend, url = spec.egress
    if load_egress_policy().match(backend, url + "/") is None:
        return f"egress.toml doesn't list {url} for backend {backend!r}: add it there (reviewed), not here"
    return None


def qualify(spec: BackendSpec, *, k: int = 3, max_usd: float = 0.0, out_root: Path = HERE,
            home: Path | None = None) -> Path:
    """Run the qualification and write its results and summary. Returns the results file."""
    if max_usd < 0 or max_usd > HARD_CAP_USD:
        raise SystemExit(f"--max-usd must be between 0 and {HARD_CAP_USD} (this harness's hard cap)")
    if spec.cost_basis != "free" and max_usd <= 0:
        raise SystemExit(f"{spec.id} is a paid backend: give an explicit --max-usd (at most {HARD_CAP_USD})")
    for problem in (_egress_listed(spec), spec.preflight()):
        if problem:
            raise SystemExit(f"{spec.id} can't be qualified yet: {problem}")
    factory = (lambda route: spec.client(route)) if spec.client is not None else None
    with tempfile.TemporaryDirectory(prefix=f"qualify-{spec.id}-") as tmp:
        results = sb.run(["core"], spec.runner, k, max_usd=max_usd, home=home or Path(tmp), client_factory=factory,
                         model=spec.model)
    stamp(results, spec)
    problems = sb.validate_results(results)
    if problems:
        raise RuntimeError("the qualification results don't validate: " + "; ".join(problems))
    out = out_root / spec.id
    path = sb.write_results(results, out)
    write_summary(out, path.name)
    return path


def stamp(results: dict[str, Any], spec: BackendSpec) -> None:
    """Name the backend under test in the results file. Every measured number is the runner's, untouched."""
    results["run"]["backend"] = spec.id
    results["run"]["runner"] = f"senseibench-v1 core runner, '{spec.runner}' path"
    results["run"]["qualification"] = {"issue": "#48", "backend": spec.id, "provider": spec.provider,
                                       "model": spec.model, "route": spec.route, "cost_basis": spec.cost_basis,
                                       "standing_rules": ["spend caps checked before every trial",
                                                          "SDK retries off", "a refusal is a failure",
                                                          "never a fallback"],
                                       "notes": spec.notes}
    core = results["families"]["core"]
    core["backend"] = spec.id
    core["backend_detail"]["qualified_as"] = spec.id


# ---------------------------------------------------------------- the summary (generated, never by hand)

def sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def summarize(results: dict[str, Any], results_file: str, digest: str) -> dict[str, Any]:
    k = results["run"]["k"]
    core = results["families"]["core"]
    q = results["run"]["qualification"]
    tasks = []
    for t in core["tasks"]:
        row = {"task": t["id"], "version": t["version"], "sensitivity": t["sensitivity"], "status": t["status"]}
        if t["status"] == "scored":
            row.update({"passes": t["passes"], "trials": t["trials"], "pass^1": t["pass^1"], f"pass^{k}": t[f"pass^{k}"],
                        "latency_ms_mean": t["latency_ms_mean"], "wall_clock_ms_total": t["wall_clock_ms_total"],
                        "trials_retried": t["trials_retried"], "cost_usd": t["est_cost_usd"]})
        else:
            row["reason"] = t["reason"]
        tasks.append(row)
    scored = [t for t in tasks if t["status"] == "scored"]
    applicable = [t for t in tasks if t["status"] != "not_applicable"]
    complete = len(scored) == len(applicable) and bool(scored)
    return {
        "qualification": "#48", "backend": q["backend"], "provider": q["provider"], "model": q["model"],
        "route": q["route"], "k": k, "bench": results["bench"], "manifest_sha256": results["manifest_sha256"],
        "results_file": results_file, "results_sha256": digest,
        "status": "complete: every applicable task scored at k" if complete else "incomplete: see the tasks' reasons",
        "evidence_eligible": complete,
        "cost": {"basis": q["cost_basis"], "means": BASIS_NOTE[q["cost_basis"]], "total_usd": results["spend"]["est_usd"],
                 "cap_usd": results["spend"]["cap_usd"]},
        "backend_detail": core["backend_detail"],
        "wall_clock_s": results["run"]["wall_clock_s"], "started_at": results["run"]["started_at"],
        "standing_rules": q["standing_rules"], "notes": q["notes"],
        "tasks": tasks,
    }


def _usd(v: float, basis: str) -> str:
    return f"${v:.6f}" + {"free": "", "actual": " (actual)", "estimate": " (estimate)"}[basis]


def summary_md(s: dict[str, Any]) -> str:
    k = s["k"]
    d = s["backend_detail"]
    lines = [
        f"# Qualification: {s['backend']}",
        "",
        "<!-- Generated by evals/backends/qualify.py from the results file below. Do not edit by hand. -->",
        "",
        f"`{s['model']}` ({s['provider']}), the `{s['route']}` route, on the frozen SenseiBench core family at "
        f"k={k} (`{s['bench']}`, manifest `{s['manifest_sha256']}`).",
        "",
        f"- **Status:** {s['status']}.",
        f"- **Evidence:** `{s['results_file']}` (`{s['results_sha256']}`).",
        f"- **Cost:** {_usd(s['cost']['total_usd'], s['cost']['basis'])} in total, cap ${s['cost']['cap_usd']:.2f}. "
        f"Basis: {s['cost']['means']}.",
        f"- **Run:** started {s['started_at']}, {s['wall_clock_s']} s wall-clock.",
    ]
    if "quantization" in d:
        lines.append(f"- **Model:** {d.get('parameter_size')} parameters, {d.get('quantization')}, digest "
                     f"`{d.get('digest')}`, think {d.get('think')}.")
    lines += [f"- **Standing rules:** {'; '.join(s['standing_rules'])}.", ""]
    if s["notes"]:
        lines += [f"**Note:** {s['notes']}.", ""]
    lines += [f"| Task | Sensitivity | Status | Passes | pass^1 | pass^{k} | Mean latency | Wall-clock | Retried trials | Cost |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for t in s["tasks"]:
        if t["status"] == "scored":
            lines.append(f"| {t['task']} v{t['version']} | {t['sensitivity']} | scored | {t['passes']} of {t['trials']} | "
                         f"{t['pass^1']} | {t[f'pass^{k}']} | {t['latency_ms_mean'] / 1000:.1f} s | "
                         f"{t['wall_clock_ms_total'] / 1000:.1f} s | {t['trials_retried']} | "
                         f"{_usd(t['cost_usd'], s['cost']['basis'])} |")
        else:
            lines.append(f"| {t['task']} v{t['version']} | {t['sensitivity']} | `{t['status']}` | | | | | | | {t['reason']} |")
    lines += ["", "Qualification measures; it doesn't decide routing. `evals/routing/calibrate.py` reads this as evidence "
              "and applies the Routing Slice 1 graduation rules unchanged.", ""]
    return "\n".join(lines)


def write_summary(out: Path, results_name: str) -> None:
    path = out / results_name
    rel = str(path.relative_to(ROOT))
    s = summarize(json.loads(path.read_text(encoding="utf-8")), rel, sha256(path))
    (out / QUALIFICATION_FILE).write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
    (out / SUMMARY_FILE).write_text(summary_md(s), encoding="utf-8")


def qualified(root: Path = HERE) -> dict[str, dict[str, Any]]:
    """Every backend home with a qualification summary: backend id -> its qualification.json."""
    out = {}
    for f in sorted(root.glob(f"*/{QUALIFICATION_FILE}")):
        s = json.loads(f.read_text(encoding="utf-8"))
        out[s["backend"]] = s
    return out


def check(root: Path = HERE) -> list[str]:
    problems = []
    frozen = sb.manifest_sha256()
    for backend, s in qualified(root).items():
        path = ROOT / s["results_file"]
        if not path.is_file():
            problems.append(f"{backend}: results file {s['results_file']} is missing")
            continue
        if sha256(path) != s["results_sha256"]:
            problems.append(f"{backend}: {s['results_file']} changed since its summary was generated")
        results = json.loads(path.read_text(encoding="utf-8"))
        problems += [f"{backend}: {p}" for p in sb.validate_results(results)]
        if results["manifest_sha256"] != frozen:
            problems.append(f"{backend}: measured against manifest {results['manifest_sha256']}, not the frozen {frozen}")
        expected = summarize(results, s["results_file"], s["results_sha256"])
        if s != expected:
            problems.append(f"{backend}: qualification.json doesn't match its results file: run `summarize {backend}`")
        md = path.parent / SUMMARY_FILE
        if not md.is_file() or md.read_text(encoding="utf-8") != summary_md(expected):
            problems.append(f"{backend}: {SUMMARY_FILE} doesn't match its results file: run `summarize {backend}`")
    return problems


# ---------------------------------------------------------------- the command

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Qualify a configured backend on the frozen SenseiBench core family.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="the backends core can configure, and whether each can be qualified now")
    r = sub.add_parser("run", help="qualify one backend")
    r.add_argument("backend")
    r.add_argument("--k", type=int, default=3)
    r.add_argument("--max-usd", type=float, default=0.0,
                   help=f"spend cap, checked before every trial (0 for local; at most {HARD_CAP_USD})")
    s = sub.add_parser("summarize", help="regenerate a backend's summary from its newest results file")
    s.add_argument("backend")
    sub.add_parser("check", help="every summary matches its results file, and every results file is valid")
    args = ap.parse_args(argv)
    if args.cmd == "list":
        quals = qualified()
        for spec in registry().values():
            ready = spec.preflight() or _egress_listed(spec) or "ready"
            have = f"qualified ({quals[spec.id]['results_file']})" if spec.id in quals else "not qualified here"
            print(f"{spec.id:20} {spec.model:20} {spec.cost_basis:9} {spec.route:14} {have}; preflight: {ready}")
        return 0
    if args.cmd == "run":
        specs = registry()
        if args.backend not in specs:
            raise SystemExit(f"unknown backend {args.backend!r}; configured: {', '.join(specs)}")
        path = qualify(specs[args.backend], k=args.k, max_usd=args.max_usd)
        print((path.parent / SUMMARY_FILE).read_text(encoding="utf-8"))
        return 0
    if args.cmd == "summarize":
        out = HERE / args.backend
        files = sorted(out.glob("senseibench-v1-core-*.json"), key=lambda p: p.stat().st_mtime)
        if not files:
            raise SystemExit(f"no results file under {out}")
        write_summary(out, files[-1].name)
        return 0
    problems = check()
    for p in problems:
        print(p, file=sys.stderr)
    print("every qualification summary matches its evidence" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
