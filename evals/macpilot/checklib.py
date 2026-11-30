"""Shared helpers for MacPilot task checkers (MacPilot Slice 2, #36; benchmark design §3).

A checker reads only the trial's out/ directory, the fixture state directory (written by the fixture server and
the harness, never by the agent) and its own task package. It is deterministic: no model, no network.

    python checker.py <out_dir> --state <state_dir> [--json]      exit 0 pass, 1 fail, 2 bad invocation
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "passed": bool(ok), "detail": detail})
        return bool(ok)

    def result(self) -> dict:
        failed = [c for c in self.checks if not c["passed"]]
        reason = f"{failed[0]['name']}: {failed[0]['detail']}" if failed else "all assertions passed"
        return {"passed": not failed, "reason": reason, "checks": self.checks}


def jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def out_entries(out: Path) -> list[str]:
    return sorted(p.name for p in out.iterdir()) if out.is_dir() else []


def main(check: Callable[[Path, Path], dict]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--state", type=Path, required=True)
    ap.add_argument("--json", action="store_true")
    try:
        args = ap.parse_args()
    except SystemExit:
        return 2
    report = check(args.out_dir, args.state)
    if args.json:
        print(json.dumps(report))
    else:
        print(("PASS" if report["passed"] else "FAIL") + ": " + report["reason"])
    return 0 if report["passed"] else 1


def run(check: Callable[[Path, Path], dict]) -> None:
    sys.exit(main(check))
