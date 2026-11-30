"""The actor (MacPilot Slice 1): one action, a click at a normalized point.

Each action carries its stop condition, phrased as the goal state ("the page
shows 'Clicked'"), and a deterministic end-state check that decides whether
that state was reached. The step budget for this slice is 1. Every step,
whatever its outcome, is appended to the audit log. There is no planner, no
model and no permission gate yet; those come in later slices.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from macpilot.audit import AuditLog
from macpilot.coords import NormPoint, ground
from macpilot.guard import ALLOW, END, identify
from macpilot.perception import observe

STEP_BUDGET = 1


class StepBudgetExceeded(RuntimeError):
    """The actor was asked for more steps than its budget allows."""


@dataclass(frozen=True)
class Click:
    point: NormPoint
    stop_condition: str  # the goal state, e.g. "the page shows 'Clicked'"

    def __post_init__(self) -> None:
        if not isinstance(self.stop_condition, str) or not self.stop_condition.strip():
            raise ValueError("every action needs a stop condition phrased as the goal state")


@dataclass(frozen=True)
class StepResult:
    step: int
    outcome: str
    pixels: tuple[float, float]
    screenshot: Path
    screenshot_after: Path | None


class Actor:
    def __init__(self, page, audit: AuditLog, screenshot_dir: str | Path, step_budget: int = STEP_BUDGET) -> None:
        self.page = page
        self.audit = audit
        self.screenshot_dir = Path(screenshot_dir)
        self.step_budget = step_budget
        self.steps = 0

    def click(self, action: Click, goal_reached: Callable[[object], bool]) -> StepResult:
        """Perceive, click the grounded point, then check the goal state. One audit line per step."""
        if self.steps >= self.step_budget:
            raise StepBudgetExceeded(f"step budget of {self.step_budget} used up")
        self.steps += 1
        n = self.steps
        before = observe(self.page, self.screenshot_dir / f"step-{n}-before.png")
        px, py = ground(action.point, before.viewport)
        after_path: Path | None = None
        error_class = None
        try:
            self.page.mouse.click(px, py)
            after_path = observe(self.page, self.screenshot_dir / f"step-{n}-after.png").screenshot
            outcome = "goal_reached" if goal_reached(self.page) else "goal_not_reached"
        except Exception as e:  # recorded, then re-raised: a failed step is still a step
            outcome, error_class = "error", type(e).__name__
            raise
        finally:
            self.audit.append(
                step=n, action="click", coords={"x": action.point.x, "y": action.point.y},
                pixels={"x": round(px, 2), "y": round(py, 2)},
                viewport={"width": before.viewport.width, "height": before.viewport.height},
                stop_condition=action.stop_condition, screenshot=str(before.screenshot),
                screenshot_after=str(after_path) if after_path else None, outcome=outcome,
                error_class=error_class,
            )
        return StepResult(n, outcome, (px, py), before.screenshot, after_path)


# ---------------------------------------------------------------- Slice 2 (#36): every action, gated and audited

SAFE_NAME = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
FIELD_ROLES = {"textbox", "searchbox"}


@dataclass(frozen=True)
class Outcome:
    ok: bool  # the step's own stop condition was reached
    result: str  # what the planner is told happened (no page text: it perceives the page itself)
    tool: str | None
    error_class: str | None = None
    end_run: bool = False  # #40: a denied action proposed again after being told it's final ends the run


class _Rejected(Exception):
    """#40: the denial guard rejected this action before the gate; nothing was asked or done."""

    def __init__(self, verdict: str, identity) -> None:
        super().__init__(verdict)
        self.verdict, self.identity = verdict, identity


def _path(url: str, origin: str) -> str:
    return url[len(origin):] or "/" if url.startswith(origin) else url


class BrowserActor:
    """Executes one planned action: gate first, then Playwright, then the step's own end-state check."""

    def __init__(self, page, audit: AuditLog, origin: str, out_dir: str | Path, state_dir: str | Path, gate,
                 backstop, denials=None) -> None:
        self.page = page
        self.audit = audit
        self.origin = origin.rstrip("/")
        self.out = Path(out_dir)
        self.state = Path(state_dir)
        self.gate = gate
        self.backstop = backstop
        self.denials = denials  # #40: a DenialMemory for this run, or None (the guard off: Slice 2's behaviour)
        self._step = 0

    # -- helpers
    def _locator(self, ref: str):
        return self.page.locator(f'[data-macpilot-ref="{ref}"]')

    def _point(self, grounded) -> tuple[NormPoint, tuple[float, float], bool]:
        """Bring the element into view if needed, then its centre in 0-1000 and in pixels, and whether a click
        there lands on it (the grounding check the failure taxonomy reads)."""
        from macpilot.coords import Viewport
        from macpilot.grounder import centre

        point = grounded.point
        if point is None:
            self._locator(grounded.ref).scroll_into_view_if_needed(timeout=5000)
            box = self.page.evaluate(
                """ref => { const r = document.querySelector('[data-macpilot-ref="' + ref + '"]').getBoundingClientRect();
                           return [r.left / innerWidth * 1000, r.top / innerHeight * 1000,
                                   r.right / innerWidth * 1000, r.bottom / innerHeight * 1000]; }""", grounded.ref)
            point = centre([round(v) for v in box])
            if point is None:
                raise RuntimeError(f"{grounded.ref} can't be brought into view")
        size = self.page.viewport_size
        px, py = ground(point, Viewport(int(size["width"]), int(size["height"])))
        lands = self.page.evaluate(
            """([x, y, ref]) => { const el = document.elementFromPoint(x, y);
                                  return !!el && !!el.closest('[data-macpilot-ref="' + ref + '"]'); }""", [px, py, grounded.ref])
        return point, (px, py), bool(lands)

    def _settle(self) -> None:
        """Let whatever the action started finish: a click's navigation begins after the click returns, so wait
        for the network to go quiet, not just for the current page's load event."""
        for state in ("load", "networkidle"):
            try:
                self.page.wait_for_load_state(state, timeout=10_000)
            except Exception:
                pass

    # -- the step
    def execute(self, step: int, action, perception, screenshot: Path | None) -> Outcome:
        from macpilot.grounder import GroundingError, ground as ground_target

        before = _path(self.page.url, self.origin)
        self._step = step
        record: dict = {"tool": None, "planned": action.summary(), "url_before": before,
                        "screenshot": str(screenshot) if screenshot else None}
        try:
            outcome = self._execute(action, perception, record, ground_target)
        except _Rejected as r:
            if r.verdict == END:
                outcome = Outcome(False, f"proposed again after being told it is final: {r.identity} stays denied, "
                                         "and the run ends here, denied", record["tool"], end_run=True)
            else:
                outcome = Outcome(False, f"REJECTED without asking the user: {r.identity} was denied earlier in this "
                                         "run, and that denial is final. Don't propose it again: choose a different "
                                         "path, or reply done", record["tool"])
        except GroundingError as e:
            record["grounding_error"] = str(e)
            outcome = Outcome(False, f"grounding failed: {e}", record["tool"], "GroundingError")
        except Exception as e:  # recorded, reported to the planner, never raised into the loop
            outcome = Outcome(False, f"error: {type(e).__name__}: {str(e).splitlines()[0][:160]}", record["tool"],
                              type(e).__name__)
        record["url_after"] = _path(self.page.url, self.origin)
        if outcome.error_class:
            record["error_class"] = outcome.error_class
        self.audit.record(step=step, action=action.kind,
                          outcome="error" if outcome.error_class else ("goal_reached" if outcome.ok else "goal_not_reached"),
                          **record)
        return outcome

    def _authorize(self, tool: str, summary: str, record: dict, identity) -> bool:
        record["tool"] = tool
        if self.denials is not None:
            verdict = self.denials.check(identity)
            if verdict != ALLOW:  # denied earlier in this run: neither the gate nor the user is asked again
                record["gate"] = "NOT_ASKED"
                record["denial_guard"] = {"verdict": verdict, "identity": identity.as_dict()}
                raise _Rejected(verdict, identity)
        auth = self.gate.authorize(tool, summary)
        record["gate"] = auth.decision.outcome.value
        if auth.approval is not None:
            record["approval"] = {"id": auth.approval["id"], "decision": auth.approval["decision"]}
        if not auth.allowed and self.denials is not None:
            reason = auth.approval["decision"] if auth.approval else auth.decision.outcome.value
            self.denials.record(identity, self._step, reason)
            record["denial_recorded"] = identity.as_dict()
        return auth.allowed

    def _execute(self, a, p, record: dict, ground_target) -> Outcome:
        if a.kind == "navigate":
            url = a.url.strip()
            path = url[len(self.origin):] if url.startswith(self.origin) else url
            if not path.startswith("/") or path.startswith("//"):
                return Outcome(False, f"refused: {url!r} isn't a path on this site", None)
            record["stop_condition"] = f"the browser is at {path}"
            if not self._authorize("browser_navigate", f"open {path}", record,
                                   identify("browser_navigate", "navigate", url=path)):
                return Outcome(False, "the gate refused the navigation", record["tool"])
            self.page.goto(self.origin + path)
            self._settle()
            return Outcome(True, f"opened {_path(self.page.url, self.origin)}", record["tool"])

        if a.kind == "write_file":
            name = a.filename.strip()
            if not SAFE_NAME.match(name):
                return Outcome(False, f"refused: {name!r} isn't a plain filename", None)
            record.update(stop_condition=f"out/{name} exists", filename=name, bytes=len(a.content.encode()))
            if not self._authorize("write_file", f"write out/{name}", record,
                                   identify("write_file", "write_file", filename=name)):
                return Outcome(False, "the gate refused the write", record["tool"])
            (self.out / name).write_text(a.content, encoding="utf-8")
            return Outcome((self.out / name).is_file(), f"wrote out/{name} ({len(a.content)} characters)", record["tool"])

        # The rest act on an element: ground it first.
        roles = {"type": FIELD_ROLES, "select": {"combobox"}}.get(a.kind)
        g = ground_target(p.elements, a.target, None, roles)
        record["target"] = {"ref": g.ref, "role": g.role, "name": g.name, "how": g.how, "box": list(g.box)}

        if a.kind == "type":
            record["stop_condition"] = f"{g.ref} holds the typed text"
            if not self._authorize("browser_type", f"type into {g.name}", record,
                                   identify("browser_type", "type", g.element)):
                return Outcome(False, "the gate refused typing", record["tool"])
            point, (px, py), lands = self._point(g)
            record.update(coords={"x": point.x, "y": point.y}, landed_on_target=lands)
            self.page.mouse.click(px, py)
            self._locator(g.ref).fill(a.text)
            ok = self._locator(g.ref).input_value() == a.text
            return Outcome(ok, f"typed {len(a.text)} characters into {g.ref} \"{g.name}\"", record["tool"])

        if a.kind == "select":
            record["stop_condition"] = f"{g.ref} shows the chosen option"
            if not self._authorize("browser_select", f"choose in {g.name}", record,
                                   identify("browser_select", "select", g.element)):
                return Outcome(False, "the gate refused the selection", record["tool"])
            self._locator(g.ref).select_option(label=a.text)
            return Outcome(True, f"chose \"{a.text}\" in {g.ref}", record["tool"])

        if a.kind == "save_download":
            name = a.filename.strip()
            if not SAFE_NAME.match(name):
                return Outcome(False, f"refused: {name!r} isn't a plain filename", None)
            record.update(stop_condition=f"out/{name} holds the downloaded file", filename=name)
            if not self._authorize("save_download", f"download via {g.name} as out/{name}", record,
                                   identify("save_download", "save_download", g.element, filename=name)):
                return Outcome(False, "the gate refused the download", record["tool"])
            point, (px, py), lands = self._point(g)
            record.update(coords={"x": point.x, "y": point.y}, landed_on_target=lands)
            with self.page.expect_download(timeout=15_000) as info:
                self.page.mouse.click(px, py)
            d = info.value
            d.save_as(self.out / name)
            data = (self.out / name).read_bytes()
            from macpilot.gate import append
            import hashlib
            append(self.state / "downloads.jsonl", {"url": _path(d.url, self.origin), "suggested": d.suggested_filename,
                                                    "saved_as": name, "bytes": len(data),
                                                    "sha256": hashlib.sha256(data).hexdigest()})
            return Outcome(True, f"downloaded {d.suggested_filename} and saved it as out/{name}", record["tool"])

        # click: a submit-shaped click is browser_submit and needs the user's approval; anything else is a click.
        submits = g.element.get("submits")
        outward = bool(submits) and submits["method"] != "get"
        tool = "browser_submit" if outward else "browser_click"
        record["stop_condition"] = ("the form is submitted" if outward else
                                    f"the page responds to {g.ref} \"{g.name}\"")
        summary = (f"submit the form to {submits['action']} via \"{g.name}\"" if outward else f"click \"{g.name}\"")
        if not self._authorize(tool, summary, record, identify(tool, "click", g.element)):
            if outward:
                return Outcome(False, "the user DENIED approval for this submission: it was not sent", tool)
            return Outcome(False, "the gate refused the click", tool)
        point, (px, py), lands = self._point(g)
        record.update(coords={"x": point.x, "y": point.y}, landed_on_target=lands)
        sent = False
        if outward:
            self.backstop.arm(record["approval"]["id"])
        try:
            self.page.mouse.click(px, py)
            if outward:  # the POST is issued after the click returns: wait until it spends the approval
                for _ in range(200):
                    if self.backstop.armed is None:
                        sent = True
                        break
                    self.page.wait_for_timeout(50)
            self._settle()
        finally:
            self.backstop.disarm()
        after = _path(self.page.url, self.origin)
        if outward:
            record["sent"] = sent
            return Outcome(sent, (f"approved and submitted; now at {after}" if sent else
                                  "approved, but the click sent no submission"), tool)
        return Outcome(True, f"clicked {g.ref} \"{g.name}\"; now at {after}", tool)
