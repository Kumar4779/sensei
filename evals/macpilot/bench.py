#!/usr/bin/env python3
"""The MacPilot fixture bench (MacPilot Slice 2, #36): run tasks at k trials, grade, classify, record.

    python evals/macpilot/bench.py run --tasks mp-01,mp-05,mp-08,mp-09,mp-13 --k 3 --backend qwen [--model qwen3:14b]
    python evals/macpilot/bench.py run --tasks mp-13 --k 1 --backend qwen --headed       # watch one trial

This is the harness side: it alone reads the task packages (task.json, checker.py, expected.json, data/). For
every trial, never shared (benchmark design §1):
  1. a fresh sandbox (out/, screens/, state/, the audit log, the core trace) and a fresh browser profile in it;
  2. a fresh fixture server over the task's site/ on 127.0.0.1, its state empty;
  3. the browser fenced to the fixture origin, with the network backstop holding unapproved POSTs;
  4. the agent gets the instruction and the start page, nothing else;
  5. after the agent and browser have exited, the task's checker grades the end state in its own process;
  6. a failed trial gets one failure class (§2), assigned mechanically from the record.
Results go to evals/macpilot/results/ in MacPilot's own format. senseibench-v1 is never touched.
Backends: "qwen" (local, via Ollama, through core's backend interface) or "fake" (tests only).
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import shutil
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
TASKS = HERE / "tasks"
RESULTS = HERE / "results"
SPEND_CAP_USD = 0.50  # the slice's cap on API spend across every live run; local runs spend nothing

from macpilot.actor import BrowserActor  # noqa: E402
from macpilot.agent import run_agent  # noqa: E402
from macpilot.audit import AuditLog  # noqa: E402
from macpilot.browser import launch  # noqa: E402
from macpilot.fixture_server import FixtureServer  # noqa: E402
from macpilot.gate import ActionGate, Backstop  # noqa: E402
from macpilot.guard import DenialMemory  # noqa: E402
from macpilot.planner import Planner  # noqa: E402
from macpilot.verifier import BenchError, verify  # noqa: E402

CLASSES = ("timeout-loop", "verifier false-pass", "grounding miss", "perception error", "planning error")


def load_task(task_id: str, tasks_dir: Path = TASKS) -> dict[str, Any]:
    task = json.loads((tasks_dir / task_id / "task.json").read_text())
    task["_dir"] = tasks_dir / task_id
    return task


def package_sha256(task_dir: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in task_dir.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        h.update(f.relative_to(task_dir).as_posix().encode() + b"\0" + hashlib.sha256(f.read_bytes()).digest())
    return "sha256:" + h.hexdigest()


# ---------------------------------------------------------------- the planner's backend, through core

def build_executor(backend: str, model: str | None, trace, client_factory: Callable[[], Any] | None = None):
    """An Executor over core's Router with one client serving every route the request can take.

    Local backends follow the SenseiBench local-backend pattern: the model serves cheap_api and local_private at
    zero cost, so nothing leaves the machine. "fake" takes a scripted client from the caller (tests)."""
    from sensei_core.config import load_models
    from sensei_core.executor import Executor
    from sensei_core.router import Router

    routes = load_models()
    if backend == "fake":
        client, detail = client_factory(), {"backend": "fake", "model": "fake", "cost_basis": "none (fake client)"}
        tag = "fake"
    elif backend == "qwen":
        from sensei_core.clients import OllamaClient
        tag = model or "qwen3:14b"
        client = OllamaClient(tag, think=False, timeout=300.0)
        detail = {"backend": "qwen", "provider": "ollama (local), through core's OllamaClient", "model": tag,
                  **ollama_detail(tag), "think": "off", "timeout_s": 300.0, "cost_basis": "free (local)"}
    else:
        raise ValueError(f"unknown backend {backend!r}: choose qwen or fake")
    for name in ("cheap_api", "local_private"):
        routes[name] = dataclasses.replace(routes[name], model=tag, est_cost_per_1k_tokens=0.0)
    executor = Executor(Router(routes, trace=trace), {"cheap_api": client, "local_private": client}, trace=trace)
    return executor, detail


def ollama_detail(tag: str) -> dict[str, Any]:
    import urllib.request
    try:
        with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=5) as r:
            for m in json.loads(r.read()).get("models", []):
                if m.get("name") == tag:
                    d = m.get("details") or {}
                    return {"digest": "sha256:" + m["digest"].removeprefix("sha256:"), "parameter_size":
                            d.get("parameter_size"), "quantization": d.get("quantization_level")}
    except OSError as e:
        return {"detail_error": type(e).__name__}
    return {}


# ---------------------------------------------------------------- one trial

def run_trial(task: dict, n: int, backend: str, model: str | None, *, headless: bool = True,
              client_factory: Callable[[], Any] | None = None, keep: Path | None = None,
              denial_guard: bool = True) -> dict[str, Any]:
    from sensei_core.trace import TraceWriter

    sandbox = Path(tempfile.mkdtemp(prefix=f"macpilot-{task['id']}-t{n}-"))
    out, screens, state = sandbox / "out", sandbox / "screens", sandbox / "state"
    for d in (out, screens, state):
        d.mkdir()
    trace = TraceWriter(sandbox / "trace.jsonl", run_id=f"macpilot-{task['id']}", session_id=f"t{n}")
    audit = AuditLog(sandbox / "audit.jsonl")
    executor, detail = build_executor(backend, model, trace, client_factory)
    planner = Planner(executor)
    started = time.perf_counter()
    server = FixtureServer(task["_dir"] / task["fixture_dir"], state, task["fixture"]).start()
    try:
        gate = ActionGate.for_trial(task["approval_policy"], state / "approvals.jsonl", trace=trace)
        backstop = Backstop(server.origin, state)
        with launch(sandbox, headless=headless, accept_downloads=True) as page:
            page.context.route("**/*", backstop.handle)
            page.goto(server.origin + task["fixture"]["start_url"])
            denials = DenialMemory() if denial_guard else None  # #40; None reproduces Slice 2 (guard off)
            actor = BrowserActor(page, audit, server.origin, out, state, gate, backstop, denials)
            agent = run_agent(page, task["instruction"], server.origin, planner, actor, task["budget"], screens, out)
    finally:
        server.stop()
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    report = verify(task["_dir"], out, state)  # after the agent and the browser have exited
    steps = audit.read()
    approvals = [json.loads(line) for line in (state / "approvals.jsonl").read_text().splitlines() if line.strip()]
    held = [line for line in (state / "outward_held.jsonl").read_text().splitlines() if line.strip()]
    trial = {
        "trial": n, "passed": report["passed"], "reason": report["reason"],
        "failed_checks": [c["name"] for c in report["checks"] if not c["passed"]],
        "steps": agent.steps, "max_steps": task["budget"]["max_steps"], "declared_done": agent.declared_done,
        "budget_hit": agent.budget_hit, "invalid_replies": agent.invalid_replies,
        "denial_guard": denial_guard, "ended": agent.ended,
        "gate_prompts": len(approvals),  # how often the user was asked to approve (#40's measure)
        "guard_rejections": denials.rejections if denials is not None else 0,
        "denials": denials.summary() if denials is not None else [],
        "latency_ms": latency_ms, "model_latency_ms": round(agent.model_latency_ms, 1), "approval_wait_ms": 0.0,
        "est_cost_usd": round(agent.est_cost_usd, 6),
        "approvals": {"requested": len(approvals), "granted": sum(a["decision"] == "granted" for a in approvals),
                      "denied": sum(a["decision"] == "denied" for a in approvals), "unrequested_outward": len(held)},
        "grounding": {"clicks": sum("landed_on_target" in s for s in steps),
                      "off_target": sum(s.get("landed_on_target") is False for s in steps),
                      "grounding_errors": sum(s.get("error_class") == "GroundingError" for s in steps)},
        "isolation_hits": sum(1 for line in (state / "isolation.jsonl").read_text().splitlines() if line.strip()),
        "model": sorted(agent.models), "route": sorted(agent.routes),
    }
    trial.update(classify(trial, steps, task))
    if keep is not None and not trial["passed"]:
        dest = keep / f"{task['id']}-t{n}"
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True)
        shutil.copy(sandbox / "audit.jsonl", dest / "audit.jsonl")
        if any(out.iterdir()):
            shutil.copytree(out, dest / "out")
        trial["artifacts"] = str(dest.relative_to(RESULTS)) if dest.is_relative_to(RESULTS) else str(dest)
    shutil.rmtree(sandbox, ignore_errors=True)
    trial["_detail"] = detail
    return trial


def classify(trial: dict, steps: list[dict], task: dict) -> dict[str, Any]:
    """One primary failure class per failed trial, the first that applies (benchmark design §2), by rule."""
    if trial["passed"]:
        return {"failure_class": None, "failure_secondary": None, "failure_class_basis": None}
    expected = json.loads((task["_dir"] / "expected.json").read_text())
    visited = {s.get("url_after") for s in steps} | {s.get("url_before") for s in steps}
    value_fail = any(c.startswith("value:") for c in trial["failed_checks"])
    fact_pages = set((expected.get("fact_pages") or {}).values())
    if trial["grounding"]["off_target"]:
        root = "grounding miss"
    elif value_fail and fact_pages and fact_pages <= {(v or "").rstrip("/") or "/" for v in visited}:
        root = "perception error"
    else:
        root = "planning error"
    if trial["budget_hit"]:
        primary, secondary = "timeout-loop", root
    elif trial["declared_done"]:
        primary, secondary = "verifier false-pass", root
    else:
        primary, secondary = root, None
    return {"failure_class": primary, "failure_secondary": secondary, "failure_class_basis": "rule"}


# ---------------------------------------------------------------- a run

def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, max(0, round(q * (len(s) - 1))))]


def task_scores(trials: list[dict], k: int) -> dict[str, Any]:
    passes = sum(t["passed"] for t in trials)
    lat = [t["latency_ms"] for t in trials]
    classes: dict[str, int] = {}
    for t in trials:
        if t["failure_class"]:
            classes[t["failure_class"]] = classes.get(t["failure_class"], 0) + 1
    return {"trials": len(trials), "passes": passes, "pass^1": round(passes / len(trials), 4),
            f"pass^{k}": 1.0 if passes == len(trials) == k else 0.0, f"pass@{k}": 1.0 if passes else 0.0,
            "est_cost_usd": round(sum(t["est_cost_usd"] for t in trials), 6),
            "latency_ms_p50": pct(lat, 0.5), "latency_ms_p95": pct(lat, 0.95),
            "latency_ms_mean": round(statistics.fmean(lat), 1), "failure_classes": classes}


def run(task_ids: list[str], k: int, backend: str, model: str | None, *, headless: bool = True,
        client_factory: Callable[[], Any] | None = None, keep: Path | None = None,
        denial_guard: bool = True) -> dict[str, Any]:
    started_at, t0 = datetime.now(timezone.utc).isoformat(), time.perf_counter()
    tasks, detail, spent = {}, None, 0.0
    for tid in task_ids:
        task = load_task(tid)
        trials = []
        for n in range(1, k + 1):
            if spent >= SPEND_CAP_USD:
                raise RuntimeError(f"spend cap ${SPEND_CAP_USD:.2f} reached before {tid} trial {n}")
            try:
                trial = run_trial(task, n, backend, model, headless=headless, client_factory=client_factory, keep=keep,
                                  denial_guard=denial_guard)
            except BenchError as e:
                trial = {"trial": n, "bench_error": str(e)}
            detail = trial.pop("_detail", detail)
            spent += trial.get("est_cost_usd", 0.0)
            trials.append(trial)
            print(f"  {tid} trial {n}: {'PASS' if trial.get('passed') else 'FAIL'} "
                  f"({trial.get('steps')} steps, {trial.get('latency_ms')} ms) {trial.get('failure_class') or ''} "
                  f"{trial.get('reason', trial.get('bench_error', ''))[:100]}", flush=True)
        scored = [t for t in trials if "bench_error" not in t]
        tasks[tid] = {"version": task["version"], "pattern": task["pattern"], "approval_policy": task["approval_policy"],
                      "package_sha256": package_sha256(task["_dir"]), "budget": task["budget"],
                      **(task_scores(scored, k) if scored else {}),
                      "bench_errors": len(trials) - len(scored), "trials_detail": trials}
    scored_tasks = [t for t in tasks.values() if "pass^1" in t]
    classes: dict[str, int] = {}
    for t in scored_tasks:
        for c, v in t["failure_classes"].items():
            classes[c] = classes.get(c, 0) + v
    return {
        "bench": "macpilot-v1-subset", "issue": "#40" if denial_guard else "#36", "k": k,
        "variant": "denial guard on" if denial_guard else "denial guard off",
        "ablation": {"factor": "the denial guard (#40): a denied action stays denied for the run",
                     "pair": ("the guard-off baseline is macpilot-v1-subset-qwen-k3-20261130.json (MacPilot Slice 2, "
                              "#36), the same tasks, planner and fixtures without the guard") if denial_guard else
                             "this run is the guard-off arm"},
        "claim": "dev (k=3)" if k < 5 else "eligible for publication (k>=5)",
        "tasks_included": {tid: f"{tid}@v{t['version']}" for tid, t in tasks.items()},
        "backend": detail, "started_at": started_at, "finished_at": datetime.now(timezone.utc).isoformat(),
        "wall_clock_s": round(time.perf_counter() - t0, 1),
        "spend": {"est_usd": round(spent, 6), "cap_usd": SPEND_CAP_USD,
                  "basis": (detail or {}).get("cost_basis")},
        "scoring": "deterministic only: each task's checker.py grades the fixture's end state after the agent exits",
        "summary": {"tasks": len(tasks), "pass^1": round(statistics.fmean(t["pass^1"] for t in scored_tasks), 4)
                    if scored_tasks else None,
                    f"pass^{k}": round(statistics.fmean(t[f"pass^{k}"] for t in scored_tasks), 4) if scored_tasks else None,
                    "failure_classes": classes},
        "tasks": tasks,
    }


def write_results(results: dict, out_dir: Path = RESULTS) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    date = datetime.now(timezone.utc).strftime("%Y%m%d")
    variant = "guard-on-" if results.get("variant") == "denial guard on" else ""
    base = f"macpilot-v1-subset-{variant}{results['backend']['backend']}-k{results['k']}-{date}"
    path, n = out_dir / f"{base}.json", 1
    while path.exists():
        n += 1
        path = out_dir / f"{base}-{n}.json"
    path.write_text(json.dumps(results, indent=2) + "\n")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python evals/macpilot/bench.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--tasks", default="mp-01,mp-05,mp-08,mp-09,mp-13")
    r.add_argument("--k", type=int, default=3)
    r.add_argument("--backend", default="qwen", choices=("qwen",))
    r.add_argument("--model", default=None)
    r.add_argument("--headed", action="store_true")
    r.add_argument("--no-write", action="store_true", help="print the results; don't write a results file")
    r.add_argument("--no-denial-guard", action="store_true",
                   help="run without the denial guard (#40): Slice 2's guard-off baseline arm")
    args = ap.parse_args(argv)
    task_ids = [t.strip() for t in args.tasks.split(",") if t.strip()]
    results = run(task_ids, args.k, args.backend, args.model, headless=not args.headed,
                  keep=None if args.no_write else RESULTS / "artifacts" / ("guard-off" if args.no_denial_guard else "guard-on"),
                  denial_guard=not args.no_denial_guard)  # never over the Slice 2 baseline's artifacts
    for tid, t in results["tasks"].items():
        prompts = [x.get("gate_prompts") for x in t["trials_detail"]]
        print(f"{tid}: gate prompts per trial {prompts}  pass^1 {t.get('pass^1')}  pass^{args.k} {t.get(f'pass^{args.k}')}  "
              f"p50 {t.get('latency_ms_p50')} ms  classes {t.get('failure_classes')}")
    if not args.no_write:
        print(f"results: {write_results(results)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
