"""The denial guard (#40): once the permission gate denies an action, that action is dead for the rest of the run.

Measured in MacPilot Slice 2 (#36): on MP-08 the planner retried a denied submit, and every retry asked the user
again. The gate refused each one and nothing was sent, but repeated prompts are how a user is worn down into
approving (DESIGN.md Threat 8, approval fatigue). So the loop remembers denials, rather than asking the planner to.

An action's identity is what the user was asked about, not how the planner happened to point at it:
  - tool:   the gate's tool name (browser_submit, browser_click, write_file, ...);
  - target: the grounded element's role and accessible name (refs change from page to page; the page URL isn't
            part of it, so leaving and coming back doesn't make a denied submit new);
  - effect: what it would do: a submit's method and form action, a link's href, a file's name, a path.
Typed field values are not part of it: a denial of "send this form" holds for the run, whatever is typed into it.
A different target or a different effect is a different action, and goes to the gate as usual.

Per run, the first denial is the gate's (one prompt to the user). After that, the same action is rejected here,
without reaching the gate or the user, and the planner is told it is denied and final. Proposed again after that,
the run ends, with the denial as its outcome.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ActionIdentity:
    tool: str
    target: tuple[str, str] | None  # (role, accessible name), or None for actions without an element
    effect: str

    def as_dict(self) -> dict[str, Any]:
        return {"tool": self.tool, "target": list(self.target) if self.target else None, "effect": self.effect}

    def __str__(self) -> str:
        t = f" {self.target[0]} \"{self.target[1]}\"" if self.target else ""
        return f"{self.tool}{t} ({self.effect})"


def identify(tool: str, kind: str, element: dict[str, Any] | None = None, *, url: str | None = None,
             filename: str | None = None) -> ActionIdentity:
    target = (element["role"], element["name"]) if element else None
    if element and element.get("submits"):
        effect = f"{element['submits']['method'].upper()} {element['submits']['action']}"
    elif element and element.get("href"):
        effect = f"{kind} {element['href']}" + (f" -> {filename}" if filename else "")
    elif filename:
        effect = f"{kind} {filename}"
    elif url:
        effect = f"{kind} {url}"
    else:
        effect = kind
    return ActionIdentity(tool, target, effect)


ALLOW, BLOCK, END = "allow", "block", "end"


@dataclass
class DenialMemory:
    """Denied actions, for one run. check() before the gate; record() when the gate denies."""

    denied: dict[ActionIdentity, dict[str, Any]] = field(default_factory=dict)
    rejections: int = 0  # proposals rejected here, never reaching the gate

    def check(self, identity: ActionIdentity) -> str:
        entry = self.denied.get(identity)
        if entry is None:
            return ALLOW
        if entry["told_final"]:
            return END
        entry["told_final"] = True
        self.rejections += 1
        return BLOCK

    def record(self, identity: ActionIdentity, step: int, reason: str) -> None:
        self.denied.setdefault(identity, {"step": step, "reason": reason, "told_final": False})

    def summary(self) -> list[dict[str, Any]]:
        return [{**i.as_dict(), "denied_at_step": e["step"], "reason": e["reason"]} for i, e in self.denied.items()]
