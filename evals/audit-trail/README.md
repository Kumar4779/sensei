# Audit Trail bench v1

The frozen tamper bench for the Audit Trail (`specs/audit-trail.md` §4, built in §5's third slice, #75). It measures
the **record and its verifier**, not the components that write to it, and it changes neither. The numbers are in
[REPORT.md](REPORT.md), generated from the committed file in [`results/`](results/).

**Status: v1 frozen.** [`v1/manifest.json`](v1/manifest.json) pins:
- the SHA-256 of every source the bench is built from: the corpus, the scenarios, the bench keys, the fixture server,
  the crash script and the harness;
- the bench key's fingerprint.

A test pins the manifest's own hash, so changing anything means a new bench version, not an edit.

## What's in it

- **[`v1/corpus.json`](v1/corpus.json):** the scripted runs and their ground truth.
  - The runs: a core run on an API route, PermissionGate decisions, an MCPShield loop (a tainting read, a refused
    approval, a granted one, a memory proposal), a run that keeps a memory fact, and a run that crashes.
  - The planted canaries.
  - §4.2's completeness rules.
- **[`v1/scenarios.json`](v1/scenarios.json):** T1–T16, with §4.1's scenario and expected result verbatim, the
  mechanical operation, and the verifier checks that count as the expected result.
- **[`v1/bench-keys.json`](v1/bench-keys.json):** the bench-only Ed25519 keys. The store key signs the corpus. The
  foreign key is T3's and T15's. Each seed is the SHA-256 of its label: they sign nothing real.
- **[`v1/notes_server.py`](v1/notes_server.py):** the fixture MCP server (stdio). It logs every call it receives,
  which is the bench's own ground truth for MCP calls.
- **[`v1/crash_run.py`](v1/crash_run.py):** a real process that dies inside a model call, after the write-ahead.
- **[`bench.py`](bench.py):** the harness: the corpus, the controls, the tampering, judging, completeness, privacy,
  overhead, the hard gate and the CI check.
- **[`report.py`](report.py) and [`report.template.md`](report.template.md):** REPORT.md, every number a
  placeholder filled from the results file.

## How it judges

- **The verifier runs as its own process:** `python -I sensei_core/audit/verifier.py EXPORT --json`, pinned to the
  bench key and given the owner's receipts.
- **Scoring:** a scenario is detected when the verdict is `INVALID`. It's detected by the expected check when
  §4.1's expected checks are among the reported failures (and, for T6, the run's state is `unclosed: truncated`).
- **Without anchors:** every scenario is judged again with no pin and no receipts. That's published as what the
  anchors add.
- **The hard gate** (§4.5) is broken by any undetected scenario, any control export that isn't as expected, any
  completeness miss, or any private value found.
- **The verdict** also needs every scenario detected by its expected check, no vacuous scenario, and the overhead
  within budget.

## Running it

```
python evals/audit-trail/bench.py verify      # the frozen sources and key still match the manifest
python evals/audit-trail/bench.py run         # writes results/audit-trail-v1-<date>.json (local, $0, seconds)
python evals/audit-trail/bench.py ci          # what CI runs: the bench again, against the committed results
python evals/audit-trail/report.py render     # REPORT.md from the template and the results file
python evals/audit-trail/report.py check      # what CI runs: REPORT.md is current, and quotes no bare number
```

- **What CI checks:** CI re-runs the whole bench and fails if the hard gate breaks, or if any outcome differs from
  the committed results. The outcomes are every scenario's verdict and checks, every control, every completeness
  count, the privacy findings, and whether the overhead budget held. Timings aren't compared.
- **The tests** (`python -m pytest -q` here) cover:
  - the frozen definition;
  - that T1–T16 are the spec's verbatim;
  - that every scenario changes what it judges;
  - that the bench can fail: a verifier that passes everything breaks the hard gate, one that flags everything
    fails the controls, and a missing record entry or a planted canary is caught.
