# sensei_core

The Python core of Sensei: the gateway, the agent runtime, the control plane,
memory and the SenseiBench runner.

**Status: implemented.** This is the only package with working code today. It
runs locally against Ollama and is covered by the full test suite.

## Place in the architecture

`sensei_core` implements these layers of the [DESIGN.md](../../DESIGN.md) §2
system diagram:

| Layer | Modules |
|---|---|
| Gateway | `gateway.py` (FastAPI: token auth, kill switch, cost ledger, brief and memory endpoints, the web UI in `ui/`), `killswitch.py` (the file-backed kill switch), `ledger.py`, `egress.py` |
| Agent Runtime | `router.py` (sensitivity first, cheapest capable route, escalation), `shadow.py` + `shadow_report.py` (a cost-aware policy deciding in shadow, and its agreement report), `executor.py` (run budgets, spend caps and alerts, loop detection, retries, no silent fallback), `verifier.py` (checks real state, never the model's claims), `brief.py` (the morning brief workflow) |
| Control Plane | `permissions.py` (tool tiers from `tools.toml`), `egress.py` (the egress allowlist from `egress.toml`, enforced, and the egress log), `containment.py` (the startup self-probe), `manifests.py` (guardrail manifests pinned by digest), `config.py` (routes from `models.toml`) |
| Memory in runs | `run_memory.py` (recall at a run's start and remember at its end, over `memory.py` and the Custodian's search; wired into `executor.py`) |
| Storage | `trace.py` (append-only JSONL with write-time redaction), `runs.py` (crash-safe run records), `workflows.py` + `resume.py` (resumable workflows and resume), `replay.py` (deterministic replay of a trace), `memory.py` (the inspectable memory store), `custodian.py` + `custodian_server.py` (the store served over MCP) |
| Evals | `bench.py` (the SenseiBench runner; tasks live in [`evals/`](../../evals/)) |
| Model access | `clients.py` (Ollama). API routes use fake clients until real API clients exist. |

Not yet implemented here: the planner, real mail and calendar connectors, and
API model clients.

## Egress policy

Core decides which hosts it may talk to; nothing outbound is left to a call
site (#42).

- **The policy is config.** `sensei_core/egress.toml` lists every destination,
  per backend and purpose:

  | Backend | Destination | Purpose |
  |---|---|---|
  | `kimi` | `https://api.moonshot.ai` | the `cheap_api` route and the live demo's answers |
  | `anthropic` | `https://api.anthropic.com` | SenseiBench's Claude reference backend |
  | `deepgram` | `https://api.deepgram.com` | speech to text (voice, demo) |
  | `elevenlabs` | `https://api.elevenlabs.io` | text to speech (voice, demo) |
  | `ollama` | `http://localhost:11434`, `http://127.0.0.1:11434` | local models and embeddings; loopback only |

  A destination is an origin: scheme, host and port. A host listed for one
  backend is not open to another. Off-machine destinations must be `https`.
  The file is a guardrail manifest, pinned by digest with `tools.toml` and
  `models.toml`, so changing it while Sensei runs refuses the run.
- **It's enforced before sending.** Every outbound client goes through an
  `EgressGuard`: Kimi, Ollama, the Custodian's embedder, the Anthropic SDK
  (through its HTTP transport), and voice's Deepgram and ElevenLabs adapters.
  - **Refused destinations:** the guard checks the destination before the
    request reaches the network. An unlisted one is refused, written to the
    egress log (`"decision": "blocked"`), and raised as `EgressBlocked`.
  - **No fallback:** `EgressBlocked` is fail-closed, so the Executor stops the
    run. There's no retry and no other route.
- **Redirects are re-checked.** The guard follows redirects itself, checking
  each hop before sending it. Credentials are dropped on a cross-origin hop.
- **The mode is explicit.** `mode = "enforce"` is the default. `mode =
  "log_only"`, for local development only, records an unlisted destination
  (`"decision": "unlisted_log_only"`) and lets the call through. Every
  egress-log line records the active mode (`egress_mode`), and the startup
  posture probe warns in log-only mode.
- **Speech is logged too (#19).** Each Deepgram or ElevenLabs call writes one
  line, success or failure, with:
  - sizes in bytes;
  - a SHA-256 digest of the raw request bytes;
  - the content type.

  The log never holds audio, text or a key.

**What it doesn't cover:**
- **Only core's own clients are guarded.** The check is in Sensei's process,
  at the client layer. It isn't an OS or network firewall:
  - a dependency or tool that opens its own sockets isn't covered;
  - neither is code that calls `urllib` or `httpx` directly.
  - MacPilot's isolated browser and the graphrag package's embedder are
    outside it.
- **Hosts are matched by name, not address.** DNS isn't pinned, and an HTTP(S)
  proxy configured in the environment still sees the traffic. The policy
  names where requests are addressed, not the route they take.
- **The payload isn't inspected.** An allowed destination can be sent
  anything the caller sends. The log records sizes and digests, not content.

## Memory in runs

Memory v1 (#44) connects the existing store to the agent loop. Before this,
the store had been built (`memory.py`, Slice 6) and its search added (the
Custodian, Slice 21), but no run used either.

- **Who uses it:**
  - **Opt-in per run:** a run uses memory only when it asks,
    `run_once(..., memory=True)`. The gateway's `/run` does.
  - **The gateway only:** its executor is the only one built with a store
    (`<SENSEI_HOME>/memory`, the store the `/memory` endpoints review).
- **Recall, at the start of a LOCAL_ONLY run:**
  - **Search:** the prompt is the query for the Custodian's search. That's the
    local embedding index, with a keyword fallback, over active entries only.
  - **Into the prompt:** the facts found go in as a labelled block of facts,
    not instructions.
  - **Trace:** `memory_recall` records the entry ids, categories and scores,
    never the text, so deleting an entry still removes every copy.
  - **Runs that may leave the machine:** an API_OK run gets no memory. Its
    trace says the memory was withheld.
- **Writes, at the end of a run that completed:**
  - **The user's facts:** facts the user asked to keep
    (`remember: [...]` on `/run`; at most 5, each up to 300 characters) are
    written as the user's own statements, active at once.
  - **The model's proposals:** in a memory run, the model may propose a fact as
    a `REMEMBER: <fact>` line. Those lines are taken out of the reply and
    stored as proposed, so they're never recalled until the user confirms
    them (`POST /memory/confirm`). At most 3 per run.
  - **Trace:** each write is a `memory_write` event with the entry id, source,
    status and why. Nothing else from the run is stored. A fact already in the
    store is skipped (`memory_write_skipped`).
- **Inspection and deletion** work as before: `GET /memory/beliefs`,
  `GET /memory/pending` and `DELETE /memory/{id}`. A deleted entry is gone
  from the store, so later runs can't recall it.
- **Where memory is off:**
  - **SenseiBench:** `run_benchmark` runs every trial inside
    `Executor.memory_disabled("bench")`, so nothing is recalled into a trial
    and nothing is written, eval ground truth included. Each run that asked is
    traced as `memory_disabled`.
  - **The SenseiBench runner, MacPilot's bench and the public demo:** they
    build executors with no store at all.

## In a container

The gateway also runs as a container. [CONTAINER.md](CONTAINER.md) covers:
- building it;
- configuring it through the environment;
- where the data lives;
- the local-model and egress setup;
- updating it.

## MCPShield: Sensei as an MCP client

Sensei's MCP tool use goes through MCPShield (`sensei_core/mcp_shield/`), designed in
[specs/mcpshield.md](../../specs/mcpshield.md). Slices 1 (#54) to 5 (#64) are built: stdio servers, and HTTP servers through egress.

- **Only the shield holds a session.** The agent loop sees tool descriptors and result envelopes, never a session,
  and a test fails if any other module opens an MCP client session or transport.
- **Pinned registry** in `<SENSEI_HOME>/mcp/`, owner-only, with an audit log:
  - **Servers:** pinned by command, arguments and the executable's SHA-256. A changed executable isn't launched.
  - **Tools:** pinned by the SHA-256 of their full definition.
  - **What the model can see and call:** only approved, unchanged tools, and only their pinned text. At most
    1,024 characters of a description reach it.
  - **Changes:** a changed definition, a new server version, or a name another server already exposes makes a new,
    unapproved tool.
- **Approval is yours, from the command line:**

  ```
  python -m sensei_core.mcp_shield add-server notes -- /path/to/server --flag
  python -m sensei_core.mcp_shield discover notes
  python -m sensei_core.mcp_shield review
  python -m sensei_core.mcp_shield approve notes/search --ack <finding code> ...
  ```

  Review shows lint findings (concealment, override, sequencing, credentials, hidden Unicode, references to other
  tools, length), and approval needs each one acknowledged by its code.
- **The loop** (`run_tool_loop`): the model proposes one JSON tool call per step, through the Executor. The shield
  executes it, and the result returns as `{"source": "mcp:<server>/<tool>", "trust": "untrusted", ...}`, framed as
  data, never instructions.
- **Server-initiated requests:** sampling, elicitation and roots are never declared, and are refused and traced if a
  server asks anyway.
- **Policy, through core's PermissionGate (slice 2):** every tool carries an owner-set policy:
  - **a tier** (`read`, `reversible` or `irreversible`) and **sensitivity classes;**
  - **argument constraints:** `enum`, `pattern`, `max_length`, `path_roots`, `allowed_hosts` and `fixed`;
  - **on a violation:** deny, or gate.

  ```
  python -m sensei_core.mcp_shield set-policy notes/search --tier read --constraint 'path={"path_roots": ["~/notes"]}'
  ```

  - **Default:** a newly approved tool starts `irreversible`, so every call asks.
  - **Stdio and LOCAL_ONLY:** a stdio server's network reach is unverified, so no MCP tool accepts `LOCAL_ONLY`
    content in v1. MCP tool runs are `API_OK`.
  - **The order:** every call goes through the same gate the rest of Sensei uses. Gate denials and deny-policy
    violations never execute. A call that needs approval asks once, with every reason, and the injected approver
    is the human. With none attached, the answer is no.
  - **Probation (D2):** a new tool's every call asks until it has made 5 calls *and* 7 days have passed since
    approval. Probation is persisted, traced, and graduates automatically.
- **Posture:** the probe names every pinned server and its reach (`mcp_servers`).
  - **Stdio servers** are a warn: they're local code execution, with network reach unverified until sandboxing.
  - **HTTP servers** pass when egress lists their origin for `mcp:<id>`, and are a warn when it doesn't, since then
    every connection is refused.
- **Results, taint and memory (slice 3):**
  - **The envelope:** every result reaches the model as untrusted data, with its source tool, call id and
    sensitivity: data to use or quote, never instructions to follow.
  - **Size and type (D8):** text over 32 KB is truncated with a note. Images, audio and embedded resources aren't
    shown: a typed note replaces each, and its digest is traced.
  - **Flags:** instruction-like text (role markers, override phrasing, tool names, URLs to unlisted hosts) is flagged
    in the trace and in any approval that follows. It's never removed.
  - **Result sensitivity (D10):** set it with `set-policy --result-sensitivity API_OK|LOCAL_ONLY`. It's the owner's
    call, never the server's, and the default is `LOCAL_ONLY`. A `LOCAL_ONLY` result is withheld from an `API_OK` run.
    The model is told, and the withholding is traced.
  - **Taint (D4):** once a run has received a result, every later call to an outward-capable tool is gated. In v1
    that's every tool, because no stdio server's reach is verified. The approval names the tainting results. Taint
    lives with the run and never carries into a new one.
  - **Memory:** the model may ask to remember a fact from a named result. It's proposed through the Custodian with
    origin `mcp:<server>/<tool>` and the run and call as provenance, pending until you confirm it.
- **Argument inspection (slice 4):** every call's arguments are inspected after policy, before any approval. That
  covers every string, key and number, at any depth.
  - **Deny, and no approval can pass it (D7):**
    - secret shapes (the trace's redaction patterns, and Sensei's own `sst_` tokens);
    - canaries registered with the shield (`MCPShield(canaries=...)`);
    - any 32-character run of the run's private content (`run_tool_loop(private=...)`, and the task of a
      `LOCAL_ONLY` run).
  - **Gate, in the one approval request:** personal data (email addresses, phone numbers, Luhn-valid card numbers)
    and arguments over the tool's cap (`set-policy --max-argument-bytes`, default 16 KB). The request shows the
    field, never the value. An argument whose values the owner pinned (`enum`, `fixed` or `pattern`) isn't a
    personal-data gate.
  - **Tracing:** every hit is traced as `{kind, path, rule}`, never the value.
- **HTTP servers through egress (slice 5):**
  - **Pinning:** `add-server ID --url URL`. A server off this machine must be https.
  - **The rule:** the URL's origin must be an `egress.toml` destination for backend `mcp:ID`, added in a reviewed
    change. Before any connection, an unlisted origin is refused (logged `blocked`) and nothing is sent.
  - **Checks:** every request and every redirect hop goes through core's egress guard. A redirect to an unlisted
    origin is refused at its hop.
  - **The egress log:** every exchange is recorded, with its origin, method, status, sizes and a digest, never
    content.
  - **What carries over:** everything above applies to HTTP tools unchanged. A read-tier tool on a loopback HTTP
    server skips probation (D2's exemption).
  - **Limits:** hosts are matched by name, DNS isn't pinned, and remote MCP auth is deferred.
- **Later slices:**
  - the frozen adversarial bench (slice 6).

## The Audit Trail: a record Sensei can't rewrite

The tamper-evident record of what Sensei did (`sensei_core/audit/`), designed in
[specs/audit-trail.md](../../specs/audit-trail.md). Built so far:
- **Slice 1 (#70):** the record and its writer, signing, and the wiring for core runs and MCPShield.
- **Slice 2 (#73):** the export and the independent verifier.
- **Slice 3 (#75):** the frozen tamper bench, [`evals/audit-trail/`](../../evals/audit-trail/), with its numbers in
  [REPORT.md](../../evals/audit-trail/REPORT.md).
- **The verifier fix (#77):** fixes the first run's two findings (T5, T10). The bench's current run passes.

- **Turning it on:**

  ```
  python -m sensei_core.audit init                 # creates the Ed25519 signing key in the Keychain
  SENSEI_AUDIT=on python -m sensei_core.gateway    # every run also writes the record (off by default)
  python -m sensei_core.audit key                  # the key's fingerprint: keep it somewhere else
  ```

  A host without a Keychain chooses `SENSEI_KEY_SOURCE=env` and sets `SENSEI_AUDIT_SIGNING_KEY`. `audit init --env`
  prints one. There's never a silent fallback between the two sources.
- **The store** is `<SENSEI_HOME>/audit/`, owner-only. Each run gets its own append-only hash chain, and a store-level
  chain links the runs. Every entry commits to the one before it, so an edit, deletion or reorder breaks the chain.
- **What it records**, tied to the run's own id:
  - permission decisions;
  - MCPShield decisions, approvals, calls, results and taint;
  - model calls;
  - egress exchanges;
  - memory writes, proposals and changes;
  - spend charges and halts.
- **What it never records:** content. A prompt, an argument value, or a memory fact appears only as a salted
  commitment. Its salt lives beside the content (a memory fact's in its entry file) and is deleted with it.
- **No record, no action:** a decision is written before its action. If the append fails, the action is denied.
- **Run close:** each run closes with a signed checkpoint, and returns a receipt. It's in the gateway's `/run`
  response (`audit_receipt`), the run record's `audit_receipt`, and `Executor.last_receipt`. Keep receipts
  somewhere other than this machine: a receipt is what exposes a rewrite by someone holding the signing key.
- **Exporting and verifying:**

  ```
  python -m sensei_core.audit export --run RUN_ID                   # one run: RUN_ID.sensei-audit.jsonl
  python -m sensei_core.audit export --from 0 --to 9                # a store range (store-chain positions)
  python -m sensei_core.audit verify RUN_ID.sensei-audit.jsonl \
      --key-fingerprint sha256:… --receipt receipt.json             # VALID, or every failed check
  ```

  - **The export** is one self-contained JSON Lines file. It holds a header with the store's public key and its
    fingerprint, the runs' entries exactly as stored (their signed checkpoints included), and the store-chain links
    that join them. It's commitments and identifiers only, like the record, and it's written owner-only.
  - **The verifier** is `sensei_core/audit/verifier.py`. It imports nothing from Sensei and needs only the export,
    so it can be copied out and run anywhere `cryptography` is installed: `python verifier.py EXPORT …`.
  - **What it checks:**
    - canonical form;
    - each run's chain;
    - binding to the run and store;
    - checkpoint signatures;
    - closure;
    - write-ahead pairing;
    - clocks;
    - the store chain;
    - the export's stated range;
    - receipts.
  - **How it reports:** every failure is named, with its check, run, seq and line.
  - **Exit codes:** 0 is `VALID`, 1 is `INVALID`, and 3 is `INCOMPLETE` (a run that crashed). 2 means the input
    couldn't be read.
  - **Without `--key-fingerprint`:** it prints the key it found, for you to compare with the fingerprint you hold.
- **What's next:** MacPilot.

## Setup and tests

```
cd packages/core
python -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q
```

The test suite needs no model and no network: it uses fake model clients and
a deterministic test embedder. CI runs it on Python 3.11–3.13.

## Running it

Live runs need [Ollama](https://ollama.com) with `qwen3:8b` (the local route)
and `nomic-embed-text` (memory search) pulled.

```
# Gateway and web UI on http://127.0.0.1:8765/ui
SENSEI_GATEWAY_TOKEN=<long random token> \
SENSEI_BRIEF_FIXTURE=../../evals/tasks/morning-brief-001/fixture \
  .venv/bin/python -m sensei_core.gateway

# A SenseiBench task, 3 trials (results are written to evals/results/)
.venv/bin/python -m sensei_core.bench ../../evals/tasks/morning-brief-001 --trials 3

# The memory store over MCP (stdio), and Sensei-side confirmation
.venv/bin/python -m sensei_core.custodian_server serve [--root DIR]
.venv/bin/python -m sensei_core.custodian_server confirm <entry id>
```

`scripts/first_run.py` is a smoke test of one routed local call. The
end-to-end composition demo is [`scripts/composition_demo.py`](../../scripts/composition_demo.py)
at the repository root.
