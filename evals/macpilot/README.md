# MacPilot benchmark

MacPilot's own evaluation home. The task list ([`tasks.md`](tasks.md)) and the design
([`benchmark-design.md`](benchmark-design.md)) are frozen inputs to senseibench-v1, and they're unchanged here.

**Status (Slice 2, #36):** five of the 20 tasks are scorable: MP-01, MP-05, MP-08, MP-09 and MP-13.
- **Why these five:** they are the design's "v1 must-run five" (§6) minus MP-17, which needs a test Gmail account,
  plus MP-08, the approval-denied path on MP-05's own form. That gives one task each from patterns 1–4, plus the
  gate's denial path.
- **Excluded:** MP-17 to MP-20, which need test Gmail and Calendar accounts.
- **Fixturable but not built yet:** the other eleven (MP-02–04, 06–07, 10–12, 14–16).

## Layout

- **`tasks/<id>/`**, one task package each:
  - `task.json`: the instruction, the fixture config, the budget and the approval policy;
  - `README.md`: the rubric and known limits;
  - `checker.py` and `expected.json`;
  - `data/`: the single source of facts, never served;
  - `site/`: the fixture pages, generated from `data/`.
- **`build_sites.py`:** regenerates every `site/` from its `data/`. With `--check` (run in CI), it fails if a page has
  drifted from its data.
- **`checklib.py`:** shared helpers for the checkers. The checker contract is
  `python checker.py <out_dir> --state <state_dir> [--json]`.
- **`bench.py`:** the harness. A trial gets a fresh sandbox, browser profile and fixture server, then the agent runs,
  then the checker grades in its own process, and a failed trial gets one failure class (design §2).
- **`results/`:** MacPilot's results files, plus the audit logs and outputs of failed trials (`results/artifacts/`).
- **The denial-guard ablation pair (#40):**
  - `macpilot-v1-subset-qwen-k3-20261130.json`: guard off, MacPilot Slice 2's baseline;
  - `macpilot-v1-subset-guard-on-qwen-k3-20261130.json`: guard on.

  Same tasks, planner and fixtures. The guard-on file names its pair, and its failed trials' artifacts are under
  `results/artifacts/guard-on/`.
- **`recordings/`:** real recorded runs with the verifier's verdict on screen (#38), made by `record.py`.
  [The index](recordings/README.md) gives each run's verdict. Each is one run, never a replacement for the k=3
  results.

## Running

```
python evals/macpilot/bench.py run --tasks mp-01,mp-05,mp-08,mp-09,mp-13 --k 3 --backend qwen --model qwen3:14b
```

This needs `packages/core` and `packages/macpilot` installed, Playwright's Chromium, and Ollama with the model pulled.
The live runs are local only. CI runs the component tests, plus deterministic end-to-end trials that use a scripted
fake planner (`packages/macpilot/tests`).
