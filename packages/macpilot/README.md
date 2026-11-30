# MacPilot

Sensei's hands: verified computer use on the Mac, starting with the browser.

**Status: Slice 2 (#36).** MacPilot runs a full browser agent loop against local fixture sites:
- **Perceive:** a screenshot, plus the page's DOM/accessibility structure.
- **Plan:** a model, through core's backend interface, proposes one action.
- **Ground:** the action's target is resolved to one element.
- **Gate:** core's PermissionGate decides the action; a submit halts for approval.
- **Act:** Playwright executes the action, and the step is audited.

An independent verifier, each task's `checker.py`, grades the fixture's end state after the agent exits. Five of the
20 benchmark tasks are scorable: MP-01, MP-05, MP-08, MP-09 and MP-13. They're in
[`evals/macpilot/`](../../evals/macpilot/README.md), with their results.

**Watch it work:** [recorded runs](../../evals/macpilot/recordings/README.md) of MP-05, MP-09, MP-08, MP-01 and
MP-13 (#38), each with the verifier's verdict on screen at the end. Each is one real run, labelled with its actual
verdict; the committed k=3 results are the measurement.

## Place in the architecture

MacPilot is a tool in the [DESIGN.md](../../DESIGN.md) §2 Tools layer
(browser and desktop), reached by the Agent Runtime through the same
permission tiers as every other tool (from a later slice).

- **A dedicated browser profile, never the user's real one** (see below).
- **Perception is the screenshot plus the DOM/accessibility structure** (Slice 2): every visible interactive
  element has a ref, a role, an accessible name, its value and a box in 0–1000 units.
  - The grounder resolves targets from this structure.
  - Slice 1 made screenshot-only the baseline. The Slice 2 brief put structure first, so screenshot-only grounding
    is now the future arm of the DESIGN.md §4 perception ablation, not built yet.
- **Normalized coordinates.** The tool interface uses points with x and y in
  0–1000 across the viewport. They are grounded to viewport pixels at
  click time, so they don't depend on the screenshot's resolution: a
  downscaled or 2x screenshot does not change what (500, 500) means.
- **Every action carries a stop condition phrased as the goal state** (for
  example "the page shows 'Clicked'"), not as a step count. A deterministic
  end-state check decides whether it was reached; this is the seed of the
  verifier.
- **Every step is audited,** one JSONL line each (see below).

## The browser profile

MacPilot drives Playwright's own Chromium with a persistent profile used for
nothing else:

```
$MACPILOT_DATA_DIR/chromium-profile        (default: ~/.sensei/macpilot/chromium-profile)
```

It is disposable. To reset it, delete the directory, or from Python:

```
from macpilot.browser import reset_profile; reset_profile()
```

A profile path inside a real browser's data directory (Chrome, Chromium,
Brave or Edge) is refused.

## Slice 2: the agent

| Module | Role |
|---|---|
| `perception.py` | The screenshot plus the DOM/AX snapshot. Refs are stamped on the page as `data-macpilot-ref`. |
| `planner.py` | One JSON action per step, through core's `Executor` and `ModelClient` (a scripted fake in tests). It sees the instruction, the page, the pages it has already read, its notes and its steps so far. |
| `grounder.py` | Resolves a ref, or a unique accessible name, to one element, with its centre in 0–1000. An ambiguous or missing target is an error, never a guess. |
| `actor.py` (`BrowserActor`) | Does the gate first, then the action: clicks at the grounded point, types into the element, selects, navigates on the fixture origin, saves a download or writes a file under `out/`. Each step has its own stop condition and is checked deterministically. |
| `gate.py` | Applies core's `PermissionGate` to MacPilot's `tools.toml`. `browser_submit` is irreversible, so it halts for approval. The approver follows the task's policy and writes the ledger. The backstop lets one POST through per granted approval, and holds every other POST and off-origin request. |
| `agent.py` | The loop, with the step, wall-clock and cost budgets and the loop detector. |
| `guard.py` (#40) | The denial guard. Once the gate denies an action, a repeat is rejected in the loop without reaching the gate or the user, and the planner is told the denial is final. Proposing it once more ends the run as denied. Identity is tool + target + effect, so a different target or effect still goes to the gate. |
| `verifier.py` | Runs the task's `checker.py` in a separate process, on the end state only. |
| `fixture_server.py` | A per-trial local site on 127.0.0.1 that serves `site/` only, and logs requests and submissions. |

## The denial guard (#40)

**The problem it fixes:** in Slice 2, the planner retried MP-08's denied submit, and every retry asked the user
again. That's three approval prompts in every trial; DESIGN.md's Threat 8 calls it approval fatigue.

**How it works:** the guard lives in MacPilot's own loop.
- **A denial is remembered.** When the gate denies an action, its identity is recorded for the run, in the loop
  state and in the audit log (`denial_recorded`). The identity is:
  - the tool;
  - the target's role and accessible name;
  - the effect: a submit's method and form action, a link's href, a file's name.
- **A repeat isn't asked about.** The next time that action is proposed, the actor rejects it before the gate
  (`gate: NOT_ASKED`), so the user isn't asked again, and tells the planner the denial is final.
- **Asking again ends the run.** One more proposal of the same action ends the run, `ended: "denied"`.
- **What doesn't count as a new action:** refs, the page URL and typed text. Leaving the page and coming back
  doesn't make a denied submit new.
- **What does:** a different target or a different effect goes to the gate as usual.

The guard is on by default. `bench.py run --no-denial-guard` reproduces Slice 2's guard-off arm for the ablation.

## The audit log

`audit.jsonl` gets one line per step with these fields:
- `timestamp`, `step` and `action`.
- The normalized `coords`, the `pixels` they grounded to, and the `viewport`.
- The `stop_condition`, and the paths of the `screenshot` taken before the step
  and the `screenshot_after`.
- The `outcome`: `goal_reached`, `goal_not_reached` or `error`, with the
  `error_class` on errors.

Slice 2 steps (`AuditLog.record`) add the tool, the gate's decision, any approval, the grounded target with its box
and whether the click landed on it, the URL before and after, and the step's stop condition. Typed text and file
contents are recorded as sizes only.

The log never records page text, typed input or cookies. Screenshots are
referenced by path, and they stay on the machine.

## Setup, tests and demo

```
cd packages/macpilot
python -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m playwright install chromium     # Playwright's own Chromium (~100 MB)
.venv/bin/python -m pytest -q
.venv/bin/python -m macpilot.demo [--headed]          # the demo task
```

The end-to-end tests skip cleanly when Playwright or its Chromium is not
installed. The unit tests (coordinates, audit log, step budget, profile guard)
run either way.

**The demo task:** open the local fixture page (`macpilot/fixtures/button.html`)
and click the normalized point (500, 500), which lands on the button. Then
check the goal state, "the page shows 'Clicked'": the status text must change
from "Not clicked" to "Clicked". The demo prints the result and the paths of
the audit log and screenshots. Its step budget is 1.
