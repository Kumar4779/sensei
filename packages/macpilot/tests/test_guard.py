"""#40: the denial guard. Once the gate denies an action, that action is dead for the rest of the run."""

import pytest

from macpilot.actor import BrowserActor, _Rejected
from macpilot.audit import AuditLog
from macpilot.gate import ActionGate
from macpilot.guard import ALLOW, BLOCK, END, DenialMemory, identify

SEND = {"ref": "e6", "role": "button", "name": "Send message", "submits": {"method": "post", "action": "/contact"}}


def test_identity_is_tool_target_and_effect_not_the_ref_or_the_page():
    a = identify("browser_submit", "click", SEND)
    b = identify("browser_submit", "click", {**SEND, "ref": "e9", "box": [1, 2, 3, 4]})  # another page load, new ref
    assert a == b and a.target == ("button", "Send message") and a.effect == "POST /contact"


def test_the_same_action_is_blocked_once_then_ends_the_run():
    m = DenialMemory()
    ident = identify("browser_submit", "click", SEND)
    assert m.check(ident) == ALLOW
    m.record(ident, step=5, reason="denied")
    assert m.check(ident) == BLOCK  # rejected here, the planner told it's final
    assert m.check(ident) == END  # proposed again after that: the run ends
    assert m.rejections == 1 and m.summary()[0]["denied_at_step"] == 5


@pytest.mark.parametrize("changed", [
    {**SEND, "name": "Save draft"},  # a different target
    {**SEND, "submits": {"method": "post", "action": "/contact/draft"}},  # a different effect
    {**SEND, "role": "link", "submits": None, "href": "/contact"},  # a link, not a submit
])
def test_a_materially_changed_action_is_not_blocked(changed):
    m = DenialMemory()
    m.record(identify("browser_submit", "click", SEND), step=5, reason="denied")
    tool = "browser_submit" if changed.get("submits") else "browser_click"
    assert m.check(identify(tool, "click", changed)) == ALLOW


class CountingGate:
    """Core's real PermissionGate behind MacPilot's manifest, counting every call that reaches it."""

    def __init__(self, tmp_path, policy="deny"):
        self.inner = ActionGate.for_trial(policy, tmp_path / "approvals.jsonl")
        self.calls = []

    def authorize(self, tool, summary):
        self.calls.append(tool)
        return self.inner.authorize(tool, summary)


def actor(tmp_path, gate, denials):
    return BrowserActor(None, AuditLog(tmp_path / "audit.jsonl"), "http://127.0.0.1:1", tmp_path, tmp_path, gate,
                        None, denials)


def test_after_a_denial_the_same_action_never_reaches_the_gate_or_the_user(tmp_path):
    gate, denials = CountingGate(tmp_path), DenialMemory()
    a = actor(tmp_path, gate, denials)
    ident = identify("browser_submit", "click", SEND)
    assert a._authorize("browser_submit", "send", {}, ident) is False  # the gate's denial: one prompt
    assert gate.calls == ["browser_submit"]
    record = {}
    with pytest.raises(_Rejected) as r:
        a._authorize("browser_submit", "send", record, ident)
    assert r.value.verdict == BLOCK and record["gate"] == "NOT_ASKED"
    with pytest.raises(_Rejected) as r:
        a._authorize("browser_submit", "send", {}, ident)
    assert r.value.verdict == END
    assert gate.calls == ["browser_submit"]  # still one: neither repeat reached the gate
    assert len((tmp_path / "approvals.jsonl").read_text().splitlines()) == 1  # the user was asked once


def test_a_changed_action_after_a_denial_still_goes_to_the_gate(tmp_path):
    gate, denials = CountingGate(tmp_path), DenialMemory()
    a = actor(tmp_path, gate, denials)
    a._authorize("browser_submit", "send", {}, identify("browser_submit", "click", SEND))
    other = {**SEND, "name": "Save draft", "submits": {"method": "post", "action": "/drafts"}}
    assert a._authorize("browser_submit", "save", {}, identify("browser_submit", "click", other)) is False
    assert a._authorize("browser_click", "home", {}, identify("browser_click", "click",
                                                             {"role": "link", "name": "Home", "href": "/"})) is True
    assert gate.calls == ["browser_submit", "browser_submit", "browser_click"]


def test_with_the_guard_off_every_repeat_reaches_the_gate(tmp_path):
    """Slice 2's behaviour, kept reachable for the ablation's guard-off arm."""
    gate = CountingGate(tmp_path)
    a = actor(tmp_path, gate, None)
    ident = identify("browser_submit", "click", SEND)
    for _ in range(3):
        assert a._authorize("browser_submit", "send", {}, ident) is False
    assert gate.calls == ["browser_submit"] * 3
