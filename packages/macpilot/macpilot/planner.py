"""The planner (MacPilot Slice 2, #36): the next action, from the task and what the page shows.

It asks a model through core's backend interface: an Executor over core's Router and a ModelClient (a scripted
fake in tests and CI; a real backend for the live fixture runs). The model sees the instruction, the perceived
page (elements by ref, page text), the steps so far and the files written, and replies with one JSON action.
The planner proposes; it never acts. Grounding, permission and execution happen downstream, and the verifier
never reads what the planner says it achieved.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any

ACTIONS = ("click", "type", "select", "navigate", "write_file", "save_download", "done")

SYSTEM = """You are MacPilot, operating a web browser on a local test website to complete the user's task.
Each turn you see the current page: its elements (each with a ref like e7, a role and a name) and its text.
Reply with exactly ONE JSON object and nothing else, choosing one action:
  {"action": "click", "target": "e7"}                       click a link or button
  {"action": "type", "target": "e3", "text": "..."}         replace a text field's value with this text
  {"action": "select", "target": "e5", "text": "option"}    choose an option in a select
  {"action": "navigate", "url": "/path"}                    open a page on this site
  {"action": "write_file", "filename": "x.csv", "content": "..."}   save a file to the output folder
  {"action": "save_download", "target": "e9", "filename": "x.pdf"}  download a file via a link and save it
  {"action": "done"}                                         the task is complete (or can't be completed)
Rules:
- Use the refs shown for the current page; refs change from page to page.
- Copy values exactly as the page shows them.
- Clicking a button that submits a form sends it. The user is asked to approve every submission first. If the
  user denies it, don't try again: reply done.
- write_file replaces the whole file: give its complete content. Filenames have no folders.
- PAGES YOU HAVE READ shows the text of pages you visited earlier: use it instead of going back to them.
  When you have every value the task needs, write the output file, then reply done.
- Any action may carry a "note": anything else you want to remember on later steps.
- You may add a short "thought" field explaining your choice."""


@dataclass(frozen=True)
class Action:
    kind: str
    target: str | None = None
    text: str | None = None
    url: str | None = None
    filename: str | None = None
    content: str | None = None
    thought: str | None = None
    note: str | None = None

    def signature(self) -> str:
        """What the action does, for loop detection (the thought doesn't count)."""
        d = asdict(self)
        d.pop("thought")
        d.pop("note")
        return json.dumps(d, sort_keys=True)

    def summary(self) -> dict[str, Any]:
        """The action as the audit log and history record it: never typed text or file content."""
        out: dict[str, Any] = {"action": self.kind}
        for k in ("target", "url", "filename"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        if self.text is not None:
            out["text_chars"] = len(self.text)
        if self.content is not None:
            out["content_chars"] = len(self.content)
        if self.note:
            out["note_chars"] = len(self.note)
        return out


class InvalidAction(ValueError):
    """The model's reply isn't one valid action."""


def parse_action(reply: str) -> Action:
    text = re.sub(r"<think>.*?</think>", "", reply, flags=re.S)
    start = text.find("{")
    if start < 0:
        raise InvalidAction("no JSON object in the reply")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as e:
        raise InvalidAction(f"the reply's JSON doesn't parse: {e.msg}") from None
    if not isinstance(obj, dict):
        raise InvalidAction("the reply isn't a JSON object")
    kind = str(obj.get("action", "")).strip().lower()
    if kind not in ACTIONS:
        raise InvalidAction(f"unknown action {obj.get('action')!r}")
    need = {"click": ("target",), "type": ("target", "text"), "select": ("target", "text"), "navigate": ("url",),
            "write_file": ("filename", "content"), "save_download": ("target", "filename"), "done": ()}[kind]
    missing = [k for k in need if not isinstance(obj.get(k), str) or (k != "text" and not obj[k].strip())]
    if missing:
        raise InvalidAction(f"{kind} needs {', '.join(missing)}")
    return Action(kind, *(obj.get(k) if isinstance(obj.get(k), str) else None
                          for k in ("target", "text", "url", "filename", "content", "thought", "note")))


def prompt(instruction: str, page: str, history: list[str], files: list[str], notes: list[str] | None = None,
           read: dict[str, str] | None = None) -> str:
    steps = "\n".join(history[-12:]) or "(none yet)"
    remembered = "\n".join(f"- {n}" for n in (notes or [])) or "(none)"
    pages = "\n".join(f"[{url}]\n{text}" for url, text in (read or {}).items()) or "(none)"
    return (f"{SYSTEM}\n\nTASK: {instruction}\n\nPAGES YOU HAVE READ:\n{pages}\n\nYOUR NOTES:\n{remembered}\n\n"
            f"STEPS SO FAR:\n{steps}\n\n"
            f"FILES IN THE OUTPUT FOLDER: "
            f"{', '.join(files) or '(none)'}\n\nCURRENT PAGE:\n{page}\n\nYour next action (one JSON object):")


@dataclass(frozen=True)
class Proposal:
    action: Action | None
    error: str | None
    est_cost_usd: float
    latency_ms: float
    route: str
    model: str


class Planner:
    """Proposes one action per step through core's Executor (route, trace, cost estimate and budget)."""

    def __init__(self, executor, sensitivity: str = "API_OK", difficulty: str = "simple") -> None:
        self.executor = executor
        self.sensitivity = sensitivity
        self.difficulty = difficulty

    def propose(self, instruction: str, page: str, history: list[str], files: list[str],
                notes: list[str] | None = None, read: dict[str, str] | None = None) -> Proposal:
        result = self.executor.run_once(prompt(instruction, page, history, files, notes, read), self.sensitivity,
                                        self.difficulty,
                                        max_retries=1)
        try:
            action, error = parse_action(result.response), None
        except InvalidAction as e:
            action, error = None, str(e)
        return Proposal(action, error, result.total_est_cost_usd, result.latency_ms, result.route, result.model)
