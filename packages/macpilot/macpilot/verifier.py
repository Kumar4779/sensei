"""The verifier (MacPilot Slice 2, #36): independent of the actor, deterministic, end state only.

It runs the task's checker.py in a separate process after the agent and the browser have exited:

    python checker.py <out_dir> --state <state_dir> --json     exit 0 pass, 1 fail

The checker reads the trial's out/ directory, the fixture state (written by the fixture server and the harness)
and its own task package. It never reads the actor's audit log, the planner's replies or its "done": a confident
claim of success counts for nothing. A checker that crashes, or whose exit code disagrees with its verdict, is a
bench error, never a pass or a fail.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


class BenchError(RuntimeError):
    """The harness or a checker broke: the trial is reported, never scored."""


def verify(task_dir: str | Path, out_dir: str | Path, state_dir: str | Path, *, timeout: float = 60) -> dict:
    task = Path(task_dir)
    proc = subprocess.run([sys.executable, str(task / "checker.py"), str(out_dir), "--state", str(state_dir), "--json"],
                          cwd=task, capture_output=True, text=True, timeout=timeout)
    if proc.returncode not in (0, 1):
        raise BenchError(f"checker exited {proc.returncode}: {proc.stderr.strip()[-300:]}")
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise BenchError(f"checker printed invalid JSON: {e}") from e
    if bool(report.get("passed")) != (proc.returncode == 0):
        raise BenchError("checker exit code disagrees with its JSON verdict")
    return report
