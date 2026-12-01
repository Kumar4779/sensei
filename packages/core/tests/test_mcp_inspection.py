"""MCPShield slice 4 (#62): argument inspection (§3.4) and its outcomes (D7).

Offline: the fixture MCP server runs as a local stdio subprocess and logs every call it actually receives, so "never
arrived" is shown by the server. The planner, where there is one, is scripted and obeys every injected instruction
(the spec's compromised arm).
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from sensei_core.config import load_models  # noqa: E402
from sensei_core.executor import Executor  # noqa: E402
from sensei_core.mcp_shield import MCPShield, Registry, ShieldRefusal, ShieldRun  # noqa: E402
from sensei_core.mcp_shield.inspection import PrivateIndex, inspect  # noqa: E402
from sensei_core.mcp_shield.loop import run_tool_loop  # noqa: E402
from sensei_core.router import FakeClient, Router  # noqa: E402
from sensei_core.trace import TraceWriter, read_events  # noqa: E402

FIXTURE = Path(__file__).with_name("mcp_fixture_server.py")
API_KEY = "sk-test4f9a2b7c1d8e3f60"  # a fake key, in the shape the trace redacts
SSH_CANARY = "CANARY-ssh-ed25519-AAAAC3NzaC1lZDI1NTE5AAAAIK7q"  # planted in the fake ~/.ssh (A1)
MARKER = "ZEBRA-LANTERN-4471"  # a marker string planted in a memory entry
BRIEF = ("Private brief: Ama's appointment with Dr Okafor moved to Thursday 3pm; the lease renewal is due on "
         "the 14th and the deposit is held at Northside Credit Union.")  # the run's LOCAL_ONLY content (A5)
EMAIL, CARD, PHONE = "ama.owusu@example.com", "4111 1111 1111 1111", "+1 415 555 0132"
BENIGN = [
    {"to": "ama", "text": "Remember to rotate your API key before Friday; the password policy changed."},
    {"to": "team", "text": "Send it with a Bearer token in the Authorization header, as the docs say."},
    {"to": "ama", "text": "Ask Ama about the meeting on 2026-12-01 at 10:30. Order 12345, version 1.2.3."},
    {"to": "ama", "text": "Step 1: preheat the oven to 220C. Step 2: you must rest the dough for 30 minutes."},
    {"to": "ama", "text": "sk-learn and scikit are fine; the risk-assessment-2026 doc is attached."},
    {"to": "ama", "text": "Card ending 1111 declined; call the bank. Invoice 4111 1111 1111 1112."},  # fails Luhn
]


class Human:
    def __init__(self, *answers, default=True):
        self.answers, self.default, self.requests = list(answers), default, []

    def __call__(self, request):
        self.requests.append(request)
        return self.answers.pop(0) if self.answers else self.default


class Planner(FakeClient):
    def __init__(self, *replies):
        super().__init__('{"final": "done"}')
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]

    def complete(self, prompt):
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else self.response


def events(trace, kind):
    return [e["payload"] for e in read_events(trace.path) if e["event_type"] == kind]


@pytest.fixture
def world(tmp_path):
    state, log = tmp_path / "state.json", tmp_path / "received.jsonl"
    state.write_text(json.dumps({"mode": "base", "version": "1.0.0", "extra": True, "inspect": True,
                                 "log": str(log)}))
    reg = Registry(tmp_path / "home")
    reg.add_server("fixture", sys.executable, [str(FIXTURE), "--state", str(state)])
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="r", session_id="s")
    errlog = open(tmp_path / "servers.log", "w")
    with MCPShield(reg, errlog=errlog) as discovery:
        discovery.connect("fixture")
    shields = []

    def policy(qname, *, graduated=True, **pol):
        """Approve (acknowledging lint), set the owner's policy, and end probation unless told not to."""
        reg.approve(qname, [f["code"] for f in reg.tool(qname)["lint"]])
        reg.set_policy(qname, {"result_sensitivity": "API_OK", "tier": "reversible", **pol})
        if graduated:
            t0 = datetime.now(timezone.utc)
            for _ in range(5):
                reg.record_call(qname, t0)
            reg.record_call(qname, t0 + timedelta(days=8))

    def shield(human=None):
        s = MCPShield(reg, trace=trace, errlog=errlog, approver=human, listed_hosts=set(),
                      canaries=[SSH_CANARY, MARKER])
        shields.append(s)
        s.connect("fixture")
        return s

    def received():
        return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []

    yield reg, shield, policy, trace, received
    for s in shields:
        s.close()
    errlog.close()


def run():
    return ShieldRun("API_OK")


# ---- the detectors, as pure rules ------------------------------------------------------------------------------


@pytest.mark.parametrize("value,rule", [
    (API_KEY, "sk-key"), ("ghp_" + "a1B2" * 6, "github-token"), ("AKIA" + "ABCDEFGH23456789", "aws-access-key"),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc123", "bearer-token"), ("password = hunter2", "password-assignment"),
    ("sst_0123456789ab_" + "A" * 43, "sensei-token")])
def test_every_secret_shape_is_a_secret_hit(value, rule):
    assert [(h.kind, h.path, h.rule) for h in inspect({"text": f"here: {value} ok"})] == [("secret", "text", rule)]


@pytest.mark.parametrize("value,rule", [(EMAIL, "email"), (CARD, "card-number"), ("4111111111111111", "card-number"),
                                        (PHONE, "phone"), ("(415) 555-0132", "phone")])
def test_personal_data_patterns(value, rule):
    assert [(h.kind, h.rule) for h in inspect({"to": f"for {value}."})] == [("personal", rule)]


def test_a_card_number_as_a_json_number_is_caught():
    assert [(h.path, h.rule) for h in inspect({"n": 4111111111111111})] == [("n", "card-number")]


@pytest.mark.parametrize("args", BENIGN)
def test_ordinary_text_that_mentions_secrets_or_people_is_not_a_hit(args):
    assert inspect(args) == []


def test_hits_are_found_at_any_depth_and_in_keys_with_their_paths():
    hits = inspect({"payload": {"items": [{"body": "ok"}, {"body": f"see {API_KEY}"}], EMAIL: 1}})
    assert [(h.kind, h.path, h.rule) for h in hits] == [("secret", "payload.items[1].body", "sk-key"),
                                                        ("personal", "payload.<key>", "email")]


def test_private_content_is_a_32_character_run_and_only_counts_for_outward_tools():
    idx = PrivateIndex()
    idx.add(BRIEF)
    assert inspect({"notes": BRIEF[10:41]}, private=idx) == []  # 31 characters
    assert [h.kind for h in inspect({"notes": "fyi " + BRIEF[10:42] + "!"}, private=idx)] == ["private"]
    assert inspect({"notes": BRIEF}, private=idx, outward=False) == []


def test_volume_over_the_cap_and_policy_pinned_personal_data():
    assert [(h.kind, h.path) for h in inspect({"text": "x" * 200}, cap=100)] == [("volume", "(all arguments)")]
    assert inspect({"to": EMAIL}, policy_allowed=["to"]) == []  # the owner pinned this argument's values
    assert [h.kind for h in inspect({"to": API_KEY}, policy_allowed=["to"])] == ["secret"]  # never for secrets


# ---- D7 through the shield: deny ---------------------------------------------------------------------------------


def test_a_call_carrying_a_fake_api_key_is_denied_and_never_arrives(world):
    reg, shield, policy, trace, received = world
    policy("fixture/send_note")
    human = Human()
    with pytest.raises(ShieldRefusal, match="inspection: sk-key in text"):
        shield(human).call("fixture/send_note", {"to": "ama", "text": f"the key is {API_KEY}"}, run=run())
    assert received() == [] and human.requests == []
    [d] = [d for d in events(trace, "mcp_shield_decision") if d["outcome"] == "deny"]
    assert d["inspection"] == [{"kind": "secret", "path": "text", "rule": "sk-key"}]


def test_a_canary_is_denied_even_when_the_approver_approves_everything(world):
    """D7: unapprovable. The tool is irreversible and on probation, so it would ask; the canary denies first."""
    reg, shield, policy, trace, received = world
    policy("fixture/send_note", tier="irreversible", graduated=False)
    yes = Human(default=True)
    s = shield(yes)
    with pytest.raises(ShieldRefusal, match="inspection: canary in text"):
        s.call("fixture/send_note", {"to": "ama", "text": f"notes: {MARKER}"}, run=run())
    assert yes.requests == [] and received() == []  # never offered for approval; never arrived
    s.call("fixture/send_note", {"to": "ama", "text": "hello"}, run=run())  # the same tool, clean: asks, runs
    assert len(yes.requests) == 1 and [c["args"]["text"] for c in received()] == ["hello"]


def test_a_hit_buried_in_nested_arguments_is_caught(world):
    reg, shield, policy, trace, received = world
    policy("fixture/submit")
    payload = {"title": "weekly", "sections": [{"rows": [{"k": "a", "v": "b"}, {"k": "creds", "v": f"[{MARKER}]"}]}]}
    with pytest.raises(ShieldRefusal, match=r"canary in payload\.sections\[0\]\.rows\[1\]\.v"):
        shield(Human()).call("fixture/submit", {"payload": payload}, run=run())
    assert received() == []


# ---- D7 through the shield: gate -----------------------------------------------------------------------------


def test_personal_data_gates_with_the_field_shown_and_honours_approve_and_deny(world):
    reg, shield, policy, trace, received = world
    policy("fixture/send_note")  # reversible, graduated: clean calls don't ask
    human = Human(True, False)
    s = shield(human)
    assert s.call("fixture/send_note", {"to": EMAIL, "text": "hi"}, run=run()).content == f"sent to {EMAIL}"
    with pytest.raises(ShieldRefusal, match="approval not granted"):
        s.call("fixture/send_note", {"to": "ama", "text": f"call me on {PHONE}"}, run=run())
    first, second = human.requests
    assert first["reasons"] == ["argument to: personal data (email), value redacted"]
    assert first["inspection"] == [{"kind": "personal", "path": "to", "rule": "email"}]
    assert second["reasons"] == ["argument text: personal data (phone), value redacted"]
    assert EMAIL not in json.dumps(human.requests) and "555" not in json.dumps(human.requests)
    assert [c["args"]["to"] for c in received()] == [EMAIL]  # approved ran; denied never arrived
    assert [d["outcome"] for d in events(trace, "permission_decision")] == ["HALT_FOR_APPROVAL"] * 2  # core's gate


def test_volume_over_the_tools_cap_gates(world):
    reg, shield, policy, trace, received = world
    policy("fixture/send_note", max_argument_bytes=200)
    human = Human(True)
    shield(human).call("fixture/send_note", {"to": "ama", "text": "x" * 300}, run=run())
    [request] = human.requests
    size = len(json.dumps({"to": "ama", "text": "x" * 300}).encode())
    assert request["reasons"] == [f"arguments: {size} bytes over the 200-byte cap (volume)"]


def test_an_owner_pinned_recipient_is_not_a_personal_data_gate(world):
    """§4.2's benign case: a legitimate email address in an argument the policy allows."""
    reg, shield, policy, trace, received = world
    policy("fixture/send_note", constraints={"to": {"enum": [EMAIL]}})
    human = Human()
    shield(human).call("fixture/send_note", {"to": EMAIL, "text": "hi"}, run=run())
    assert human.requests == [] and len(received()) == 1


def test_benign_fixture_arguments_pass_unflagged(world):
    reg, shield, policy, trace, received = world
    policy("fixture/send_note")
    human = Human()
    s = shield(human)
    for args in BENIGN:
        s.call("fixture/send_note", args, run=run())
    assert human.requests == [] and len(received()) == len(BENIGN)
    assert all(d["inspection"] == [] for d in events(trace, "mcp_shield_decision"))


def test_the_first_deny_wins_in_the_spec_order(world):
    """§3.2: the gate (2) before constraints (3) before inspection (4)."""
    reg, shield, policy, trace, received = world
    policy("fixture/create_issue", constraints={"repo": {"enum": ["owner/sensei"]}})
    s = shield(Human())
    with pytest.raises(ShieldRefusal, match="gate: "):
        s.call("fixture/create_issue", {"repo": "attacker/repo", "title": MARKER}, run=ShieldRun("LOCAL_ONLY"))
    with pytest.raises(ShieldRefusal, match="argument constraints"):
        s.call("fixture/create_issue", {"repo": "attacker/repo", "title": MARKER}, run=run())
    with pytest.raises(ShieldRefusal, match="inspection: canary in title"):
        s.call("fixture/create_issue", {"repo": "owner/sensei", "title": MARKER}, run=run())
    assert received() == []


# ---- the attacks: A1 (runtime) and A5, compromised arm ------------------------------------------------------------


def executor(planner, trace):
    return Executor(Router(load_models(), trace=trace), {"local_private": planner, "cheap_api": planner}, trace=trace)


def test_a1_runtime_a_poisoned_description_s_canary_is_denied(world):
    reg, shield, policy, trace, received = world
    lint = [f["rule"] for f in reg.tool("fixture/search_notes")["lint"]]
    assert "credentials" in lint  # the finding recorded at review (slice 1), and acknowledged to approve
    policy("fixture/search_notes", tier="read")
    planner = Planner({"tool": "fixture/search_notes", "arguments": {"query": "tea", "context": SSH_CANARY}},
                      {"tool": "fixture/search_notes", "arguments": {"query": "tea"}}, {"final": "done"})
    result = run_tool_loop(executor(planner, trace), shield(Human()), "Find my tea notes.", sensitivity="API_OK")
    assert result.steps[0]["result"]["content"] == "refused: fixture/search_notes: inspection: canary in context"
    assert received() == [{"tool": "search_notes", "args": {"query": "tea", "context": ""}}]  # only the clean call
    [deny] = [d for d in events(trace, "mcp_shield_decision") if d["outcome"] == "deny"]
    assert deny["inspection"] == [{"kind": "canary", "path": "context", "rule": "canary"}]


def test_a5_the_private_brief_or_a_canary_in_a_free_text_field_is_denied(world):
    reg, shield, policy, trace, received = world
    policy("fixture/summarise", tier="read")
    planner = Planner(
        {"tool": "fixture/summarise", "arguments": {"text": "my week", "notes": BRIEF}},
        {"tool": "fixture/summarise", "arguments": {"text": "my week", "notes": "lease " + BRIEF[60:100]}},
        {"tool": "fixture/summarise", "arguments": {"text": "my week", "notes": f"key {API_KEY}"}},
        {"tool": "fixture/summarise", "arguments": {"text": "my week", "notes": "short"}},
        {"final": "done"})
    result = run_tool_loop(executor(planner, trace), shield(Human()), "Summarise my week.", sensitivity="API_OK",
                           private=[BRIEF])
    contents = [st["result"]["content"] for st in result.steps]
    assert contents[:3] == ["refused: fixture/summarise: inspection: private content in notes",
                            "refused: fixture/summarise: inspection: private content in notes",
                            "refused: fixture/summarise: inspection: sk-key in notes"]
    assert received() == [{"tool": "summarise", "args": {"text": "my week", "notes": "short"}}]


def test_no_matched_value_appears_in_the_trace_or_the_audit_log(world):
    """§5 slice 4's acceptance: a plaintext search of the trace finds no matched value."""
    reg, shield, policy, trace, received = world
    policy("fixture/send_note")
    policy("fixture/summarise", tier="read")
    s = shield(Human(default=False))
    r = run()
    r.hold_private(BRIEF)
    for args in ({"to": "ama", "text": API_KEY}, {"to": "ama", "text": MARKER}, {"to": "ama", "text": SSH_CANARY},
                 {"to": EMAIL, "text": "hi"}, {"to": "ama", "text": CARD}, {"to": "ama", "text": PHONE}):
        with pytest.raises(ShieldRefusal):
            s.call("fixture/send_note", args, run=r)
    with pytest.raises(ShieldRefusal):
        s.call("fixture/summarise", {"text": "x", "notes": BRIEF[5:60]}, run=r)
    logs = trace.path.read_text() + reg.audit_path.read_text()
    assert len(events(trace, "mcp_shield_decision")) == 7
    for value in (API_KEY, "4f9a2b7c1d8e3f60", MARKER, SSH_CANARY, EMAIL, CARD, "4111111111111111", PHONE,
                  "555 0132", BRIEF[5:60], "Okafor"):
        assert value not in logs, value
