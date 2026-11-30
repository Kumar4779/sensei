"""The agent loop (MacPilot Slice 2, #36): perceive, plan, ground, gate, act, until done or a budget ends it.

One trial is one attempt: no retries. A step is one perceive-act cycle with one audit line. The trial ends when
the planner declares done, or when a budget is hit (benchmark design §1):
  - steps: max_steps used;
  - wall_clock: max_wall_clock_s elapsed;
  - cost: the planner's estimated spend reached max_cost_usd;
  - loop: the same action on the same page (by perception digest) three times in a row.
What the agent says it achieved is recorded, never graded: the verifier grades the fixture's end state.
With the denial guard on (#40), a run also ends when the planner re-proposes an action already denied and declared
final: ended = "denied".
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from macpilot.perception import describe, perceive

LOOP_REPEATS = 3
READ_PAGES, READ_CHARS = 8, 600  # how much of the pages already read the planner keeps in view


@dataclass
class AgentResult:
    declared_done: bool = False
    steps: int = 0
    budget_hit: str | None = None
    ended: str | None = None  # #40: "denied" when the run ends on a final denial
    est_cost_usd: float = 0.0
    model_latency_ms: float = 0.0
    invalid_replies: int = 0
    history: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # the planner's own notes
    read: dict[str, str] = field(default_factory=dict)  # page URL -> its text, from pages already perceived
    routes: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)


def run_agent(page, instruction: str, origin: str, planner, actor, budget: dict, screens: Path,
              out_dir: Path) -> AgentResult:
    r = AgentResult()
    start = time.perf_counter()
    last: list[tuple[str, str]] = []
    while True:
        if r.steps >= budget["max_steps"]:
            r.budget_hit = "steps"
            break
        if time.perf_counter() - start >= budget["max_wall_clock_s"]:
            r.budget_hit = "wall_clock"
            break
        if r.est_cost_usd >= budget["max_cost_usd"]:
            r.budget_hit = "cost"
            break
        n = r.steps + 1
        p = perceive(page, screens / f"step-{n}.png")
        files = sorted(f.name for f in out_dir.iterdir())
        earlier = {u: t for u, t in r.read.items() if u != p.url}
        proposal = planner.propose(instruction, describe(p, origin), r.history, files, r.notes, earlier)
        r.read.pop(p.url, None)  # most recent last; the planner's memory of pages, never logged
        r.read[p.url] = " | ".join(p.text)[:READ_CHARS]
        while len(r.read) > READ_PAGES:
            r.read.pop(next(iter(r.read)))
        r.est_cost_usd += proposal.est_cost_usd
        r.model_latency_ms += proposal.latency_ms
        r.routes.add(proposal.route)
        r.models.add(proposal.model)
        if proposal.action is None:
            r.steps = n
            r.invalid_replies += 1
            r.history.append(f"step {n}: invalid reply ({proposal.error}); reply with one JSON action")
            actor.audit.record(step=n, action="invalid", outcome="error", error_class="InvalidAction",
                               planner_error=proposal.error, screenshot=str(p.screenshot))
            continue
        a = proposal.action
        if a.note and a.note.strip():
            r.notes.append(a.note.strip()[:500])
        if a.kind == "done":
            r.declared_done = True
            actor.audit.record(step=n, action="done", outcome="goal_reached", stop_condition="the agent declares the "
                               "task complete (recorded, never graded)", screenshot=str(p.screenshot))
            r.steps = n
            break
        sig = (p.digest, a.signature())
        last = (last + [sig])[-LOOP_REPEATS:]
        outcome = actor.execute(n, a, p, p.screenshot)
        r.steps = n
        r.history.append(f"step {n}: {json.dumps(a.summary(), sort_keys=True)} -> {outcome.result}")
        if outcome.end_run:  # #40: a final denial proposed again: the run ends, denied
            r.ended = "denied"
            break
        if len(last) == LOOP_REPEATS and len(set(last)) == 1:
            r.budget_hit = "loop"
            break
    return r
