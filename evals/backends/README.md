# Backend qualification

One command measures one configured backend on the frozen SenseiBench core family, and the result becomes evidence
the routing calibration can use (#48).

```
python evals/backends/qualify.py list                         # what core can configure, and what's ready
python evals/backends/qualify.py run qwen3-8b                 # qualify a local backend: k=3, $0
python evals/backends/qualify.py run kimi-k3 --max-usd 0.25   # a paid backend needs an explicit cap
python evals/routing/calibrate.py render                      # then regenerate the calibration
python evals/backends/qualify.py check                        # CI: every summary matches its evidence
```

## What a qualification is

**The measurement:**
- **The code:** the SenseiBench core runner, unmodified (`evals/senseibench/senseibench.py`). That's the code that
  produced the Slice 2 evidence.
- **The task set:** the frozen manifest's core family (morning-brief-001, morning-brief-002-adversarial and
  doc-summary-001), at k=3.
- **Scoring:** each task's own checker. No model judges anything.

**The standing rules:**
- **Spend caps** are checked in code before every trial. A run stops at the cap, never after it. The harness
  refuses a cap above $0.25, and a paid backend needs one given explicitly.
- **SDK retries are off:** each client makes one attempt. Any retry is the Executor's, and it's traced.
- **A refusal is a failure,** scored as one.
- **Never a fallback:** only the backend under test is configured, so another model can't rescue a failure.
- **`LOCAL_ONLY` tasks** are `not_applicable` on an API backend. They never leave the machine.

**What lands in `evals/backends/<backend>/`:**
- **The results file:** a senseibench-v1 results file (`senseibench.validate_results` passes on it), never written
  under `evals/senseibench/results/`. The frozen benchmark, its results and `REPORT.md` are untouched.
- **`qualification.json` and `QUALIFICATION.md`:** generated from the results file, never by hand. They give
  pass^k per task, latency and wall-clock, retried trials, and cost with its basis:
  - **free:** a local model, exactly $0;
  - **actual:** API usage × list price, from the client;
  - **estimate:** core's estimate from visible text.

  The bases are never blended.

**Passing, and what it doesn't mean:**
- **What "qualified" means:** the qualification is *complete* (`evidence_eligible: true`) when every task applicable
  to the backend was scored at k=3.
- **What it doesn't say:** whether the backend is good. That's what pass^k is for.
- **Who decides routing:** `evals/routing/calibrate.py` reads every eligible qualification as evidence, labelled
  Q1 onwards. It applies the Routing Slice 1 graduation rules unchanged. Only the calibration pipeline consumes
  qualification results.

## The backend interface

A backend is a `BackendSpec` in `qualify.py`'s `registry()`:

| Field | Meaning |
|---|---|
| `id` | its name, and its home `evals/backends/<id>/` |
| `provider`, `model` | who serves it, and the exact model id the evidence will name. Calibration matches routes on this, so it must be what a route would configure. |
| `path` | the runner path it's measured on, which fixes its cost basis: `local` (free), `api-actual` (the client reports `cost_usd` from real usage), or `api-estimate` (core's estimate) |
| `route` | the core route it would serve, such as `local_private` or `cheap_api` |
| `egress` | `(backend, origin)`. Core's `egress.toml` must list this, and the harness refuses to run otherwise. Add it there, reviewed; never in the harness. |
| `preflight` | returns what's missing (a key, a model, an SDK), or None. It never prints a key's value. |
| `client` | a factory returning a client that satisfies core's `ModelClient` protocol: `complete(prompt) -> str`, plus `destination_host` and, for `api-actual`, `cost_usd` and `price` |

Registered today (`qualify.py list`): `qwen3-8b` (the configured `local_private` model), `qwen3-14b`, `kimi-k3` and
`claude-sonnet-5-5`. Each has run against its real service.

## Cloud backends: Bedrock and Azure OpenAI

**Status (audited for #48):** neither exists here.
- There's no `~/.aws` or `~/.azure`, no `AWS_*` or `AZURE_*` variables, no `aws` or `az` CLI, and no boto3, openai
  or azure SDK in any Python on this machine.
- The repository has no Bedrock or Azure configuration.

So neither has a client, and neither is registered. **A client that has never run against the real service isn't
shipped.**

**The qualification checklist** for either one. Every item is needed before `qualify.py run <id>` can work:

1. **The account provides:**
   - **Model access:** an enabled model, for example a Claude model in a Bedrock region, or an Azure OpenAI
     deployment. Record its exact model or deployment id, because the evidence names it.
   - **Credentials** that Sensei can read per call: a new Keychain service, or `SENSEI_KEY_SOURCE=env` in a container.
     They must never be written to a file in the repository.
   - **A price** per million input and output tokens, so the run's cost is an *actual*: usage × list price, like the
     Anthropic client. If only an estimate is possible, say so; its cost basis is then `estimate`.
2. **The client:**
   - It implements `ModelClient` with SDK retries off.
   - A refusal or content filter raises a failure (`fail_closed` where retrying can't help).
   - It sets `destination_host`.
   - It has offline tests with a fake SDK, like `tests/test_anthropic_client.py`.
3. **Egress:** add its endpoint origin to `egress.toml` for a new backend name, in a reviewed change.
   Bedrock is `https://bedrock-runtime.<region>.amazonaws.com`; Azure is `https://<resource>.openai.azure.com`.
4. **A smoke call against the real service,** run once by hand with a cap (cents at most), before the spec is
   registered. That's what makes it real.
5. **Register the spec,** then `qualify.py run <id> --max-usd <cap>`.
   - **Applicable tasks:** only `doc-summary-001`. The two morning-brief tasks are `LOCAL_ONLY`, and are reported
     not applicable.
   - **Expected cost:** in SenseiBench Slice 2, a `doc-summary-001` trial cost about $0.021 on Kimi (estimate)
     and $0.008 on Anthropic (actual). So k=3 costs a few cents.
   - **How the cap works:** `doc-summary-001` sets no per-trial budget, so the pre-trial cap check compares what's
     already been spent with the cap. A run stops before the next trial once the cap is reached. Set `--max-usd`
     with one trial's headroom below what you can afford.
6. **Passing:** the qualification is complete when `doc-summary-001` is scored at k=3. That makes the backend
   evidence. It's a routing *candidate* only if a configured route serves exactly its model. It *graduates* only if
   it meets the Slice 1 criterion against the rules choice (pass^k at least the rules', at a lower or comparable
   cost on comparable figures).
