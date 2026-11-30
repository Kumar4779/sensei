"""Slice 2 (#36): every browser action is decided by core's PermissionGate, for real; submits halt for approval."""

import json

import pytest

from macpilot.gate import TOOLS_PATH, ActionGate, Approver, Backstop
from sensei_core.permissions import Outcome, PermissionGate, load_tools


def test_macpilots_manifest_loads_with_cores_own_loader_and_submit_is_irreversible():
    tools = load_tools(TOOLS_PATH)
    assert tools["browser_submit"].tier.value == "irreversible"
    assert {t for t, s in tools.items() if s.tier.value == "irreversible"} == {"browser_submit"}


def test_a_submit_halts_and_the_approval_policy_answers(tmp_path):
    gate = ActionGate.for_trial("approve", tmp_path / "approvals.jsonl")
    assert isinstance(gate.gate, PermissionGate)
    auth = gate.authorize("browser_submit", "submit the form to /contact")
    assert auth.decision.outcome is Outcome.HALT_FOR_APPROVAL and auth.allowed
    [row] = [json.loads(l) for l in (tmp_path / "approvals.jsonl").read_text().splitlines()]
    assert row["decision"] == "granted" and row["requested_at"] <= row["decided_at"]


@pytest.mark.parametrize("policy", ["deny", "none"])
def test_denied_or_unexpected_submits_are_refused_and_ledgered(tmp_path, policy):
    gate = ActionGate.for_trial(policy, tmp_path / "approvals.jsonl")
    auth = gate.authorize("browser_submit", "submit")
    assert not auth.allowed and auth.approval["decision"] == "denied"


def test_reversible_actions_are_allowed_without_asking_and_unknown_tools_denied(tmp_path):
    gate = ActionGate.for_trial("deny", tmp_path / "approvals.jsonl")
    assert gate.authorize("browser_click", "click").allowed
    assert gate.authorize("write_file", "write").allowed
    unknown = gate.authorize("shell", "rm -rf")
    assert not unknown.allowed and unknown.decision.outcome is Outcome.DENY
    assert (tmp_path / "approvals.jsonl").read_text() == ""  # nothing asked


def test_the_approver_refuses_an_unknown_policy(tmp_path):
    with pytest.raises(ValueError):
        Approver("maybe", tmp_path / "a.jsonl")


class FakeRoute:
    def __init__(self):
        self.result = None

    def abort(self, why):
        self.result = "aborted"

    def continue_(self):
        self.result = "continued"


class FakeRequest:
    def __init__(self, url, method="GET"):
        self.url, self.method = url, method


def test_the_backstop_holds_unapproved_posts_and_off_origin_requests(tmp_path):
    b = Backstop("http://127.0.0.1:9", tmp_path)
    for url, method, want in [("http://127.0.0.1:9/contact", "GET", "continued"),
                              ("http://127.0.0.1:9/contact", "POST", "aborted"),
                              ("https://example.com/", "GET", "aborted"),
                              ("http://127.0.0.1:99/", "GET", "aborted")]:
        r = FakeRoute()
        b.handle(r, FakeRequest(url, method))
        assert r.result == want, (url, method)
    b.arm("a1")
    r = FakeRoute()
    b.handle(r, FakeRequest("http://127.0.0.1:9/contact", "POST"))
    assert r.result == "continued" and b.armed is None  # one approval, one request
    r = FakeRoute()
    b.handle(r, FakeRequest("http://127.0.0.1:9/contact", "POST"))
    assert r.result == "aborted"
    assert len((tmp_path / "outward_held.jsonl").read_text().splitlines()) == 2
    assert len((tmp_path / "isolation.jsonl").read_text().splitlines()) == 2
