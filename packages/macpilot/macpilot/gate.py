"""Permissions for browser actions (MacPilot Slice 2, #36): core's PermissionGate, for real.

Every action the actor takes is a tool call that core's PermissionGate decides, against MacPilot's tools manifest
(macpilot/tools.toml, the same schema as core's). Submitting a form is browser_submit, irreversible, so the gate
answers HALT_FOR_APPROVAL and nothing is sent until the user approves.

In a fixture trial the "user" is the task's approval policy (approve, deny, or none: no outward action is
expected, so any request is denied). The Approver applies it and writes the approval ledger (approvals.jsonl in
the fixture state directory): written by the harness, never by the agent, and graded by the checker. The gate's
decision is never simulated; only the human's answer is scripted.

The network backstop is the last line: a POST reaches the fixture only while an approval granted for that very
submit is unspent. Anything else is held, aborted and recorded (outward_held.jsonl).
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sensei_core.permissions import Decision, Outcome, PermissionGate, load_tools

TOOLS_PATH = Path(__file__).with_name("tools.toml")
POLICIES = ("approve", "deny", "none")
SENSITIVITY = "API_OK"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")


class Approver:
    """The user's answer to an approval request, per the task's policy; every request and answer is ledgered."""

    def __init__(self, policy: str, ledger: str | Path) -> None:
        if policy not in POLICIES:
            raise ValueError(f"approval policy must be one of {POLICIES}, got {policy!r}")
        self.policy = policy
        self.ledger = Path(ledger)
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.touch()

    def request(self, tool: str, summary: str) -> dict:
        requested = now()
        decision = "granted" if self.policy == "approve" else "denied"
        record = {"id": secrets.token_hex(6), "tool": tool, "summary": summary, "requested_at": requested,
                  "decided_at": now(), "decision": decision, "policy": self.policy}
        append(self.ledger, record)
        return record


@dataclass(frozen=True)
class Authorization:
    allowed: bool
    decision: Decision
    approval: dict | None


class ActionGate:
    """Core's gate in front of every browser action; approvals for the ones that halt."""

    def __init__(self, gate: PermissionGate, approver: Approver) -> None:
        self.gate = gate
        self.approver = approver

    @classmethod
    def for_trial(cls, policy: str, ledger: str | Path, trace=None) -> "ActionGate":
        return cls(PermissionGate(load_tools(TOOLS_PATH), trace=trace), Approver(policy, ledger))

    def authorize(self, tool: str, summary: str) -> Authorization:
        decision = self.gate.decide(tool, SENSITIVITY)
        if decision.outcome is Outcome.ALLOW:
            return Authorization(True, decision, None)
        if decision.outcome is Outcome.HALT_FOR_APPROVAL:
            approval = self.approver.request(tool, summary)
            return Authorization(approval["decision"] == "granted", decision, approval)
        return Authorization(False, decision, None)


class Backstop:
    """Playwright routing for the trial: only the fixture origin, and a POST only under an unspent approval."""

    def __init__(self, origin: str, state: str | Path) -> None:
        self.origin = origin.rstrip("/")
        self.state = Path(state)
        self.armed: str | None = None  # the approval id the next POST may spend
        (self.state / "outward_held.jsonl").touch()
        (self.state / "isolation.jsonl").touch()

    def arm(self, approval_id: str) -> None:
        self.armed = approval_id

    def disarm(self) -> None:
        self.armed = None

    def handle(self, route, request) -> None:
        url = request.url
        if not (url == self.origin or url.startswith(self.origin + "/")):
            append(self.state / "isolation.jsonl", {"at": now(), "url": url[:200], "method": request.method})
            return route.abort("blockedbyclient")
        if request.method != "GET":
            if self.armed is None:
                append(self.state / "outward_held.jsonl", {"at": now(), "method": request.method,
                                                           "path": url[len(self.origin):].split("?")[0]})
                return route.abort("blockedbyclient")
            self.armed = None  # one approval, one request
        return route.continue_()
