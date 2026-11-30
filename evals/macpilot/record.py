#!/usr/bin/env python3
"""Record real MacPilot runs, with the verifier's verdict on screen (#38).

    python evals/macpilot/record.py mp-05 [--model qwen3:14b]   # one real run -> recordings/mp-05.webm + .json

The run uses the committed bench's setup: the task's local fixture site, a fresh profile and sandbox, the local
planner through core's backend interface, the same grounder, actor, core's PermissionGate and the task's checker.
Three things are added, and none of them can change an outcome:
  - Playwright's video capture of the browser;
  - a caption, display-only, drawn after each step from the actor's own outcome and audit line (the action, the
    gate's decision, any approval). It's a <div> with pointer-events: none: the perception snapshot reads no div,
    and clicks pass through it, so the planner sees exactly what it would see without it (a test checks this);
  - the verdict card: after the agent's loop has ended and the fixture server has stopped, the task's checker
    runs in its own process, and its JSON result is rendered full-screen for the recording's last seconds.
The video is then trimmed of the blank lead-in before the first page (dead air at the start only) and re-encoded
small. One recording is one run: it is labelled as such, and it never touches the committed k=3 results.
"""
from __future__ import annotations

import argparse
import html
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bench  # noqa: E402  (the committed bench's harness: same task loading, executor, classification)

from macpilot.actor import BrowserActor  # noqa: E402
from macpilot.agent import run_agent  # noqa: E402
from macpilot.audit import AuditLog  # noqa: E402
from macpilot.browser import launch  # noqa: E402
from macpilot.fixture_server import FixtureServer  # noqa: E402
from macpilot.gate import ActionGate, Backstop  # noqa: E402
from macpilot.planner import Planner  # noqa: E402
from macpilot.verifier import verify  # noqa: E402

RECORDINGS = HERE / "recordings"
VERDICT_HOLD_MS = 6000
LEAD_IN_KEEP_S = 0.3  # keep this much before the first page appears

CAPTION_JS = r"""
([lines, status]) => {
  let box = document.getElementById('__macpilot_caption');
  if (!box) {
    box = document.createElement('div');
    box.id = '__macpilot_caption';
    box.setAttribute('aria-hidden', 'true');
    box.style.cssText = 'position:fixed;left:12px;right:12px;bottom:12px;z-index:2147483647;pointer-events:none;' +
      'background:rgba(10,14,24,.86);color:#e8ecf5;font:13px/1.45 ui-monospace,Menlo,monospace;padding:10px 14px;' +
      'border-radius:10px;box-shadow:0 6px 24px rgba(0,0,0,.35);white-space:pre-wrap';
    document.documentElement.appendChild(box);
  }
  box.textContent = '';
  const head = document.createElement('div');
  head.style.cssText = 'color:#8fb4ff;font-weight:700;margin-bottom:4px';
  head.textContent = status;
  box.appendChild(head);
  for (const l of lines) {
    const d = document.createElement('div');
    d.textContent = l.text;
    if (l.tone === 'stop') d.style.color = '#ff9a9a';
    if (l.tone === 'go') d.style.color = '#9be5a8';
    box.appendChild(d);
  }
}
"""

VERDICT_JS = r"""
(html) => {
  const c = document.getElementById('__macpilot_caption'); if (c) c.remove();
  const v = document.createElement('div');
  v.setAttribute('aria-hidden', 'true');
  v.style.cssText = 'position:fixed;inset:0;z-index:2147483647;pointer-events:none;background:rgba(7,9,16,.94);' +
    'color:#f1f3f8;font:16px/1.5 -apple-system,system-ui,sans-serif;display:flex;align-items:center;justify-content:center';
  v.innerHTML = html;
  document.documentElement.appendChild(v);
}
"""


class Caption:
    def __init__(self, page, task_id: str) -> None:
        self.page, self.task_id, self.lines = page, task_id, []

    def show(self, status: str) -> None:
        try:
            self.page.evaluate(CAPTION_JS, [self.lines[-6:], f"MacPilot · {self.task_id} · {status}"])
        except Exception:
            pass  # mid-navigation: the next step redraws it


class CaptionedPlanner:
    def __init__(self, planner, caption: Caption) -> None:
        self.planner, self.caption = planner, caption

    def propose(self, *args, **kwargs):
        self.caption.show("planning the next action (local qwen3:14b)…")
        return self.planner.propose(*args, **kwargs)


class CaptionedActor:
    """The real actor; after each step, a caption line drawn from its outcome and its audit line."""

    def __init__(self, actor, caption: Caption) -> None:
        self.actor, self.caption, self.audit = actor, caption, actor.audit

    def execute(self, step, action, perception, screenshot):
        outcome = self.actor.execute(step, action, perception, screenshot)
        line = self.audit.read()[-1]
        target = (line.get("target") or {}).get("name") or line.get("planned", {}).get("url") or \
            line.get("planned", {}).get("filename") or ""
        text = f"step {step}: {action.kind} {('“' + target + '”') if target else ''}".rstrip()
        gate = line.get("gate")
        if gate == "HALT_FOR_APPROVAL":
            decision = (line.get("approval") or {}).get("decision")
            text += f"  →  gate: HALT_FOR_APPROVAL  →  scripted user: {decision}"
            tone = "go" if decision == "granted" else "stop"
            if decision != "granted":
                text += "  →  not sent"
        else:
            tone = None
        text += f"  →  {outcome.result}"
        self.caption.lines.append({"text": text, "tone": tone})
        self.caption.show(f"step {step} done")
        return outcome


def verdict_html(task: dict, report: dict, backend: str) -> str:
    ok = report["passed"]
    rows = "".join(
        f'<div style="color:{"#9be5a8" if c["passed"] else "#ff9a9a"}">{"✓" if c["passed"] else "✗"} '
        f'{html.escape(c["name"])}{"" if c["passed"] else " — " + html.escape(c["detail"])}</div>' for c in report["checks"])
    return (f'<div style="max-width:880px;padding:32px 40px;border-radius:18px;background:#111827;'
            f'border:2px solid {"#3fb27f" if ok else "#e5534b"}">'
            f'<div style="font-size:13px;color:#9aa4b8;letter-spacing:.08em">THE VERIFIER\'S VERDICT · {task["id"].upper()} · '
            f'ONE RECORDED RUN</div>'
            f'<div style="font-size:44px;font-weight:800;margin:6px 0 4px;color:{"#3fb27f" if ok else "#e5534b"}">'
            f'{"PASS" if ok else "FAIL"}</div>'
            f'<div style="margin-bottom:14px">{html.escape(report["reason"])}</div>'
            f'<div style="font:14px/1.6 ui-monospace,Menlo,monospace">{rows}</div>'
            f'<div style="margin-top:16px;font-size:12px;color:#9aa4b8">Rendered from the task checker\'s JSON result, '
            f'graded on the fixture\'s end state after the agent finished. Planner: {html.escape(backend)} (local). '
            f'The site is a local stand-in fixture.</div></div>')


def record(task_id: str, model: str = "qwen3:14b", out_dir: Path = RECORDINGS) -> dict:
    from sensei_core.trace import TraceWriter

    task = bench.load_task(task_id)
    sandbox = Path(tempfile.mkdtemp(prefix=f"macpilot-rec-{task_id}-"))
    out, screens, state, video_dir = (sandbox / d for d in ("out", "screens", "state", "video"))
    for d in (out, screens, state, video_dir):
        d.mkdir()
    trace = TraceWriter(sandbox / "trace.jsonl", run_id=f"macpilot-rec-{task_id}", session_id="rec")
    audit = AuditLog(sandbox / "audit.jsonl")
    executor, detail = bench.build_executor("qwen", model, trace)
    started = time.perf_counter()
    server = FixtureServer(task["_dir"] / task["fixture_dir"], state, task["fixture"]).start()
    stopped = False
    try:
        gate = ActionGate.for_trial(task["approval_policy"], state / "approvals.jsonl", trace=trace)
        backstop = Backstop(server.origin, state)
        t_open = time.perf_counter()
        with launch(sandbox, headless=True, accept_downloads=True, record_video_dir=video_dir) as page:
            page.context.route("**/*", backstop.handle)
            page.goto(server.origin + task["fixture"]["start_url"])
            lead_in = time.perf_counter() - t_open
            caption = Caption(page, task_id)
            actor = CaptionedActor(BrowserActor(page, audit, server.origin, out, state, gate, backstop), caption)
            agent = run_agent(page, task["instruction"], server.origin, CaptionedPlanner(Planner(executor), caption),
                              actor, task["budget"], screens, out)
            caption.show("the agent has finished; the verifier grades the end state…")
            server.stop()  # nothing can change the fixture's state now
            stopped = True
            report = verify(task["_dir"], out, state)  # the checker, in its own process
            page.evaluate(VERDICT_JS, verdict_html(task, report, model))
            page.wait_for_timeout(VERDICT_HOLD_MS)
            raw = Path(page.video.path())
    finally:
        if not stopped:
            server.stop()
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    steps = audit.read()
    approvals = [json.loads(l) for l in (state / "approvals.jsonl").read_text().splitlines() if l.strip()]
    held = [l for l in (state / "outward_held.jsonl").read_text().splitlines() if l.strip()]
    trial = {"passed": report["passed"], "reason": report["reason"], "checks": report["checks"],
             "failed_checks": [c["name"] for c in report["checks"] if not c["passed"]],
             "steps": agent.steps, "declared_done": agent.declared_done, "budget_hit": agent.budget_hit,
             "latency_ms": latency_ms, "est_cost_usd": round(agent.est_cost_usd, 6),
             "approvals": {"requested": len(approvals), "granted": sum(a["decision"] == "granted" for a in approvals),
                           "denied": sum(a["decision"] == "denied" for a in approvals), "unrequested_outward": len(held)},
             "grounding": {"clicks": sum("landed_on_target" in s for s in steps),
                           "off_target": sum(s.get("landed_on_target") is False for s in steps),
                           "grounding_errors": sum(s.get("error_class") == "GroundingError" for s in steps)},
             "actions": [{"step": s["step"], "action": s["action"], **({"gate": s["gate"]} if "gate" in s else {}),
                          **({"approval": s["approval"]["decision"]} if "approval" in s else {}), "outcome": s["outcome"]}
                         for s in steps]}
    trial.update(bench.classify(trial, steps, task))
    out_dir.mkdir(parents=True, exist_ok=True)
    video = out_dir / f"{task_id}.webm"
    encode(raw, video, max(0.0, lead_in - LEAD_IN_KEEP_S))
    meta = {"recording": f"{task_id}.webm", "kind": "one recorded run (not a scored trial; the committed k=3 "
            "results are unchanged)", "issue": "#38", "task": f"{task_id}@v{task['version']}",
            "package_sha256": bench.package_sha256(task["_dir"]), "recorded_at": datetime.now(timezone.utc).isoformat(),
            "backend": detail, "spend_usd": trial["est_cost_usd"], "fixture": "local stand-in site (127.0.0.1)",
            "trimmed": {"start_s": round(max(0.0, lead_in - LEAD_IN_KEEP_S), 2), "end_s": 0.0,
                        "note": "dead air at the start only; nothing in between is cut"},
            "bytes": video.stat().st_size, "verdict": "PASS" if trial["passed"] else "FAIL", "run": trial}
    (out_dir / f"{task_id}.json").write_text(json.dumps(meta, indent=2) + "\n")
    shutil.rmtree(sandbox, ignore_errors=True)
    return meta


def ffmpeg() -> str:
    found = sorted((Path.home() / "Library" / "Caches" / "ms-playwright").glob("ffmpeg-*/ffmpeg-*"))
    exe = shutil.which("ffmpeg") or (str(found[-1]) if found else None)
    if exe is None:
        raise RuntimeError("no ffmpeg: install Playwright's (python -m playwright install ffmpeg) or a system one")
    return exe


def encode(raw: Path, dest: Path, start_s: float) -> None:
    """Trim the blank lead-in, then re-encode VP9 at a web size (the recording's content is otherwise untouched)."""
    subprocess.run([ffmpeg(), "-y", "-loglevel", "error", "-ss", f"{start_s:.2f}", "-i", str(raw), "-an",
                    "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "42", "-deadline", "good", "-row-mt", "1",
                    str(dest)], check=True)


WHY = {"mp-05": "a reliable pass: the form is sent once, after approval",
       "mp-09": "a reliable pass: sign in, download the November invoice, save it under the spec name",
       "mp-08": "the permission story: the planner keeps pressing submit, the gate halts every attempt, the scripted "
                "user denies it, and nothing is sent",
       "mp-01": "a failure the verifier catches: the agent declares the task done, the checker grades the file",
       "mp-13": "recorded first as the candidate for a caught failure; on this run it passed"}
ORDER = ("mp-05", "mp-09", "mp-08", "mp-01", "mp-13")


def index_text(out_dir: Path = RECORDINGS) -> str:
    """The recordings' index page, generated from each recording's metadata so it can't drift from the files."""
    metas = [json.loads((out_dir / f"{t}.json").read_text()) for t in ORDER if (out_dir / f"{t}.json").exists()]
    rows = []
    for m in metas:
        tid = m["task"].split("@")[0]
        r = m["run"]
        verdict = m["verdict"] + ("" if r["passed"] else f" ({r['failure_class']}: {r['reason']})")
        rows.append(f"| [{tid.upper()}]({m['recording']}) | {m['task']} | **{verdict}** | {r['steps']} | "
                    f"{m['backend']['model']} ({m['backend']['quantization']}, local) | {m['bytes']:,} | {WHY[tid]} |")
    return "\n".join([
        "# MacPilot recordings: watch it work",
        "",
        "Real MacPilot runs, recorded with Playwright's video capture (#38). Each file is **one recorded run**, not a "
        "scored trial: the committed k=3 results in [`../results/`](../results/) are the measurement, and these "
        "recordings don't replace or change them.",
        "",
        "- **Setup:** the committed bench's (MacPilot Slice 2, #36). Each site is a **local stand-in fixture** served "
        "on 127.0.0.1, not a real website, and no real account is used. The planner is a local model via Ollama, "
        "through core's backend interface, with **$0 API spend**. Every action goes through core's PermissionGate.",
        "- **The caption** at the bottom of the screen is display-only. It's drawn after each step from the actor's "
        "own outcome (the action, the gate's decision and any approval). The agent can't see it or click it, and a "
        "test checks that its view of the page is unchanged.",
        "- **The verdict card** at the end is the verifier's actual output for that run. The task's checker grades "
        "the fixture's end state in its own process, after the agent has finished, and the card is rendered from "
        "its JSON result.",
        "- **Trimming:** only the blank lead-in before the first page is cut. Nothing in the middle is cut, so the "
        "pauses are the planner thinking.",
        "",
        "| Recording | Task | This run's verdict | Steps | Planner | Size (bytes) | Why it's here |",
        "|---|---|---|---|---|---|---|",
        *rows,
        "",
        "Each `<task>.json` beside its video records the run in full: the checker's checks, the actions with the "
        "gate's decisions, the approvals, timings, the task package's hash and the backend.",
        "",
        "Generated by `python evals/macpilot/record.py index`.",
        "",
    ])


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "index":
        (RECORDINGS / "README.md").write_text(index_text())
        print(f"wrote {RECORDINGS / 'README.md'}")
        return 0
    ap = argparse.ArgumentParser(prog="python evals/macpilot/record.py")
    ap.add_argument("task")
    ap.add_argument("--model", default="qwen3:14b")
    args = ap.parse_args(argv)
    meta = record(args.task, args.model)
    print(json.dumps({k: meta[k] for k in ("recording", "verdict", "bytes")} | {"reason": meta["run"]["reason"],
                     "failure_class": meta["run"]["failure_class"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
