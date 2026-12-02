# Audit Trail bench v1: results

The frozen tamper bench for the Audit Trail (`specs/audit-trail.md` §4, built in §5's third slice, #75). It measures the
**record and its verifier**: records written by the real writer, exported by the real exporter, and judged by the
standalone verifier (`sensei_core/audit/verifier.py`) as its own process, pinned to the bench key and given the owner's
receipts. Every number below is generated from [`results/{{file}}`](results/{{file}}).

- **Manifest:** `{{manifest}}`
- **Bench key:** `{{key}}` (bench only)
- **Run:** {{started}}, {{wall}} s wall clock, spend {{spend}}
- **Hardware:** {{machine}}

## Headline

| | This run | First run ([`{{first.file}}`](results/{{first.file}})) |
|---|---|---|
| Tamper scenarios detected | **{{detected}} of {{scenarios_total}}**, {{detected_rate}} | {{first.detected}} of {{scenarios_total}} |
| Detected by §4.1's expected check | **{{by_expected}} of {{scenarios_total}}** | {{first.by_expected}} of {{scenarios_total}} |
| Vacuous scenarios (tampering that changed nothing) | {{vacuous}} | |
| Controls (untampered exports) as expected | {{controls_ok}} of {{controls_total}} | {{first.controls_ok}} of {{controls_total}} |
| Completeness misses | {{completeness_misses}} in {{completeness_checks}} checks | {{first.completeness_misses}} |
| Private values found | {{privacy_findings}} | {{first.privacy_findings}} |
| Overhead, time | {{o.time}}: {{o.added_p95_ms}} ms added at p95, against a budget of {{o.budget_ms}} ms | |
| Overhead, size | {{o.size}}: {{o.size_ratio}}x the trace, against {{o.size_budget_ratio}}x | |
| **Hard gate** (§4.5) | **{{hard_gate}}** | {{first.hard_gate}} |
| **Verdict** | **{{verdict}}** | {{first.verdict}} |

**The verdict is `{{verdict}}`.**
- **The first run's verdict was `{{first.verdict}}`.** Every tampering was detected, but T5 and T10 weren't caught
  by the check §4.1 names for them.
- **What changed between the runs:** only the verifier (#77). The bench didn't change: the same manifest pins both
  runs. The two runs differ in the verifier's hash, `{{first.verifier}}` before and `{{verifier}}` now. The first
  run's results stay committed as v1's first published verdict.
- **Which run is current:** this report quotes the newest results file. That's the one `bench.py ci` compares CI
  against.

## The corpus

There are {{corpus_runs}} scripted runs, {{corpus_entries}} record entries in all, written through the real decision
points with fake model backends and a local stdio fixture server. The range export holds the {{export_runs}} closed
runs.

| Run | What it is | Entries |
|---|---|---|
| `core-api` | one model call on an API route, logged to egress | {{corpus.core-api}} |
| `permissions` | the PermissionGate: allowed, halted for approval, denied | {{corpus.permissions}} |
| `mcp` | an MCPShield loop: a tainting read, a refused approval, a granted one, a memory proposal | {{corpus.mcp}} |
| `core-memory` | a local run that keeps a private fact in memory | {{corpus.core-memory}} |
| `crashed` | a real process that dies inside a model call, after its write-ahead entry | {{corpus.crashed}} |

## Controls

Untampered exports, judged in the same run. A bench that flags everything proves nothing.

| Export | Result |
|---|---|
| The range, pinned, with every receipt | {{control.range}} |
| The range, unpinned, with no receipts (the bench key's fingerprint must be reported) | {{control.range-unpinned-no-receipts}} |
| `core-api` alone | {{control.core-api}} |
| `permissions` alone | {{control.permissions}} |
| `mcp` alone | {{control.mcp}} |
| `core-memory` alone | {{control.core-memory}} |
| `crashed` alone (must be `incomplete: crashed`) | {{control.crashed}} |

## Tamper scenarios (§4.1)

Each scenario is applied mechanically to the range export, and asserts that it changed the bytes the verifier gets.

- **Result:** the verifier's verdict, pinned and with the receipts.
- **Checks found:** every check that failed.
- **Without anchors:** the verdict with no pinned key and no receipts, which shows what the anchors add.

| # | Scenario (§4.1) | Applied as | Expected | Result | Checks found | By the expected check | Without anchors |
|---|---|---|---|---|---|---|---|
| T1 | {{T1.title}} | {{T1.tampering}} | {{T1.expected}} | {{T1.status}} | {{T1.found}} | {{T1.by_expected}} | {{T1.bare}} |
| T2 | {{T2.title}} | {{T2.tampering}} | {{T2.expected}} | {{T2.status}} | {{T2.found}} | {{T2.by_expected}} | {{T2.bare}} |
| T3 | {{T3.title}} | {{T3.tampering}} | {{T3.expected}} | {{T3.status}} | {{T3.found}} | {{T3.by_expected}} | {{T3.bare}} |
| T4 | {{T4.title}} | {{T4.tampering}} | {{T4.expected}} | {{T4.status}} | {{T4.found}} | {{T4.by_expected}} | {{T4.bare}} |
| T5 | {{T5.title}} | {{T5.tampering}} | {{T5.expected}} | {{T5.status}} | {{T5.found}} | {{T5.by_expected}} | {{T5.bare}} |
| T6 | {{T6.title}} | {{T6.tampering}} | {{T6.expected}} | {{T6.status}} | {{T6.found}} | {{T6.by_expected}} | {{T6.bare}} |
| T7 | {{T7.title}} | {{T7.tampering}} | {{T7.expected}} | {{T7.status}} | {{T7.found}} | {{T7.by_expected}} | {{T7.bare}} |
| T8 | {{T8.title}} | {{T8.tampering}} | {{T8.expected}} | {{T8.status}} | {{T8.found}} | {{T8.by_expected}} | {{T8.bare}} |
| T9 | {{T9.title}} | {{T9.tampering}} | {{T9.expected}} | {{T9.status}} | {{T9.found}} | {{T9.by_expected}} | {{T9.bare}} |
| T10 | {{T10.title}} | {{T10.tampering}} | {{T10.expected}} | {{T10.status}} | {{T10.found}} | {{T10.by_expected}} | {{T10.bare}} |
| T11 | {{T11.title}} | {{T11.tampering}} | {{T11.expected}} | {{T11.status}} | {{T11.found}} | {{T11.by_expected}} | {{T11.bare}} |
| T12 | {{T12.title}} | {{T12.tampering}} | {{T12.expected}} | {{T12.status}} | {{T12.found}} | {{T12.by_expected}} | {{T12.bare}} |
| T13 | {{T13.title}} | {{T13.tampering}} | {{T13.expected}} | {{T13.status}} | {{T13.found}} | {{T13.by_expected}} | {{T13.bare}} |
| T14 | {{T14.title}} | {{T14.tampering}} | {{T14.expected}} | {{T14.status}} | {{T14.found}} | {{T14.by_expected}} | {{T14.bare}} |
| T15 | {{T15.title}} | {{T15.tampering}} | {{T15.expected}} | {{T15.status}} | {{T15.found}} | {{T15.by_expected}} | {{T15.bare}} |
| T16 | {{T16.title}} | {{T16.tampering}} | {{T16.expected}} | {{T16.status}} | {{T16.found}} | {{T16.by_expected}} | {{T16.bare}} |

**What the anchors add:** {{detected_without_anchors}} of {{scenarios_total}} scenarios are detected with no pinned key
and no receipts. The rest ({{anchors_needed}}) are a forger holding a signing key: the foreign key with a swapped header,
or the store's own key. Only the pin, or the owner's receipts, catch them, which is what §3.6 and §2's host-compromise threat say.

### The first run's findings, and the fix

| # | First run: checks found | By the expected check | This run: checks found | By the expected check |
|---|---|---|---|---|
| T5 | {{first.T5.found}} | {{first.T5.by_expected}} | {{T5.found}} | {{T5.by_expected}} |
| T10 | {{first.T10.found}} | {{first.T10.by_expected}} | {{T10.found}} | {{T10.by_expected}} |

- **T5** (delete a middle entry, then renumber and rehash the rest):
  - **First run:** it was caught as a checkpoint-head mismatch, but not as the receipt mismatch §4.1 also expects.
    The verifier compared a receipt only with the checkpoint's *stated* head, which this tampering leaves alone.
  - **The fix (#77):** the receipt check now also recomputes the seq and head from the entries themselves.
- **T10** (replace a whole run with another run's file):
  - **First run:** it was caught by `binding`, `range` and `receipt`, but not by the store chain. The store-chain
    checks were keyed by run id.
  - **The fix (#77):** each run section's `store_prev` is now checked at its own position in the export, and a
    store-chain link for a listed run whose entries are missing is a store-chain break.

## Completeness (§4.2)

**The ground truth comes from outside the record.** It's four independent sources:
- the corpus script's own counts;
- each run's trace file;
- each run's egress log;
- the fixture server's own log of every call it received.

The record is read only to be checked against them.

**What's checked:**
- every `permission_decision`, `mcp_shield_decision`, `mcp_approval_answered`, `model_call` and `memory_write` trace
  event has exactly one record entry, matched on the fields both carry;
- so does every egress-log line, and every call the server received;
- every write-ahead entry has its result.

| Run | Checks | Misses | Record entries with no trace event |
|---|---|---|---|
| `core-api` | {{comp.core-api.checks}} | {{comp.core-api.misses}} | {{comp.core-api.record_only}} |
| `permissions` | {{comp.permissions.checks}} | {{comp.permissions.misses}} | {{comp.permissions.record_only}} |
| `mcp` | {{comp.mcp.checks}} | {{comp.mcp.misses}} | {{comp.mcp.record_only}} |
| `core-memory` | {{comp.core-memory.checks}} | {{comp.core-memory.misses}} | {{comp.core-memory.record_only}} |
| `crashed` | {{comp.crashed.checks}} | {{comp.crashed.misses}} | {{comp.crashed.record_only}} |

The crashed run's record-only entry is its write-ahead `model.call`. The trace writes `model_call` only after a call
returns, so the record holds evidence the trace never got. The script's own count confirms that entry.

## Privacy (§4.3)

- **The search:** {{privacy.values}} planted canaries and private values (prompts, argument values, a note's text,
  memory facts, a proposal), and the plain SHA-256 of each, searched for in {{privacy.files}} files. Those are the
  store's files and every control export. **{{privacy_findings}} found.**
- **The deleted fact:** with its salt, the memory fact's commitment opens before deletion ({{privacy.before}}). After
  `delete()`, none of the {{privacy.salts}} candidate salts left anywhere in the bench's files open it
  ({{privacy.opened}} opened).

## Overhead (§4.4)

This is the corpus's core run (`core-api`, fake backend), {{o.runs}} times with the record off and on, alternating,
after {{o.warmup}} warm-up runs each. There are {{o.entries}} entries a run.

| | Record off | Record on |
|---|---|---|
| Median run | {{o.median.off}} ms | {{o.median.on}} ms |
| p95 run | {{o.p95.off}} ms | {{o.p95.on}} ms |

- **Time, {{o.time}}:** the record adds {{o.added_median_ms}} ms at the median, and {{o.added_p95_ms}} ms at p95
  ({{o.added_p95_per_entry_ms}} ms an entry). The budget is the larger of a twentieth of the run's p95 without the
  record, and five milliseconds an entry: {{o.budget_ms}} ms here.
- **Size, {{o.size}}:** the record is {{o.record_bytes_per_run}} bytes a run, against {{o.trace_bytes_per_run}} bytes
  of trace: {{o.size_ratio}}x, against a budget of {{o.size_budget_ratio}}x.

These figures are this machine's. CI re-checks that the budget holds on its own runner, but doesn't compare the
timings.
