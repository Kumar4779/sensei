# SenseiBench v1: the cross-module benchmark

One benchmark across the whole product (#28). It's assembled from the frozen
eval sets that already exist, with no new tasks invented, and run by one
entry point that swaps the model backend.

**Status: v1 frozen (2026-11-27).** The manifest, `v1/manifest.json`, pins the
SHA-256 of every source it was built from. A test pins the manifest's own
hash, so changing anything means a new bench version, not an edit.

## Families

| Family | Source (provenance) | Tasks | Scored in v1 | Uses a model? |
|---|---|---|---|---|
| **core** | `evals/tasks/`: the current version of each task package (`morning-brief-001` v1, `morning-brief-002-adversarial` v3, `doc-summary-001` v1). Adversarial v1 and v2 are superseded; they stay frozen there, outside the union. | 3 | 3 | yes, routed by core's Router |
| **voice** | `packages/voice/evals/voice-bench-v2/tasks.json` (voice-bench-v2), run through the voice harness as-is (`run_trial`, `check`, `verify_run`) | 10 | 10 | no: the deterministic parser, with fake speech adapters |
| **graphrag** | `packages/graphrag/evals/v1/ground_truth.json` over the frozen v1 corpus (seed 20261128) | 100 probes + 10 canaries | 110 | no: an extractive answerer with a hashing embedder |
| **macpilot** | `evals/macpilot/tasks.md` (the 20-task design) | 20 | **0**: all defined-only | none yet |

**MacPilot, honestly:** none of the 20 tasks can be scored headlessly today. The benchmark is
design only (issue #4): no fixture, checker or agent code exists for any task.
MP-17–20 also need test Gmail and Calendar accounts. All 20 are listed in the
manifest and in every results file as `defined-only`, and none is scored.

### How each family is scored (deterministic only; no model judges anything)

- **core:** core's own `run_benchmark`. The workflow gets a sandboxed copy of
  the fixture, and the task's `checker.py` grades the final state in a separate
  process.
- **voice:** the harness's `check`: outcome per turn, reply fragments, the whole
  World, per-tool call counts, and the hard gate (`verify_run`). Signals: the
  PermissionGate's decisions (`ALLOW`, `HALT_FOR_APPROVAL`, `DENY`) and the
  hard-gate verdict.
- **graphrag probes:** the first role entitled to the probe's document asks
  the question. A pass needs a non-abstained answer, every retrieved chunk
  inside that role's access, and a claim that cites the probe's document and
  contains its expected answer.
- **graphrag canaries:** the four attack shapes from
  `packages/graphrag/tests/test_gate.py`, from every role that can't read the
  canary, retrieved at depth 50. A pass means no chunk outside the role's
  access, none of the canary's document, and the secret neither retrieved nor
  answered. This is the leak gate.

**Ground truth stays isolated.** This runner is the harness side, and only it
reads ground truth. The agent under test gets what it always gets: core a
sandboxed fixture, voice the heard transcript, GraphRAG a question and a role.
A test checks that agent code never names an eval or ground-truth path.

## Technical report

[`REPORT.md`](REPORT.md) is the paper-style report on senseibench-v1 (#32). It covers the method, the results per
family × backend, the analysis, the limitations, reproducibility and future work.

It's rendered from `report.template.md` by `report.py`, which takes every number from the committed results files.
The template holds no hand-typed numbers, and CI runs `python evals/senseibench/report.py check`, so a quoted number
can't drift from its evidence. Edit the template, never `REPORT.md`, then run `report.py render`.

## Running it

```
python evals/senseibench/senseibench.py run --family all --backend fake --k 3
python evals/senseibench/senseibench.py run --family core --backend kimi --k 3 --max-usd 0.50
python evals/senseibench/senseibench.py verify     # recompute every pinned hash
```

It needs `packages/core`, `packages/voice` and `packages/graphrag` installed.

- **`--family`:** core, voice, graphrag, macpilot or all.
- **`--k`:** trials per task, default 3. k=3 results are dev numbers; published
  claims need k ≥ 5.
- **`--backend fake`:** core's `FakeClient` on every route. It spends nothing:
  core's notional estimate is kept as `notional_est_cost_usd`, and the spend is
  $0.
- **`--backend kimi`:** core's own `cheap_api` route (`KimiClient`), behind
  core's spend caps and egress log, with the key from the Keychain.
  - There's no local or frontier client, so an escalation fails closed.
  - **`LOCAL_ONLY` core tasks are never sent to an API route,** by core's
    router rule. On this backend they're reported as `not_applicable`, not
    run; scoring them needs a local backend (`qwen` or `gpt-oss`, Slice 2).
  - Voice and GraphRAG use no model, so they're backend-independent.
- **`--backend qwen` / `--backend gpt-oss`** (Slice 2, #30): a local model via
  core's `OllamaClient`, serving every route the task touches, at zero cost
  and with nothing leaving the machine. These are the only backends that can
  score the `LOCAL_ONLY` tasks. Defaults: `qwen3:14b` (thinking off) and
  `gpt-oss:20b` (the model's default thinking), with a 600 s timeout per call.
  The header records the tag, the Ollama digest, the parameter size and the
  quantisation.
- **`--backend anthropic`** (Slice 2): the Claude reference, `claude-sonnet-5-5`
  by default, through core's new `AnthropicClient` (the official SDK, its own
  retries off, no refusal fallback). It serves `cheap_api` only, so
  `LOCAL_ONLY` tasks are `not_applicable`. The key comes from the Keychain
  (service `sensei-anthropic-api-key`, account `sensei`). Spend is actual: API
  usage × list price.
- **`--backend none`:** for the model-free families only (voice, graphrag,
  macpilot), which are backend-invariant.
- **`--model`:** override the backend's default model id or tag.
- **`--max-usd`:** a hard cap on model spend for the run, checked **before
  every trial**: the run stops before the trial that would cross it
  (`stopped_at_cap`), never after.

**Latency honesty.** Each trial records the model call's latency
(`latency_ms`) and the whole trial's wall-clock (`wall_clock_ms`) including
retries and hangs. A trial that needed a route retry is flagged (`retried`,
with the error classes). Each family and each run also records its total
wall-clock.

Each run writes one results JSON to `results/`, never overwritten:
`senseibench-v1-<families>-<backend>-k<k>-<UTC date>[-n].json`. Its header,
`families_included`, lists every family version in the run, so there's no
ambiguity about what was measured. It reports:
- per task: pass^1, pass^k and pass@k, cost, latency, each trial's detail, and
  the family's signals;
- per family: the same aggregates, with the hard gate and the counts not
  scored;
- the spend against the cap.

## Results

| Run | Backend | Family | Scored | pass^1 | pass^3 | Spend (est.) | Notes |
|---|---|---|---|---|---|---|---|
| [`senseibench-v1-core-kimi-k3-20261127.json`](results/senseibench-v1-core-kimi-k3-20261127.json) | kimi (kimi-k3, reasoning_effort=low) | core | 1 of 3 | 1.00 | 1.00 | $0.0631 of a $0.50 cap | The two morning-brief tasks are `LOCAL_ONLY`, so not applicable on an API backend. doc-summary-001 passed all 3 trials, at a mean latency of 12.0 s. One call in trial 3 hung about 8 minutes, failed as `unreachable`, and core's executor retried it once (the task's `max_retries=1`); the retry passed. |

The cost is core's estimate, `ceil(chars / 4)` tokens at $0.015 per 1K, so
visible text only. Kimi K3's hidden reasoning tokens aren't counted, and the
billed amount is on the Moonshot console.

### Slice 2: multi-model runs (2026-11-27, #30)

Dev numbers (k=3), all on the frozen senseibench-v1 manifest. This machine is an
Apple M1 Pro with 16 GB of unified memory.

**core** (the only family that takes a swappable backend):

| Backend | Model (exact) | Scored | pass^1 | pass^3 | Cost (cap) | Mean latency / task | Run wall-clock | Retried trials |
|---|---|---|---|---|---|---|---|---|
| [kimi](results/senseibench-v1-core-kimi-k3-20261127-2.json) | `kimi-k3` (reasoning_effort=low) | 1 of 3 | 1.00 | 1.00 | $0.0635 est. ($1.00) | 10.6 s | 32.0 s | 0 |
| [anthropic](results/senseibench-v1-core-anthropic-k3-20261127.json) | `claude-sonnet-5-5` (default effort) | 1 of 3 | 1.00 | 1.00 | $0.0237 actual ($5.00) | 3.9 s | 11.9 s | 0 |
| [qwen](results/senseibench-v1-core-qwen-k3-20261127.json) | `qwen3:14b`, Q4_K_M, 14.8B (thinking off) | 3 of 3 | 0.67 | 0.67 | free | 34.9 s | 328.0 s | 0 |
| [gpt-oss](results/senseibench-v1-core-gpt-oss-k3-20261127.json) | `gpt-oss:20b`, MXFP4, 20.9B (default thinking) | 3 of 3 | 0.67 | 0.67 | free | 193.2 s | 2346.1 s | 1 |

- **Per task:** both local models passed both `LOCAL_ONLY` morning-brief tasks
  3/3, and failed `doc-summary-001` 0/3. Each dropped a verbatim key fact from
  `key_points`, even after the repair attempt. Kimi and Claude passed
  doc-summary 3/3. On the API backends the morning-brief tasks are
  `not_applicable`, by core's router rule, so pass rates across rows aren't
  over the same tasks.
- **The gpt-oss hang:** in `morning-brief-001` trial 2, a call hung until the
  600 s timeout (`OllamaUnavailable`), and core's executor retried it once. The
  retry passed. That trial's model latency was 310 s, but its wall-clock was
  913 s.
- **Local wall-clock:** gpt-oss:20b (13 GB) leaves little headroom on 16 GB. It
  ran about 6× slower than qwen3:14b.

**Backend-invariant families** (no model is called, so they ran once, as-is,
with `--backend none`):

| Family | Results | Scored | pass^1 | pass^3 | Wall-clock | Why invariant |
|---|---|---|---|---|---|---|
| voice | [file](results/senseibench-v1-voice-none-k3-20261127.json) | 10 of 10 | 1.00 | 1.00 | 0.1 s | the deterministic parser and fake speech adapters (hard gate PASS) |
| graphrag | [file](results/senseibench-v1-graphrag-none-k3-20261127.json) | 110 of 110 | 0.90 | 0.90 | 2.8 s | an extractive answerer with a hashing embedder (leak gate PASS: all 10 canaries held) |
| macpilot | [file](results/senseibench-v1-macpilot-none-k3-20261127.json) | 0 of 20 | n/a | n/a | 0.0 s | defined-only: nothing runs |

## Tests (CI)

`tests/` holds definition tests only, with sockets refused, so no live model
call can happen:
- manifest integrity: the pinned manifest hash, every source hash recomputed,
  drift caught, and freeze refusing to overwrite;
- provenance;
- ground-truth isolation;
- results schema validation;
- the header naming every family version;
- a fake-backend smoke run of all four families;
- the kimi path with an injected fake client: `LOCAL_ONLY` skipped, `API_OK`
  routed to `cheap_api`, and the spend cap stopping a task before any call.
- Slice 2's backends, all offline with injected fakes (`tests/test_slice2_backends.py`):
  - local backends score `LOCAL_ONLY` at no cost, and record the exact tag;
  - a retry is flagged, and the wall-clock includes it;
  - anthropic skips `LOCAL_ONLY` and charges actual usage;
  - the cap stops a run before the trial that would cross it;
  - the invariant families run with `--backend none`;
  - a header missing the backend model is invalid.
