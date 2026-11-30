"""Slice 2 (#36): the planner proposes one action through core's backend interface; a fake in tests."""

import json

import pytest

from macpilot.planner import Action, InvalidAction, Planner, parse_action, prompt


class Scripted:
    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def complete(self, p):
        self.prompts.append(p)
        return self.replies.pop(0)


def executor(client, tmp_path):
    import dataclasses
    from sensei_core.config import load_models
    from sensei_core.executor import Executor
    from sensei_core.router import Router
    from sensei_core.trace import TraceWriter
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="t", session_id="s")
    routes = {n: dataclasses.replace(r, est_cost_per_1k_tokens=0.0) for n, r in load_models().items()}
    return Executor(Router(routes, trace=trace), {"cheap_api": client, "local_private": client}, trace=trace)


def test_replies_parse_from_json_fences_and_think_blocks():
    assert parse_action('<think>hmm {"action":"done"}</think>```json\n{"action": "click", "target": "e2"}\n```') \
        == Action("click", target="e2")
    a = parse_action('{"action": "write_file", "filename": "f.json", "content": "{}", "note": "x"}')
    assert (a.kind, a.filename, a.content, a.note) == ("write_file", "f.json", "{}", "x")


@pytest.mark.parametrize("reply, match", [("no json here", "no JSON"), ('{"action": "fly"}', "unknown action"),
                                          ('{"action": "type", "target": "e1"}', "needs text"),
                                          ('[1, 2]', "no JSON")])
def test_invalid_replies_are_refused(reply, match):
    with pytest.raises(InvalidAction, match=match):
        parse_action(reply)


def test_the_audit_summary_never_carries_typed_text_or_file_content():
    s = Action("type", target="e3", text="secret words", note="remember").summary()
    assert s == {"action": "type", "target": "e3", "text_chars": 12, "note_chars": 8}


def test_the_planner_goes_through_cores_executor_and_reports_a_bad_reply(tmp_path):
    client = Scripted('{"action": "navigate", "url": "/about"}', "sorry, I can't")
    planner = Planner(executor(client, tmp_path))
    first = planner.propose("find the CEO", "Page: /", [], [], [], {"http://x/team": "Mira Castellanos | CEO"})
    assert first.action == Action("navigate", url="/about") and first.route == "cheap_api"
    assert "PAGES YOU HAVE READ" in client.prompts[0] and "Mira Castellanos" in client.prompts[0]
    second = planner.propose("find the CEO", "Page: /about", [], [])
    assert second.action is None and "no JSON" in second.error
    events = [json.loads(l)["event_type"] for l in (tmp_path / "trace.jsonl").read_text().splitlines()]
    assert events.count("route_decision") == 2  # core's router decided each call


def test_the_prompt_states_the_approval_rule():
    assert "approve every submission" in prompt("t", "p", [], [])
