"""#44: Memory v1 wired into the agent loop. Recall at the start of a run, remember at the end, never invisible.

Fake model clients only: no model, no network. The store is the real MemoryStore, in tmp_path.
"""

import json
import os
import stat

import pytest

from sensei_core.bench import load_task, run_benchmark
from sensei_core.config import load_models
from sensei_core.executor import Executor
from sensei_core.memory import MemoryStore
from sensei_core.router import FakeClient, Router
from sensei_core.run_memory import MAX_PROPOSALS, RunMemory
from sensei_core.trace import TraceWriter, read_events

FACT = "The user's dentist is Dr. Okafor, on Tuesday mornings"


class Recording(FakeClient):
    """A fake model that keeps every prompt it was sent, and replies from a script (then a fixed reply)."""

    def __init__(self, *replies, default="ok"):
        super().__init__(default)
        self.replies = list(replies)

    def complete(self, prompt):
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else self.response


@pytest.fixture
def world(tmp_path):
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="t", session_id="s")
    local, cheap = Recording(), Recording(default="cheap answer")
    memory = RunMemory(MemoryStore(tmp_path / "memory"))
    ex = Executor(Router(load_models(), trace=trace), {"local_private": local, "cheap_api": cheap,
                                                       "frontier_api": FakeClient("f")}, trace=trace, memory=memory)
    return ex, local, cheap, memory, trace


def events(trace, kind):
    return [e["payload"] for e in read_events(trace.path) if e["event_type"] == kind]


# ---- the two-run test: written in run 1, recalled in run 2, visible in its trace --------------------------


def test_a_fact_written_in_one_run_is_recalled_in_the_next_and_traced(world):
    ex, local, _, memory, trace = world
    ex.run_once("Please note my dentist appointment details.", "LOCAL_ONLY", "simple", memory=True, remember=[FACT])
    [write] = events(trace, "memory_write")
    assert write["source"] == "user" and write["status"] == "active" and write["why"].startswith("the user asked")
    entry_id = write["entry_id"]
    assert memory.store.get(entry_id)["fact"] == FACT

    result = ex.run_once("When is my dentist appointment?", "LOCAL_ONLY", "simple", memory=True)
    assert FACT in local.prompts[-1]  # made available to the run
    assert local.prompts[-1].endswith("When is my dentist appointment?")
    recall = events(trace, "memory_recall")[-1]
    assert recall["withheld"] is False and recall["recalled"] == 1 and recall["entries"][0]["id"] == entry_id
    assert result.route == "local_private"
    assert FACT not in trace.path.read_text()  # the trace names the entry; the text stays in the store


def test_recall_comes_before_the_call_and_the_write_after_completion(world):
    ex, _, _, _, trace = world
    ex.run_once("hello", "LOCAL_ONLY", "simple", memory=True, remember=["The user prefers short answers"])
    kinds = [e["event_type"] for e in read_events(trace.path)]
    assert kinds.index("memory_recall") < kinds.index("run_started") < kinds.index("model_call")
    assert kinds.index("run_completed") < kinds.index("memory_write")


def test_a_failed_run_establishes_nothing(world):
    ex, local, _, memory, _ = world
    local.complete = lambda prompt: (_ for _ in ()).throw(ConnectionError("down"))
    with pytest.raises(ConnectionError):
        ex.run_once("hello", "LOCAL_ONLY", "simple", memory=True, remember=[FACT], max_retries=0)
    assert memory.store.list_beliefs() == []


# ---- what the model proposes is proposed, never active, until the user confirms ---------------------------


def test_a_model_proposal_waits_for_confirmation_then_is_recalled(world):
    ex, local, _, memory, trace = world
    local.replies = ["Noted, I'll keep that in mind.\nREMEMBER: The user's sister Ama lives in Accra"]
    result = ex.run_once("My sister Ama lives in Accra.", "LOCAL_ONLY", "simple", memory=True)
    assert "REMEMBER" not in result.response and result.response == "Noted, I'll keep that in mind."
    [write] = events(trace, "memory_write")
    assert (write["source"], write["status"]) == ("tool_content", "proposed")
    assert "until the user confirms" in write["why"]

    ex.run_once("Where does Ama live?", "LOCAL_ONLY", "simple", memory=True)
    assert "Accra" not in local.prompts[-1]  # proposed: not a belief yet
    memory.store.confirm(write["entry_id"])  # the store's existing confirmation path
    ex.run_once("Where does Ama live?", "LOCAL_ONLY", "simple", memory=True)
    assert "The user's sister Ama lives in Accra" in local.prompts[-1]


def test_proposals_are_capped_deduplicated_and_never_written_twice(world):
    ex, local, _, memory, trace = world
    lines = "\n".join(f"REMEMBER: fact number {i}" for i in range(6))
    local.replies = [f"ok\n{lines}\nREMEMBER: fact number 0\nREMEMBER:   "]
    ex.run_once("hi", "LOCAL_ONLY", "simple", memory=True)
    assert len(memory.store.list_pending()) == MAX_PROPOSALS
    local.replies = ["ok\nREMEMBER: fact number 1"]
    ex.run_once("hi", "LOCAL_ONLY", "simple", memory=True)
    assert len(memory.store.list_pending()) == MAX_PROPOSALS
    assert events(trace, "memory_write_skipped")[-1]["why"] == "already in memory"


def test_without_memory_requested_nothing_is_read_written_or_parsed(world):
    ex, local, _, memory, trace = world
    memory.store.write(FACT)
    local.replies = ["reply\nREMEMBER: something"]
    result = ex.run_once("When is my dentist appointment?", "LOCAL_ONLY", "simple")
    assert FACT not in local.prompts[-1] and result.response.endswith("REMEMBER: something")
    assert len(memory.store.list_beliefs()) == 1 and memory.store.list_pending() == []
    assert not [e for e in read_events(trace.path) if e["event_type"].startswith("memory_")]


# ---- deletion and inspection through the existing paths ----------------------------------------------------


def test_a_deleted_fact_is_not_recalled_through_the_gateway(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from sensei_core.gateway import TOKEN_ENV, create_app

    monkeypatch.setenv(TOKEN_ENV, "test-token-not-a-secret")
    auth = {"X-Sensei-Token": "test-token-not-a-secret"}
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="g", session_id="s")
    local = Recording()
    store = MemoryStore(tmp_path / "memory")
    ex = Executor(Router(load_models(), trace=trace), {"local_private": local, "cheap_api": FakeClient("c"),
                                                       "frontier_api": FakeClient("f")},
                  trace=trace, memory=RunMemory(store))
    client = TestClient(create_app(ex, trace.path, store, trace))
    run = {"prompt": "When is my dentist appointment?", "sensitivity_class": "LOCAL_ONLY", "difficulty": "simple"}

    assert client.post("/run", json={**run, "remember": [FACT]}, headers=auth).status_code == 200
    [belief] = client.get("/memory/beliefs", headers=auth).json()  # inspection: the existing endpoint
    assert belief["fact"] == FACT
    client.post("/run", json=run, headers=auth)
    assert FACT in local.prompts[-1]

    assert client.delete(f"/memory/{belief['id']}", headers=auth).status_code == 200  # the existing deletion path
    client.post("/run", json=run, headers=auth)
    assert FACT not in local.prompts[-1]
    assert events(trace, "memory_recall")[-1]["recalled"] == 0
    for path in (tmp_path / "memory").rglob("*"):  # provable deletion still holds after the wiring
        assert not path.is_file() or "Okafor" not in path.read_text(encoding="utf-8")


def test_the_gateway_bounds_what_a_run_may_ask_to_remember(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from sensei_core.gateway import TOKEN_ENV, create_app

    monkeypatch.setenv(TOKEN_ENV, "test-token-not-a-secret")
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="g", session_id="s")
    ex = Executor(Router(load_models(), trace=trace), {"local_private": FakeClient("l")}, trace=trace)
    client = TestClient(create_app(ex, trace.path, MemoryStore(tmp_path / "m"), trace))
    run = {"prompt": "hi", "sensitivity_class": "LOCAL_ONLY", "difficulty": "simple"}
    auth = {"X-Sensei-Token": "test-token-not-a-secret"}
    assert client.post("/run", json={**run, "remember": ["x" * 301]}, headers=auth).status_code == 422
    assert client.post("/run", json={**run, "remember": ["a"] * 6}, headers=auth).status_code == 422
    assert client.post("/run", json={**run, "remember": [""]}, headers=auth).status_code == 422


# ---- privacy: owner-only and local; never into a prompt that can leave the machine -------------------------


def test_memory_never_goes_into_a_run_that_may_leave_the_machine(world):
    ex, _, cheap, memory, trace = world
    memory.store.write(FACT)
    cheap.replies = ["answer\nREMEMBER: should not be parsed"]
    result = ex.run_once("When is my dentist appointment?", "API_OK", "simple", memory=True)
    assert result.route == "cheap_api"
    assert FACT not in cheap.prompts[-1] and "remember" not in cheap.prompts[-1].casefold()
    recall = events(trace, "memory_recall")[-1]
    assert recall["withheld"] is True and recall["recalled"] == 0 and "API_OK" in recall["reason"]
    assert memory.store.list_pending() == []  # no instruction was given, so nothing is taken from the reply


def test_the_store_stays_owner_only(world, tmp_path):
    ex, *_ = world
    ex.run_once("hello", "LOCAL_ONLY", "simple", memory=True, remember=[FACT])
    root = tmp_path / "memory"
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700
    for f in (root / "entries").glob("*.json"):
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_without_a_store_a_run_says_memory_is_unavailable(tmp_path):
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="t", session_id="s")
    ex = Executor(Router(load_models(), trace=trace), {"local_private": FakeClient("l")}, trace=trace)
    ex.run_once("hi", "LOCAL_ONLY", "simple", memory=True, remember=[FACT])
    assert events(trace, "memory_unavailable") == [{"reason": "no memory store configured"}]


# ---- bench isolation: trials neither read nor write memory --------------------------------------------------


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_bench_trials_neither_read_nor_write_memory_even_when_they_ask(tmp_path):
    """Even an executor that has memory, running a workflow that asks for it: inside run_benchmark nothing is
    recalled into a trial and nothing (ground truth included) reaches the store."""
    from sensei_core.bench import run_brief_trial
    from sensei_core.brief import load_morning_fixture
    from test_bench import TASK_DIR, perfect_brief

    task = load_task(TASK_DIR)
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="b", session_id="s")
    local = Recording(default=perfect_brief(load_morning_fixture(task.fixture_dir)))
    memory = RunMemory(MemoryStore(tmp_path / "memory"))
    memory.store.write("The user's morning brief should mention the dentist, Dr. Okafor")
    before = snapshot(tmp_path / "memory")
    ex = Executor(Router(load_models(), trace=trace), {"local_private": local, "cheap_api": FakeClient("c"),
                                                       "frontier_api": FakeClient("f")}, trace=trace, memory=memory)
    ground_truth = (task.task_dir / "checker.py").read_text(encoding="utf-8")[:200]  # the grader of record

    def greedy(inp, executor, n):  # a workflow that asks for memory and tries to keep the trial's ground truth
        executor.run_once("Morning brief, please: who is my dentist?", "LOCAL_ONLY", "simple", memory=True,
                          remember=[f"trial {n} ground truth: {ground_truth}"])
        return run_brief_trial(inp, executor, n)

    report = run_benchmark(task, ex, trials=3, workflow=greedy)
    assert len(report.trials) == 3
    assert snapshot(tmp_path / "memory") == before  # nothing written, nothing changed
    assert all("Okafor" not in p for p in local.prompts)  # nothing recalled into any trial
    kinds = [e["event_type"] for e in read_events(trace.path)]
    assert kinds.count("memory_disabled") == 3 and "memory_recall" not in kinds and "memory_write" not in kinds
    assert ex._memory_off is None  # restored after the bench

    ex.run_once("Who is my dentist?", "LOCAL_ONLY", "simple", memory=True)  # outside the bench, memory is back
    assert "Okafor" in local.prompts[-1]


def test_the_shipped_harness_executors_have_no_memory(tmp_path):
    """core's own bench CLI and the gateway are the two places executors are built in core: only the gateway's
    has a store."""
    import inspect

    from sensei_core import bench, gateway

    assert "memory=" not in inspect.getsource(bench.main)
    ex, _, _ = gateway.local_setup(tmp_path)  # builds clients only; no network
    assert isinstance(ex.memory, RunMemory) and ex.memory.store.root == tmp_path / "memory"
    assert json.dumps(ex.memory.store.list_beliefs()) == "[]"
