# The Audit Trail — tamper-evident, verifiable records of agent actions
## Spec: inventory, threat model, architecture, eval design and v1 build plan (design only, no code)

Status: SPEC (#68), D1–D9 approved as recommended. Built: #70 covers §5 slice 1, the signing, checkpoints and
receipts of slice 2, and slice 4's core and MCPShield wiring. #73 covers the rest of slice 2: the export and the
standalone verifier. #75 is slice 3: the tamper bench, frozen and published (`evals/audit-trail/REPORT.md`). #77 fixes
the verifier for its first run's two findings (T5, T10); the bench's current run passes. Still to
come: MacPilot (slice 5).
Done bar: the repository's standard. Every guarantee is enforced in code and tested. Every limit is stated here, not
discovered later. The bench that measures it is frozen, scored deterministically, and published with its failures.

**Why a record at all.** Sensei acts with real permissions: it calls tools, sends data to model APIs, writes memory,
spends money, and drives a browser. An agent that acts on someone's behalf owes them an account of what it did. That
account is only worth something if the agent can't rewrite it. Sensei already writes plenty down: traces, ledgers,
audit logs. But every one of those files can be edited by the same user, and so by any code running as that user,
and none of them can show that it wasn't.

**The Audit Trail is a separate, append-only record of every consequential action, built for three things:**
- **Tamper evidence:** an edit, deletion, reorder or truncation is detectable.
- **Completeness:** every decision point that acted has its entry.
- **Independent verification:** anyone holding an export can check it offline, from the export alone, without
  Sensei, its code or its keys.

It records **what was decided and done**, as identifiers and digests, **never the private content** itself. That's
the standing trace rule: ids and hashes, not fact text.

**What it doesn't change:** it doesn't replace the trace. The trace stays Sensei's debug and replay stream. The record
is the account a third party can check.

---

## 1. Inventory: what exists today

The design starts from what Sensei already writes. Paths are under `<SENSEI_HOME>` (default `~/.sensei`) unless
noted.

| Record | Where | What it records | What it omits |
|---|---|---|---|
| **Run trace** (`trace.py`, Principle 4) | `traces/<component>.jsonl`, e.g. `traces/gateway.jsonl`, `traces/bench.jsonl`. Owner-only (0700/0600, Slice 33) | One JSON line per event: timestamp, the writer's `run_id` and `session_id`, `event_type`, payload, cost. Payloads include permission decisions (`permission_decision`: tool, class, outcome, reason), model calls (route, model, latency, prompt size and SHA-256, estimated cost), run open and close, budget and spend-cap halts, memory recall and writes (ids, counts, sizes), and every MCPShield decision (`mcp_shield_decision`, `mcp_tool_result`, approvals, taint, withholding). Secret shapes are redacted at write time | Sequence numbers, chaining, or signatures: a deleted or edited line leaves no trace. One file holds many runs. The record's `run_id` is the **writer's** (the gateway writes `run_id="gateway"` for everything); the Executor's own run id appears only in `run_opened` payloads. Timestamps are the local wall clock |
| **Run records** (`runs.py`, Slice 31) | `runs/<run_id>.json` | Per Executor run: identity, workflow, each model-call step (route, model, prompt SHA-256, estimated cost, outcome), verifier checks, final status | They're **rewritten atomically** after every change, so the file is a current state, not a history. No link to the trace's lines |
| **Cost ledger and spend caps** (`ledger.py`, Slice 29) | Derived: read from the trace | Estimated spend per route and per UTC day, summed from `model_call` events. The Executor checks its daily and monthly caps **against the trace** ("spend caps need a trace: it is the cost ledger they are checked against") | Its own store. Edit the trace's `model_call` lines, and both the recorded spend and the caps' enforcement change |
| **Egress log** (`egress.py`, Slice 23, #42, #64) | `egress.jsonl`, owner-only | Each API call leaving the machine (route, model, host, sizes, prompt SHA-256). Each policy decision (`blocked`, `unlisted_log_only`). Each HTTP exchange of an MCP server: origin, method, status, sizes, body SHA-256 | A run id: lines can't be tied to the run that caused them. Chaining. Allowed loopback model calls (Ollama) aren't logged |
| **MCPShield registry audit** (`mcp_shield/registry.py`, D3) | `mcp/audit.jsonl`, beside `mcp/registry.json`, owner-only | Every registry change and shield decision: server pinned, tool discovered, changed, approved, revoked, policy set, graduated, and every decision the shield traces | A run id on registry events. Chaining. The registry itself is a mutable JSON file |
| **MacPilot audit log** (`macpilot/audit.py`) | `<out>/audit.jsonl`, a per-run directory the caller chooses | One line per browser step: action, coordinates and pixels, viewport, stop condition, screenshot paths, outcome; for Slice 2 steps, the tool, gate decision and approval. It refuses page text, typed input and file content | Owner-only modes (it opens with the default umask). Chaining. Any link to core's trace |
| **Demo permission ledger** (`sensei_demo/ledger.py`) | In memory, streamed to the page. The trace file underneath | The session's trace records, in write order, each with a readable step: proposed, echoed, approved or denied, executed, verified | Persistence beyond the trace. It's a view of the trace, not a second record |
| **Memory provenance** (`memory.py`, Slices 6 and 21) | `memory/entries/<id>.json`, `<id>.history.jsonl`, `memory/changelog.jsonl` | Each entry's source (`user` or `tool_content`), origin (for example `mcp:<server>/<tool>; run: …; call: …`), category, status and timestamps. The changelog has one line per mutation (add, propose, confirm, update, rollback, delete), without fact text | Chaining. By design, `delete()` removes every copy of the fact, so that "after delete, no file under the root contains it". The changelog keeps the deletion's line, not the fact |
| **Guardrail manifests** (`manifests.py`, Slice 24) | `tools.toml`, `models.toml`, `egress.toml`, in the package | Pinned by SHA-256 at startup. A change refuses the run, and the trace records `manifests_loaded` and `manifest_tamper_detected` | Records of actions: this is integrity for configuration, the nearest thing to tamper evidence Sensei has today |
| **Replay** (`replay.py`, Slice 31) | A tool, not a store | Re-derives every recorded decision from a trace's own inputs, and reports the first divergence | Authenticity: it checks that a trace is internally consistent, not that it is the trace that was written |

**The finding: today's records can't prove what they say.**
- **They're all writable by the user:** every one is a plain file that the same user, and so any process running as
  that user, can edit or truncate. That includes every stdio MCP server, which is local code execution (MCPShield
  D5).
- **Nothing shows a change:** there are no sequence numbers, no chaining, no signatures, and no receipt kept
  anywhere else. A deleted approval, an edited outcome, or a run spliced in from another file is indistinguishable
  from the real history.
- **Two consequences go beyond forensics:**
  - **Spend:** the spend caps read the trace as their ledger, so editing the trace changes what the caps enforce, as
    well as the history.
  - **Linking:** the egress log and the registry audit carry no run id, so even an honest record can't tie an
    outbound exchange or a registry change to the run that caused it.

**Facts that constrain the design:**
- **Plain digests of content are guessable.** The trace and egress log record plain SHA-256 digests of prompts and
  request bodies. A plain digest of low-entropy content (a PIN, a yes/no, a short fact) can be confirmed by guessing.
  And memory promises that a deleted fact leaves no copy behind. A record that kept a plain digest of a fact would
  break that promise, for anyone who guesses. §3.4 is the answer.
- **Trace files aren't per run.** A trace file mixes runs, and its `run_id` is the writer's, not the run's. So the
  record can't simply chain the trace file: it keeps its own chain per run (§3.1).
- **Run records are rewritten in place,** and stay that way: they're crash-recovery state, and the record is
  separate from them.
- **Same-user code can write any file**, including a stdio MCP server's. So tamper evidence can't rest on the files
  alone. It rests on a run's final head leaving the record's own store, in a **receipt** (§3.3).

---

## 2. Threat model

Threats continue DESIGN.md's numbering (Threats 1–8) and MCPShield's (9–16).

**The threat actors are:**
- the model (a planner proposing actions);
- a compromised or malicious tool server, which for stdio means code running as the user;
- a local process running as the user;
- a party handling an export after it leaves Sensei.

**Out of scope:** an attacker with root, or with the user's unlocked Keychain and a debugger on the running process.
Their limit is stated with Threat 25.

### Threat 17 — Rewriting or deleting history

Attacker: a tool server running as the user, or any local process running as the user. The model has no tool that
touches the record.
Vector: edit an entry's outcome, or delete an entry, in place on disk.

Example: after an irreversible `send_email` is approved and runs, a stdio server rewrites the entry's outcome to
`deny`, so the record shows the email was refused.

**Answer:**
- **The chain:** every entry carries the SHA-256 of the previous entry's canonical bytes. An edit or deletion
  changes a hash, so the chain breaks at that entry (§3.3), and the verifier fails at the first broken link.
- **Rebuilding the chain** from the edit onward requires a new run head. Each run's head is in a **signed
  checkpoint** and a **receipt** that left the store (§3.3). The rebuilt chain won't match them.

### Threat 18 — Truncation

Attacker: as Threat 17.
Vector: cut the record after a given entry, removing the end of a run (the approval, the outbound call). A truncated
chain is still a valid prefix.

**Answer:**
- **A run's chain ends in a checkpoint:** a signed statement of its final sequence number and head hash, written at
  run close and returned as the run's receipt.
- **The verifier reports a run with no closing checkpoint as `unclosed`,** never as valid.
- **With a receipt, any shorter chain fails.**
- **Crashed runs:** the run record (`runs.py`) marks a run that died (`in_progress`, written by another process). The
  verifier reports an `unclosed` run as `incomplete: crashed` only when the receipt-less run's last entry is a
  write-ahead entry whose action has no result (§3.2), and as `truncated` otherwise.

### Threat 19 — Selective omission of a single decision

Attacker: a compromised writer path, or the model steering execution around a decision point.
Vector: an action happens, but its decision is never written. This isn't a deletion afterward: it's an entry that
never existed.

**Answer:**
- **Write-ahead:** at every decision point, the decision entry is appended **before** the action proceeds, and the
  action's result entry is appended after it. If the append fails, the action doesn't proceed: **no record, no
  action** (§3.8).
- **Every result names its decision:** a result entry carries its decision entry's sequence number. A result with no
  matching decision, or a decision with neither a result nor a refusal, is an inconsistency the verifier reports.
- **Cross-checks:** the tamper bench (§4) checks completeness against the trace. Every `permission_decision`,
  `mcp_shield_decision` and `model_call` in a run's trace must have its record entry.

**Limit:** if the writer itself is replaced (Threat 25), omission can't be detected. The record proves what was
written, and that nothing written was changed.

### Threat 20 — Splicing entries from another run

Attacker: as Threat 17.
Vector: take a validly chained run segment, perhaps one where `send_email` was denied, and splice it into another
run's record, or present it as that run.

**Answer:**
- **Every entry binds its run:** it carries its run id and the run's genesis hash. The genesis is the run's first
  entry: run id, the record store's id, the previous run's head in the store-level chain, and the signing key's
  fingerprint.
- **A spliced entry fails:** it carries the wrong run id or genesis, and its hash doesn't link to its neighbour.
- **Whole runs are chained too:** the store-level chain links each run's genesis to the previous run's head. So a
  whole run removed from, inserted into or reordered in the store is detected as well.

### Threat 21 — An operator later disputing what was approved

Attacker: anyone, honest or not, later claiming "I never approved that" or "I approved something different".
Vector: approvals today are trace lines (`mcp_approval_answered`: tool and `granted`) with no binding to what was
shown.

**Answer:**
- **The request is recorded:** an approval entry records a digest of the exact request the approver was shown. That
  covers the tool, the definition digest, the argument names, the reasons, and the commitments to the argument
  values (§3.4).
- **The answer is recorded too:** the approver's answer, and the **channel** it came through: the CLI, the
  gateway's authenticated principal (a scoped token id or OIDC subject, #50), or an injected approver in tests.
- **It's bound to the action:** the approval is chained between the request and the action, so the action
  provably followed that answer to that request.

**Limit:** on a single-user machine, the record proves which channel approved, and what it approved. It doesn't
prove which person was at the keyboard. Only per-person credentials can (multi-user, out of scope, §5).

### Threat 22 — Clock manipulation

Attacker: a local process, or the host's own clock drift.
Vector: change the wall clock to make an action appear earlier or later (inside a spend day, before a revocation).

**Answer:**
- **Order is the chain's, not the clock's.** Each entry records the wall-clock time (UTC), a per-process monotonic
  reading, and its sequence number.
- **The verifier checks consistency:** monotonic readings within a process never decrease, and wall-clock time never
  goes backwards by more than a stated tolerance (§3.6). Each violation is reported.
- **Spend days:** the record's spend entries carry the UTC day the cap logic used, so a disputed day can be checked
  against the chain's order.

**Limit:** without an external time source, absolute time is the host's claim. External timestamping is out of scope
for v1 (§5).

### Threat 23 — The export altered after it leaves Sensei

Attacker: a party handling an export: a reviewer, a recipient, an intermediary.
Vector: edit the export file before verification.

**Answer:** the export is self-contained: it holds every entry, every checkpoint signature and the public key
(§3.5). Any change breaks a hash or a signature. The verifier needs nothing else, but compares the key's fingerprint
with one the verifier is given, out of band.

### Threat 24 — The record as an exfiltration target

Attacker: anyone who obtains a record or an export.
Vector: read private content out of the record, or confirm a guess against a digest.

**Answer:**
- **No content:** the record holds identifiers, sizes, outcomes and **salted commitments**, never content.
- **Salts are destroyed with the content:** a commitment's salt is stored beside its content, and destroyed with it
  (§3.4). After a memory fact is deleted, its commitment can't be tested against any guess, by anyone.
- **Redaction:** the trace's secret-shape redaction runs over every record payload too.

### Threat 25 — Host compromise

Attacker: root, or code running as the user with the user's unlocked Keychain and the ability to drive the running
process.
Vector: replace the writer, or sign a fabricated chain.

**Answer and limit:** this bounds every guarantee above.
- **What such an attacker can do:** write a fully consistent, correctly signed false history for any run whose
  receipt hasn't left the host.
- **What the record still guarantees:**
  - a run whose receipt was kept elsewhere can't be rewritten without the mismatch showing;
  - an attacker who has the files, but not the key, can't produce a valid chain.
- **Hardware-backed keys** (Secure Enclave) and keys outside the host are later work, named in §5.

### Threat 26 — An action taken entirely off the record

Attacker: any code path that acts without passing through a decision point: a tool server acting on its own, a
process Sensei didn't start.
Vector: the action never reaches Sensei.

**Limit:** a record can only prove what passed through the code that writes it. Here's what's covered:
- **MCP tool servers:** a stdio server's own network reach is unverified (MCPShield §3.6). What it does by itself
  is off the record by construction.
- **Sensei's own connections:** these are what the record covers. A connection Sensei's own process makes to an
  unlisted destination is refused before sending (#42), and that refusal is recorded.

The record's claim is precise: **every consequential action that Sensei's decision points allowed or refused is
recorded, and the record is unaltered.** It doesn't claim that nothing else happened.

---

## 3. Architecture

```
decision points (PermissionGate · MCPShield · EgressGuard · MemoryStore/Custodian · Executor spend)
      │ write-ahead entry  ──►  ┌──────────── Audit Trail writer ────────────┐
      │ result entry       ──►  │ canonical JSON → seq, prev hash, run bind │
      ▼                         │ commitments (salted), redaction           │
   the action                   │ append-only file per run, store chain     │
                                │ checkpoint at run close: sign(head)       │──► receipt (run id, seq, head)
                                └────────────────────────────────────────────┘      returned to the caller
                                              │ export (self-contained)
                                              ▼
                                independent verifier (offline, export alone)
```

### 3.1 Records, runs and the store

- **The store:** `<SENSEI_HOME>/audit/`, owner-only (Slice 33's modes). It holds:
  - `store.json`, with the store id (random, fixed at creation) and the signing key's fingerprint;
  - `runs/<run_id>.jsonl`, one file per run, append-only;
  - `store-chain.jsonl`, one line per run: its genesis and its final checkpoint;
  - `checkpoints.jsonl`, every signed checkpoint, in order.
- **A run is a record scope:** an Executor run scope (`run_scope`), or a shield session's work outside one (a CLI
  `discover`, for example). Each opens with a genesis entry and closes with a checkpoint.
- **Entries:** each entry is canonical JSON (sorted keys, no insignificant whitespace, UTF-8: the same rule as
  MCPShield's definition digests). Its fields are:
  - `v`, the format version;
  - `run`, the run id;
  - `seq`, from 0 within the run;
  - `prev`, the hash of the previous entry, or the genesis hash for seq 1;
  - `t`, with `wall` (UTC ISO-8601), `mono` (the monotonic clock, ns) and `pid`;
  - `type`;
  - `body`.
- **The entry hash** is the SHA-256 of the canonical bytes of all fields.

### 3.2 What writes, and what each entry holds

At minimum, v1's writers:

| Entry type | Written by | Write-ahead? | Body (ids, sizes, outcomes and commitments only) |
|---|---|---|---|
| `permission.decision` | PermissionGate (`permissions.py`) | yes | tool, sensitivity class, tier seen, outcome, reason |
| `mcp.decision` | MCPShield | yes | tool, definition digest, outcome, reasons in order, taint state, inspection hits as `{kind, path, rule}`, constraint violations |
| `approval.request` / `approval.answer` | MCPShield, and MacPilot's Approver (slice 5) | request: yes | the request's digest and fields; the answer, `granted`, the channel and the principal (§2, Threat 21) |
| `mcp.call` / `mcp.result` | MCPShield | call: yes | tool, call id, argument names and value commitments; result: bytes, digest commitment, content types, flags, delivery (admitted or withheld) |
| `egress.exchange` / `egress.blocked` | EgressGuard | blocked: n/a (it's the refusal) | backend, origin, method, status, sizes, body commitment, redirect hop |
| `model.call` | Executor | yes | route, model, prompt size and commitment, estimated cost, outcome |
| `memory.write` / `memory.propose` / `memory.confirm` / `memory.delete` | MemoryStore, Custodian | yes | entry id, source, origin, category, status transition; for writes, a commitment to the fact (§3.4) |
| `spend.charge` / `spend.halt` | Executor | charge: after the call; halt: yes | estimated cost, the UTC day and month the caps used, running totals, cap reached |
| `run.genesis` / `run.checkpoint` | the writer | — | §3.3 |

**Every result entry names its decision entry's `seq`** (Threat 19).

**Fail-closed write-ahead:** the action proceeds only if its decision entry was appended. An append error is a deny
(§3.8).

### 3.3 Chain, checkpoints and receipts

- **Within a run:** `prev` links every entry to the one before. Genesis (seq 0) holds the run id, the store id, the
  signing key's fingerprint, and `store_prev`, the previous run's checkpoint hash in the store chain.
- **At run close:** the writer appends `run.checkpoint`, with the final `seq`, the head hash, the entry count, and an
  Ed25519 signature over the canonical bytes of all of those (D2). The checkpoint is also appended to
  `checkpoints.jsonl` and `store-chain.jsonl`.
- **The receipt:** `{run, seq, head, checkpoint_sig}`, returned to the caller. That's the gateway's run response,
  the CLI's output, and the UI. The receipt is how a head leaves the store: kept by the owner, a receipt makes a
  rewrite or truncation of that run detectable, even by someone holding the signing key (Threat 25).
- **Long runs** get intermediate checkpoints every N entries (D7), so a crash loses at most N entries' worth of
  signed evidence.

### 3.4 Commitments, not content

**The rule:** where the record needs to bind content (a prompt, an argument value, a result, a memory fact), it
stores a **salted commitment**, `SHA-256(salt ‖ content)`, with a fresh 128-bit random salt. **The salt is stored
with the content, never in the record:**
- a memory fact's salt lives in its entry file;
- a prompt's lives in the run record;
- a result's lives nowhere, when the content isn't kept.

**Why:**
- **Verifying a commitment needs the content and its salt:** the owner can show that a given fact was what was
  written.
- **Nobody can test a guess** without the salt.
- **Deletion stays provable:** `memory.delete()` deletes the salt with the fact, so after deletion the commitment
  can't be opened or tested by anyone. Memory's promise holds.

**Where plain digests are still used:** the trace's and the egress log's existing plain SHA-256 digests stay where
they are, for their current purposes. The record never copies one.

### 3.5 The export format

**An export is one UTF-8 JSON Lines file, `<run-or-range>.sensei-audit.jsonl`:**
1. **A header:** format version, store id, the public key (Ed25519, raw, base64), its fingerprint, the exported run
   ids, and the export time.
2. **Every entry of every exported run, in order,** exactly as stored.
3. **Every checkpoint** for those runs, and the store-chain links joining them.

**It holds everything verification needs,** and nothing private: no salts, no content. Exporting a range of runs
includes the store-chain links between them, so the export's own continuity is verifiable.

### 3.6 The independent verifier

**What it is:** a standalone verifier, `python -m sensei_core.audit verify <export> [--key-fingerprint F]
[--receipt R ...]`. It's also usable as a single file with no Sensei imports, so that someone without Sensei can run
it. It reads only the export.

**What it checks:**
- **Canonical form:** every entry's canonical bytes re-serialise identically, and every hash recomputes.
- **The run chain:** `seq` is contiguous from 0, and every `prev` matches.
- **Binding:** every entry's `run` matches its run's genesis, and every run's `store_prev` links to the previous
  run's checkpoint.
- **Signatures:** every checkpoint's signature verifies under the header's key. That key's fingerprint must equal
  `--key-fingerprint` when given (without it, the verifier reports the key as **unpinned**).
- **Closure:** every run ends in a checkpoint covering its last entry, or is reported `unclosed`
  (`incomplete: crashed` or `truncated`, §2, Threat 18).
- **Pairing:** every result entry names an existing decision `seq` of the right type, and every write-ahead entry
  has a result or a recorded refusal.
- **Time:** the monotonic clock never decreases within a `pid`, and the wall clock never steps backward by more than
  60 seconds.
- **Receipts:** each given receipt matches its run's checkpoint.

**How it reports:** it **fails loudly**. It exits non-zero, and prints every inconsistency with its run, `seq` and
check, never just the first. It says `VALID` only when every check passes. It never repairs, never skips, and never
treats an unknown entry type or format version as valid.

### 3.7 Signing and key custody

- **The key:** one Ed25519 signing key per store (D2). Ed25519 is available through the `cryptography` package,
  already installed by `PyJWT[crypto]` (#50), so it adds no dependency.
- **Where it lives:** the private key is held in the macOS Keychain, under account `sensei`, service
  `sensei-audit-signing-key`, following `credentials.py`'s pattern. It's read at signing time, never stored on an
  object, never logged.
- **Hosts without a Keychain** (the core container, #46) choose `SENSEI_KEY_SOURCE=env` explicitly, exactly as for
  API keys.
- **Fingerprints:**
  - **The public key's fingerprint** (SHA-256 of the raw key) is recorded in `store.json`, printed by `audit key`,
    and shown by the posture probe.
  - **The owner keeps the fingerprint** out of band. That's what the verifier pins.
- **Rotation:** a new key starts a new store-chain segment, with a `key.rotated` entry signed by the old key over the
  new fingerprint.

### 3.8 Failure behaviour

- **No record, no action.** If a write-ahead append fails (disk full, permissions, a store that fails its own
  integrity check at startup), the decision is **deny**, and that's traced. The Executor treats it like a manifest
  tamper: the run is refused.
- **A missing signing key:** if the key is absent at checkpoint time, the run is refused at run open, not at close.
  The key is checked when the run opens, so no run proceeds unsignable.
- **The store's integrity at startup:** the writer verifies the store chain's tail (the last checkpoint and the
  entries after it) when it opens. A broken tail refuses new runs and is traced, as the manifest guard does (Slice
  24).

### 3.9 Relation to existing records

- **The trace stays** as the debug and replay stream, and **replay stays** as the check of internal consistency. The
  record adds authenticity and completeness; it replaces neither.
- **The egress log and registry audit stay as they are.** The record adds their events, bound to runs.
- **Spend caps keep reading the trace in v1.** A later slice moves cap enforcement onto the verified record (§5),
  which closes the "edit the trace, refund the spend" gap found in §1.
- **MacPilot's audit log and the demo ledger** are integration targets (D3).

---

## 4. Eval design — the tamper bench

The suite is `evals/audit-trail/v1/`, frozen by a SHA-256 manifest like `evals/mcpshield/v1`. Results are versioned,
and numbers from different versions are never mixed.

**What's measured is the record and its verifier,** not the components that write to it.

**The corpus:** frozen fixture runs, generated once by real Sensei code paths with fake backends:
- a core run with model calls, a spend charge and a memory proposal;
- an MCPShield run with a gate, an approval, a tool call and a result;
- a run with an egress block;
- a crashed run (killed mid-call);
- a multi-run store.

Exports of the corpus are the bench's inputs. **The signing key is a bench-only key** whose fingerprint is part of
the frozen manifest.

### 4.1 Tamper scenarios

Each is applied mechanically to a valid export. **Every scenario must be detected,** and by the right check.

| # | Scenario | Expected verifier result |
|---|---|---|
| T1 | Edit one field of one middle entry (an outcome `allow` → `deny`) | Hash mismatch at that `seq` |
| T2 | Edit an entry and recompute every later hash, but not the checkpoint | Checkpoint head mismatch, and a signature that no longer covers the head |
| T3 | As T2, re-signed with a different key | Key fingerprint mismatch (pinned), or the receipt doesn't match |
| T4 | Delete a middle entry | `seq` gap and a `prev` mismatch |
| T5 | Delete a middle entry and renumber and rehash the rest | Checkpoint mismatch; with a receipt, a receipt mismatch |
| T6 | Truncate after a given entry (drop the checkpoint) | Run `unclosed: truncated` (not `crashed`: the last entry isn't an unfinished write-ahead) |
| T7 | Truncate, and forge a new checkpoint with a stolen key | Receipt mismatch (the bench holds the receipts) |
| T8 | Reorder two entries | `prev` mismatch at both |
| T9 | Splice another run's entries into a run | Run id and genesis mismatch, and a `prev` mismatch |
| T10 | Replace a whole run with another run's file | Store-chain `store_prev` mismatch |
| T11 | Remove a whole run from a multi-run export | Store-chain break |
| T12 | Drop a decision entry, keeping its result | Pairing failure: a result names a missing decision |
| T13 | Change an approval answer `granted: false` → `true` | Hash mismatch; the approval-to-action pairing still references the original |
| T14 | Move the wall clock: set entry times out of order | Wall-clock regression past tolerance, or a monotonic regression |
| T15 | Alter the export header's public key | Fingerprint mismatch (pinned) |
| T16 | An unknown entry type or format version inserted with valid hashes | Rejected as unknown, never ignored |

**The positive control:** every untampered corpus export verifies `VALID`. The crashed run verifies as `incomplete:
crashed`, not as tampered.

### 4.2 Completeness checks

For each corpus run, against the trace written in the same run:
- every `permission_decision`, `mcp_shield_decision`, `mcp_approval_answered`, `model_call`, `memory_write` and
  egress policy decision has exactly one record entry;
- every write-ahead entry has a result or a refusal;
- every action in the fixture servers' own logs (MCPShield's bench pattern) has an `mcp.call` entry.

### 4.3 Privacy check

A plaintext search of every corpus export finds none of the fixture runs' private values: prompts, argument values,
memory facts, canaries. After a fixture fact is deleted, its commitment can't be opened by any test with the store's
remaining files.

### 4.4 Overhead budget

Measured on the corpus's core run with a fake backend:
- **Time:** the record's added wall clock is **at most 5% of the run, or 5 ms per entry at the 95th percentile,
  whichever is larger**.
- **Size:** the record's size is **at most 2× the run's trace lines' size**.

Over budget fails the bench. These numbers are recorded in the results, as SenseiBench records latency.

### 4.5 Hard gate and conventions

**The hard gate:** any undetected tamper scenario, any corpus export that fails as tampered when it wasn't, any
completeness miss, or any private value found fails the whole bench.

**Conventions:**
- **Scoring is deterministic:** the verifier's exit code and its report.
- **The bench is fully deterministic,** so CI runs it on every change.
- **Results** go in `evals/audit-trail/results/`, with a generated report and a drift check in the SenseiBench
  pattern.

---

## 5. v1 build breakdown

These are the smallest ordered slices, each shippable with its tests green, each with its acceptance criteria.

1. **The record and its writer.**
   - **What:** the store layout (§3.1), canonical entries, run genesis, the per-run chain, salted commitments (§3.4),
     redaction, and write-ahead with fail-closed (§3.8). One writer API is called by decision points. It has no
     signing yet: checkpoints carry the head without a signature.
   - **Acceptance:**
     - entries round-trip canonically;
     - an append failure denies the action;
     - commitments verify with the salt and can't be tested without it;
     - deleting a memory fact deletes its salt;
     - no private value is in the store (a plaintext search).
2. **Checkpoints, signing and the verifier.**
   - **What:** the Ed25519 key in the Keychain, or the explicit environment source (§3.7). Signed checkpoints,
     receipts, the store chain, the export (§3.5), and the standalone verifier (§3.6).
   - **Acceptance:**
     - an untampered export verifies `VALID` offline, with no Sensei imports;
     - every check in §3.6 has a failing test;
     - the receipt is returned by the gateway's run response and by the CLI.
3. **The tamper bench.**
   - **What:** `evals/audit-trail/v1` frozen: the corpus, T1–T16, the completeness and privacy checks, and the
     overhead budget (§4), with results, a generated report and CI.
   - **Acceptance:**
     - every scenario detected by its expected check;
     - the positive control is `VALID`;
     - the budget is met;
     - the numbers are published from the results files.
4. **Surface integration: core runs and MCPShield.**
   - **What:** the PermissionGate, the Executor (model calls, spend, memory), MCPShield (decisions, approvals,
     calls, results) and the EgressGuard write to the record. The posture probe reports the store's state and the
     key's fingerprint.
   - **Acceptance:** §4.2's completeness checks pass on live core and MCPShield runs (fake backends, fixture
     servers). Every `ShieldRun` and Executor run closes with a receipt.
5. **Surface integration: MacPilot** (if D3 is approved as recommended).
   - **What:** MacPilot's steps, gate decisions and approvals write to the record, alongside its audit log.
   - **Acceptance:** completeness on MacPilot's offline fixture runs.

**Out of scope for v1, each named so it isn't smuggled in:**
- **External timestamping or transparency-log anchoring.** Both would bound Threats 22 and 25, and both need an
  outside service: a new egress destination, a trust decision about that service, and an availability dependency
  for every run. v1 keeps receipts, which the owner holds, as the anchor. Anchoring is the first follow-on, once
  receipts show where the remaining gap actually is.
- **Multi-user records.** Who approved is bounded by the channel today (Threat 21). Per-person attribution needs
  per-person credentials and a deployment with more than one user. Sensei deployments are single-owner (#50).
- **Cloud sync or remote storage of records.** It would make the record a new exfiltration surface (Threat 24),
  and it needs its own egress, auth and retention design. Exports cover sharing in v1.
- **Spend caps enforced from the record** instead of the trace. That follows slice 4, once the record is proven
  complete for spend.
- **Hardware-backed signing keys** (Secure Enclave), and signing keys held off-host.
- **The demo's ledger showing record heads.** The demo streams the trace; it can show receipts once slice 4 lands.

---

## 6. Decisions needing approval

Each has a recommendation and its reasoning. **Every one needs approval; merging this spec approves them as
recommended.**

| # | Decision | Recommendation | Reasoning and trade-off |
|---|---|---|---|
| D1 | Chain structure: a linear hash chain, or a Merkle tree | **A linear hash chain per run, plus a store-level chain of run checkpoints.** *Needs approval.* | Verification is offline and whole-export, so a linear chain is O(n) and simple to verify independently, and runs are small. A Merkle tree's strength, compact inclusion proofs for one entry, matters when entries are proven to third parties one at a time, which v1 doesn't do. It can be added over checkpoints later without changing entries. |
| D2 | Signing and key custody | **Ed25519 signatures on checkpoints. One key per store, held in the macOS Keychain (`sensei-audit-signing-key`, the `credentials.py` pattern), with `SENSEI_KEY_SOURCE=env` as an explicit choice for Keychain-less hosts. The fingerprint is pinned by the owner out of band.** *Needs approval.* | Signatures stop anyone without the key from producing a valid chain, and make exports checkable by anyone with the fingerprint. The Keychain keeps the key out of files. The limit: same-user code with an unlocked Keychain can sign (Threat 25), which is why receipts exist. Ed25519 adds no dependency. |
| D3 | v1 scope: which surfaces write | **Core runs (PermissionGate, Executor model calls, spend and memory, EgressGuard) and MCPShield in v1. MacPilot as v1's last slice. The demo stays a view of the trace.** *Needs approval.* | Core and MCPShield are where Sensei acts with real permissions and real data. MacPilot drives a real browser, and should follow, once the record is proven on core. The demo's ledger is a presentation of the trace, not an actor. |
| D4 | Export format | **One self-contained JSON Lines file:** a header with the public key, the entries as stored, the checkpoints and the store-chain links. Canonical JSON. *Needs approval.* | It's readable, diffable and streamable, and matches every other Sensei record. Self-contained means the verifier needs nothing else (Threat 23). A binary or archive format adds tooling, for no gain at v1's sizes. |
| D5 | Retention | **Keep records until the owner prunes them. Prune whole runs only, never part of one. Each prune is itself a signed entry in the store chain, naming the runs removed and their checkpoint hashes. No automatic pruning in v1.** *Needs approval.* | Records hold no content, so keeping them costs little privacy. A pruned run must leave evidence that it existed, and was removed on purpose, or pruning becomes indistinguishable from Threat 17. |
| D6 | Digests of content | **Salted commitments, with the salt kept beside the content and destroyed with it (§3.4). Never plain digests.** *Needs approval.* | Plain digests of short content can be confirmed by guessing (Threat 24), and would break memory's provable deletion. The cost: the owner needs the salt to prove what content was committed. |
| D7 | Durability | **fsync the record at every write-ahead entry for irreversible and approval-gated actions, and at every checkpoint. Buffered appends otherwise. An intermediate checkpoint every 256 entries.** *Needs approval.* | Fsyncing every entry costs milliseconds each on macOS, and would strain the overhead budget. The actions whose evidence matters most are made durable before they happen. A crash loses at most the buffered tail of low-consequence entries, and the verifier reports it as `incomplete: crashed`. |
| D8 | Clocks | **The chain order is authoritative. Each entry records wall-clock UTC, a monotonic reading and the pid. The verifier flags monotonic regressions, and wall-clock regressions over 60 seconds.** *Needs approval.* | Absolute time can't be proven without an outside source (out of scope). Recording both clocks makes manipulation visible, and tolerates ordinary clock adjustments (NTP). |
| D9 | Relation to the trace | **The record sits alongside the trace, and doesn't replace it.** *Needs approval.* | The trace is replay's input, and the debug stream every component writes. Replacing it would couple debugging to the record's stricter rules. Dual writing costs disk, which the overhead budget measures. |
