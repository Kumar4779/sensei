"""Audit Trail bench v1's crashed run (specs/audit-trail.md §4.1's positive control): a real process that dies mid-run.

    python crash_run.py --home HOME --trace TRACE --prompt TEXT

It opens the bench's store with the bench key (SENSEI_KEY_SOURCE=env, SENSEI_AUDIT_SIGNING_KEY, set by bench.py),
starts an Executor run on an API route, and its model client ends the process (os._exit) inside the call: after
the writer has made the write-ahead `model.call` durable, before any result. Nothing is closed or flushed by
Python on the way out. What's left on disk is exactly what a crash leaves.
"""

from __future__ import annotations

import argparse
import os

from sensei_core.audit import AuditStore, load_signer
from sensei_core.config import load_models
from sensei_core.executor import Executor
from sensei_core.router import Router
from sensei_core.runs import RunStore
from sensei_core.trace import TraceWriter

ap = argparse.ArgumentParser()
ap.add_argument("--home", required=True)
ap.add_argument("--trace", required=True)
ap.add_argument("--prompt", required=True)
args = ap.parse_args()


class Dies:
    prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        os._exit(70)


trace = TraceWriter(args.trace, run_id="crash", session_id="audit-trail-bench")
client = Dies()
ex = Executor(Router(load_models(), trace=trace), {r: client for r in ("local_private", "cheap_api", "frontier_api")},
              trace=trace, audit=AuditStore(args.home, load_signer()), runs=RunStore(os.path.join(args.home, "runs")))
ex.run_once(args.prompt, "API_OK", "simple")
raise SystemExit("the crash didn't happen")
