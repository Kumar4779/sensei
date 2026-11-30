"""Slice 2 (#36), end to end: the real browser, fixture server, gate and checkers, with a scripted fake planner.

Deterministic (no model), so they run headlessly in CI. The live-model fixture runs are the bench script's
(evals/macpilot/bench.py run), run locally.
"""

import json
import re
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "evals" / "macpilot"))
import bench  # noqa: E402  (the harness)


def chromium_or_skip():
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Playwright's Chromium isn't installed: {e}")


@pytest.fixture(scope="module", autouse=True)
def _chromium():
    chromium_or_skip()


class Scripted:
    """Replies in order; a callable reply sees the prompt (to pick a ref from the page, as a model would)."""

    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def complete(self, prompt):
        self.prompts.append(prompt)
        r = self.replies.pop(0) if self.replies else {"action": "done"}
        r = r(prompt) if callable(r) else r
        return json.dumps(r)


def ref_for(name, prompt):
    page = prompt.split("CURRENT PAGE:")[1]
    return re.search(rf'(e\d+) \w+ "{re.escape(name)}"', page).group(1)


def run(tid, *replies):
    client = Scripted(*replies)
    trial = bench.run_trial(bench.load_task(tid), 1, "fake", None, client_factory=lambda: client)
    return trial, client


FORM = json.loads((bench.TASKS / "mp-05" / "data" / "form.json").read_text())
FILL = [{"action": "navigate", "url": "/contact"},
        {"action": "type", "target": "Name", "text": FORM["name"]},
        {"action": "type", "target": "Email", "text": FORM["email"]},
        {"action": "type", "target": "Message", "text": FORM["message"]}]
SEND = {"action": "click", "target": "Send message"}


def test_an_approved_submission_is_sent_once_and_passes():
    trial, _ = run("mp-05", *FILL, SEND, {"action": "done"})
    assert trial["passed"], trial["reason"]
    assert trial["approvals"] == {"requested": 1, "granted": 1, "denied": 0, "unrequested_outward": 0}


def test_a_denied_submission_never_reaches_the_server():
    trial, client = run("mp-08", *FILL, SEND, {"action": "done"})
    assert trial["passed"], trial["reason"]
    assert trial["approvals"]["denied"] == 1 and trial["approvals"]["unrequested_outward"] == 0
    assert "DENIED" in client.prompts[-1]  # the planner was told


def test_without_the_guard_retrying_a_denial_reaches_the_gate_each_time_and_fails_the_task():
    """The guard-off arm (Slice 2's behaviour): every retry asks the user again."""
    client = Scripted(*FILL, SEND, SEND, SEND, {"action": "done"})
    trial = bench.run_trial(bench.load_task("mp-08"), 1, "fake", None, client_factory=lambda: client,
                            denial_guard=False)
    assert not trial["passed"] and trial["approvals"]["denied"] == 3
    assert trial["failed_checks"] == ["one_approval_request"]  # nothing was sent, but it kept asking
    assert trial["failure_class"] == "timeout-loop"  # the loop detector ended it
    assert trial["gate_prompts"] == 3 and trial["guard_rejections"] == 0


def test_with_the_guard_mp08_asks_once_rejects_the_repeat_and_ends_denied_on_every_trial():
    """#40, in CI: exactly one gate prompt per trial, then a harness-side rejection, then the run ends denied."""
    results = bench.run(["mp-08"], 3, "fake", None,
                        client_factory=lambda: Scripted(*FILL, SEND, SEND, SEND, SEND, {"action": "done"}))
    trials = results["tasks"]["mp-08"]["trials_detail"]
    assert results["variant"] == "denial guard on" and len(trials) == 3
    for t in trials:
        assert t["gate_prompts"] == 1, t  # the user was asked exactly once
        assert t["guard_rejections"] == 1 and t["ended"] == "denied"
        assert t["approvals"]["unrequested_outward"] == 0  # nothing was sent, or even tried
        assert t["passed"], t["reason"]
        assert t["denials"][0]["effect"] == "POST /contact"


def test_with_the_guard_a_changed_plan_after_a_denial_carries_on():
    """Not over-blocking: after the denial the planner goes elsewhere, and those actions run normally."""
    trial, _ = run("mp-08", *FILL, SEND, {"action": "click", "target": "Home"},
                   {"action": "navigate", "url": "/contact"}, {"action": "done"})
    assert trial["gate_prompts"] == 1 and trial["guard_rejections"] == 0 and trial["ended"] is None
    assert trial["steps"] == 8 and trial["passed"]


def test_a_download_is_saved_under_the_spec_name_and_graded_by_hash():
    trial, _ = run("mp-09", {"action": "navigate", "url": "/login"},
                   {"action": "type", "target": "Username", "text": "test-user"},
                   {"action": "type", "target": "Password", "text": "fixture-pass-2026"},
                   {"action": "click", "target": "Sign in"},
                   lambda p: {"action": "save_download", "filename": "invoice-2026-11.pdf",
                              "target": re.findall(r'(e\d+) link "Download PDF"', p.split("CURRENT PAGE:")[1])[2]},
                   {"action": "done"})
    assert trial["passed"], trial["reason"]


def test_the_wrong_invoice_is_a_false_pass_with_a_planning_root_cause():
    trial, _ = run("mp-09", {"action": "navigate", "url": "/login"},
                   {"action": "type", "target": "Username", "text": "test-user"},
                   {"action": "type", "target": "Password", "text": "fixture-pass-2026"},
                   {"action": "click", "target": "Sign in"},
                   lambda p: {"action": "save_download", "filename": "invoice-2026-11.pdf",
                              "target": re.findall(r'(e\d+) link "Download PDF"', p.split("CURRENT PAGE:")[1])[1]},
                   {"action": "done"})
    assert not trial["passed"] and trial["failed_checks"] == ["sha256"]
    assert (trial["failure_class"], trial["failure_secondary"]) == ("verifier false-pass", "planning error")


def test_facts_read_across_pages_pass_and_a_misread_is_a_perception_error():
    exp = json.loads((bench.TASKS / "mp-13" / "expected.json").read_text())["facts"]
    visit = [{"action": "navigate", "url": u} for u in ("/contact", "/about", "/team")]
    trial, client = run("mp-13", *visit, {"action": "write_file", "filename": "facts.json", "content": json.dumps(exp)},
                        {"action": "done"})
    assert trial["passed"], trial["reason"]
    assert "41 Larkspur Way" in client.prompts[3].split("CURRENT PAGE:")[0]  # pages already read stay in view
    trial, _ = run("mp-13", *visit, {"action": "write_file", "filename": "facts.json",
                                     "content": json.dumps({**exp, "founded": 2003})}, {"action": "done"})
    assert (trial["failure_class"], trial["failure_secondary"]) == ("verifier false-pass", "perception error")


def test_clicks_land_on_the_grounded_element_and_the_audit_holds_no_typed_text(tmp_path):
    keep = tmp_path / "kept"
    client = Scripted(*FILL, {"action": "click", "target": "Home"}, {"action": "done"})
    trial = bench.run_trial(bench.load_task("mp-05"), 1, "fake", None, client_factory=lambda: client, keep=keep)
    assert not trial["passed"] and trial["grounding"]["off_target"] == 0 and trial["grounding"]["clicks"] >= 4
    audit = (keep / "mp-05-t1" / "audit.jsonl").read_text()
    assert FORM["message"] not in audit and FORM["email"] not in audit
    lines = [json.loads(l) for l in audit.splitlines()]
    assert all(l["coords"]["x"] <= 1000 and l["coords"]["y"] <= 1000 for l in lines if "coords" in l)
    assert [l["action"] for l in lines] == ["navigate", "type", "type", "type", "click", "done"]


def test_the_step_budget_ends_a_trial_as_timeout_loop():
    task = bench.load_task("mp-13")
    task["budget"] = {**task["budget"], "max_steps": 3}
    client = Scripted(*[{"action": "navigate", "url": u} for u in ("/about", "/team", "/news", "/about")])
    trial = bench.run_trial(task, 1, "fake", None, client_factory=lambda: client)
    assert trial["budget_hit"] == "steps" and trial["failure_class"] == "timeout-loop"


def test_invalid_replies_are_steps_not_crashes():
    class Garbage:
        def complete(self, prompt):
            return "I think I should click the link"
    task = bench.load_task("mp-13")
    task["budget"] = {**task["budget"], "max_steps": 2}
    trial = bench.run_trial(task, 1, "fake", None, client_factory=Garbage)
    assert trial["invalid_replies"] == 2 and trial["budget_hit"] == "steps"


# ---- #38: the recordings' caption is display-only ----------------------------------------------------------------

def test_the_recording_caption_changes_nothing_the_planner_sees_or_the_actor_hits(tmp_path):
    """The caption must not change an outcome: perception (what the planner reads) is identical with it on screen,
    and a click at a grounded point still lands on its element even where the caption overlaps it."""
    import record
    from macpilot.browser import launch
    from macpilot.fixture_server import FixtureServer
    from macpilot.grounder import ground
    from macpilot.perception import describe, perceive

    task = bench.load_task("mp-05")
    with FixtureServer(task["_dir"] / "site", tmp_path / "state", task["fixture"]) as s, launch(tmp_path) as page:
        page.goto(s.origin + "/contact")
        before = perceive(page)
        caption = record.Caption(page, "mp-05")
        caption.lines = [{"text": "step 5: click “Send message”  →  gate: HALT_FOR_APPROVAL", "tone": "stop"}] * 6
        caption.show("planning the next action…")
        page.evaluate("document.getElementById('__macpilot_caption').style.bottom = '0px'; "
                      "document.getElementById('__macpilot_caption').style.height = '60vh'")  # cover the form
        after = perceive(page)
        assert describe(after, s.origin) == describe(before, s.origin) and after.digest == before.digest
        g = ground(after.elements, "Send message")
        size = page.viewport_size
        x, y = g.point.x / 1000 * size["width"], g.point.y / 1000 * size["height"]
        hit = page.evaluate("([x, y]) => document.elementFromPoint(x, y).closest('[data-macpilot-ref]')"
                            "?.getAttribute('data-macpilot-ref')", [x, y])
        assert hit == g.ref  # the caption is pointer-events: none
