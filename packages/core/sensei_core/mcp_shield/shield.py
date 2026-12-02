"""MCPShield (specs/mcpshield.md §3): the only holder of Sensei's MCP client sessions.

Slice 1 (#54): stdio servers only. The shield launches a registered server after verifying its pinned identity (D5),
diffs every discovery against the pinned registry (Threats 13, 15), exposes to the agent loop only approved,
unchanged tools with exactly their pinned text (D1, D8), and executes calls through its own session, returning each
result as untrusted data from a named tool. It refuses server-initiated sampling, elicitation and roots requests,
and never declares those capabilities (D6, Threat 16).

The SDK session lives on a private event loop in a background thread, and is never returned to a caller: the
agent loop gets tool descriptors and result envelopes, nothing it could use to talk to a server directly.

Every decision goes to the run trace (when one is given) and to the registry's audit log.

Slice 2 (#56), §3.2: every call passes through core's PermissionGate, the same gate the rest of Sensei uses, and the
only producer of `permission_decision`. In the spec's order, the first deny wins:
  1. registry state: only an approved, unchanged tool proceeds (slice 1);
  2. the gate, on the tool's owner-assigned tier and sensitivity classes against the run's sensitivity class. While
     the tool is on probation (D2), or its arguments break a constraint whose policy is "gate", the tier the gate
     sees is irreversible, so the gate itself halts the call for approval;
  3. argument constraints: a violation denies, or (by policy) joins the approval request.
All the reasons a call needs approval are collected into ONE request (Threat 8). The answer comes from the injected
approver, the human (MacPilot's Approver pattern): with none attached, the answer is no (fail closed). A denied call
never reaches the server. An executed call counts toward its tool's probation.

Slice 3 (#58), §3.3, D4, D8 and D10: every call belongs to a ShieldRun, which holds the run's sensitivity class and
its taint, in memory only, so nothing carries into a new run.
  results  go through results.py: the 32 KB text cap, non-text replaced by typed notes, instruction-like text
           flagged. A result enters the run as an untrusted envelope naming its source tool, call and sensitivity.
  D10      the result's sensitivity is its tool's owner-set `result_sensitivity` (default LOCAL_ONLY). A LOCAL_ONLY
           result in an API_OK run is withheld: the call ran, but nothing it returned reaches the model, which is
           told why (ResultWithheld, a refusal), and the withholding is traced.
  taint    D4: a result that enters the run taints it. From then on, every call to an outward-capable tool (a
           stdio server's reach is unverified, §3.6, so in v1 that's every tool) is gated: step 5 of §3.2's order
           raises the tier the gate sees, as probation does, and the approval names the tainting results and
           their flags.

Slice 4 (#62), §3.4 and D7: step 4 of §3.2's order, argument inspection (inspection.py), over every string, key and
number in the arguments, at any depth. A secret shape, a registered canary, or a 32-character run of the run's
private content denies the call, before any approval is requested: no approver's answer can pass it. Personal data
and volume over the tool's cap gate it: like probation and taint, they raise the tier the gate sees, and join the
one approval request, which names the field and the rule, never the value. Every hit is traced as
{kind, path, rule}. Canaries are registered with the shield; private content is held by the run, in memory only.

Slice 5 (#64), §3.6: HTTP servers, alongside stdio, and still only through this class. Before any connection, the
server's origin must be an egress.toml destination for backend `mcp:<server-id>`: if it isn't, the egress guard
refuses it (logged "blocked", EgressBlocked) and nothing is sent. The SDK's HTTP client runs over the guard's async
transport, so every request and every redirect hop is checked and written to the egress log. A redirect to an
unlisted origin is refused at its hop. Everything else (registry, policy, probation, results, taint, inspection)
is the same for an HTTP tool as for a stdio one. Remote auth is deferred (§5): no credentials are sent.

Audit Trail (#70): inside an audited run (an Executor run scope with an AuditStore), every shield decision, approval
request and answer, taint and call goes to the tamper-evident record too, tied to the run's id. A call writes
`mcp.call` (its arguments as salted commitments, never values) before the server sees it, fsynced when the call is
approval-gated or irreversible, and `mcp.result` after. While a call is in flight, the run is bound to the shield's
event-loop thread, so the HTTP transport's egress exchanges land in the same run. An append that fails refuses the
call: no record, no action.
"""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any

from datetime import datetime, timezone
from typing import Callable, Iterable

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from sensei_core.mcp_shield import inspection as inspection_
from sensei_core.mcp_shield import policy as constraints_
from sensei_core.mcp_shield import results as results_
from sensei_core.mcp_shield.registry import PROBATION_CALLS, SENSITIVITY_CLASSES, Registry, RegistryError
from sensei_core import audit as audit_
from sensei_core.audit.chain import canonical, digest
from sensei_core.egress import EgressBlocked, EgressGuard, EgressLog, EgressPolicy
from sensei_core.permissions import Outcome, PermissionGate, Tier, ToolSpec
from sensei_core.trace import TraceWriter

Approver = Callable[[dict[str, Any]], bool]  # the human's answer to one approval request

CLIENT_INFO = types.Implementation(name="sensei-mcpshield", version="1")
CALL_TIMEOUT_S = 60.0


class ShieldRefusal(RuntimeError):
    """A call the shield refused. `reason` is safe to show the model and to trace."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ResultWithheld(ShieldRefusal):
    """D10: the call ran, but its result's sensitivity class may not enter this run. A refusal, never a silent drop."""


@dataclass
class ShieldRun:
    """One run, as the shield sees it: its sensitivity class and its taint (D4). In memory only: a new run starts
    clean, whatever an earlier one saw."""

    sensitivity: str
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    taint: list[dict[str, Any]] = field(default_factory=list)  # [{"source", "call_id", "flags"}], in order
    calls: int = 0
    private: inspection_.PrivateIndex = field(default_factory=inspection_.PrivateIndex, repr=False)

    def __post_init__(self) -> None:
        if self.sensitivity not in SENSITIVITY_CLASSES:
            raise ValueError(f"a run's sensitivity is one of {', '.join(SENSITIVITY_CLASSES)}")

    def hold_private(self, *texts: str) -> None:
        """§3.4: LOCAL_ONLY content and memory entries this run holds. Kept in memory for inspection, never traced."""
        for t in texts:
            self.private.add(t)

    @property
    def tainted(self) -> bool:
        return bool(self.taint)

    def taint_state(self) -> dict[str, Any]:
        return {"run": self.run_id, "tainted": self.tainted, "by": [f"{t['source']}#{t['call_id']}" for t in self.taint]}


def outward_capable(server: dict[str, Any], tier: Tier) -> bool:
    """§3.2: a tool with endpoints, or any tier above read. A server whose network reach isn't verified offline (every
    v1 server: stdio, §3.6) counts as one that can send data out."""
    return not server.get("offline_verified", False) or tier is not Tier.READ


@dataclass(frozen=True)
class ToolView:
    """What the agent loop may know about a tool: its qualified name, the pinned text and the schema. Nothing else."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    """A tool's output as it enters the run: untrusted data from a named tool, never instructions (§3.3), marked
    with its call and its sensitivity class (D10)."""

    source: str
    content: str
    is_error: bool
    call_id: str
    sensitivity: str
    truncated: bool = False
    trust: str = "untrusted"

    def envelope(self) -> dict[str, Any]:
        out = {"source": self.source, "trust": self.trust, "call_id": self.call_id, "sensitivity": self.sensitivity,
               "is_error": self.is_error, "content": self.content}
        if self.truncated:
            out["truncated"] = True
        return out


def _http(url: str, client: Any) -> Any:
    """The SDK's streamable-HTTP client, yielding (read, write) like stdio_client."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def streams() -> Any:
        async with client:
            async with streamable_http_client(url, http_client=client) as opened:
                yield opened[0], opened[1]

    return streams()


def _egress_blocked(e: BaseException) -> EgressBlocked | None:
    """The EgressBlocked inside `e` (the SDK may wrap a transport's exception in a group or a chain), or None."""
    seen: list[BaseException] = [e]
    while seen:
        x = seen.pop()
        if isinstance(x, EgressBlocked):
            return x
        seen += list(getattr(x, "exceptions", ()) or ())
        seen += [c for c in (x.__cause__, x.__context__) if c is not None]
    return None


class _ShieldClientSession(ClientSession):
    """The SDK client session, declaring no sampling, elicitation or roots capability whatever callbacks it holds:
    the callbacks exist only to refuse and trace a server that asks anyway."""

    def _build_capabilities(self, version: str) -> types.ClientCapabilities:
        return super()._build_capabilities(version).model_copy(update={"sampling": None, "elicitation": None, "roots": None})


class _Connection:
    """One server: its session, held by one long-lived task on the shield's loop (the SDK's context managers must
    be entered and exited by the same task), and the event that ends it."""

    def __init__(self, session: _ShieldClientSession, closed: asyncio.Event, task: Future) -> None:
        self.session, self.closed, self.task, self.list_changed = session, closed, task, False


class MCPShield:
    def __init__(self, registry: Registry, *, trace: TraceWriter | None = None, errlog: Any = None,
                 approver: Approver | None = None, clock: Callable[[], datetime] | None = None,
                 listed_hosts: set[str] | None = None, canaries: Iterable[str] = (),
                 egress_policy: EgressPolicy | None = None, egress_log: EgressLog | None = None) -> None:
        self.registry = registry
        self._egress_policy = egress_policy  # None: egress.toml (loaded, and pinned, on the first HTTP connection)
        self._egress_log = egress_log  # None: <SENSEI_HOME>/egress.jsonl
        self._canaries = tuple(canaries)  # §3.4: planted values; a call carrying one is an unapprovable deny
        if any(not isinstance(c, str) or len(c) < inspection_.CANARY_MIN for c in self._canaries):
            raise ValueError(f"a canary is a string of at least {inspection_.CANARY_MIN} characters")
        self._listed_hosts = listed_hosts  # None: egress.toml's destinations (for the unlisted-url flag)
        self.trace = trace
        self._errlog = errlog
        self.approver = approver  # None: no human is attached, so every approval request is refused
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._conns: dict[str, _Connection] = {}
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="mcpshield", daemon=True)
        self._thread.start()

    # ---- plumbing: the private loop -------------------------------------------------------------------

    def _run(self, coro: Any, timeout: float = CALL_TIMEOUT_S) -> Any:
        fut: Future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout)

    def _event(self, event: str, payload: dict[str, Any]) -> None:
        if self.trace is not None:
            self.trace.write(event, payload)
        self.registry.audit(event, payload)
        self._record(event, payload)

    _RECORDED = {"mcp_shield_decision": "mcp.decision", "mcp_approval_requested": "approval.request",
                 "mcp_approval_answered": "approval.answer", "mcp_run_tainted": "mcp.taint",
                 "mcp_server_request_refused": "mcp.server_request_refused"}

    def _record(self, event: str, payload: dict[str, Any]) -> None:
        """#70: the events the record keeps, inside an audited run. Raises AuditError if the append fails."""
        kind = self._RECORDED.get(event)
        if kind is None or audit_.current() is None:
            return
        if kind == "approval.request":  # write-ahead and durable: the approver is asked only once it's recorded
            self._request_seq = audit_.record(kind, {**payload, "request": digest(canonical(payload))}, durable=True)
        elif kind == "approval.answer":
            audit_.record(kind, payload, durable=True, decision=getattr(self, "_request_seq", None))
        else:
            audit_.record(kind, payload)

    def __enter__(self) -> "MCPShield":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---- server-initiated requests: refused (D6) --------------------------------------------------------

    def _refuser(self, server_id: str, kind: str):
        async def refuse(*_args: Any, **_kwargs: Any) -> types.ErrorData:
            self._event("mcp_server_request_refused", {"server": server_id, "request": kind,
                                                       "reason": "MCPShield v1 refuses server-initiated requests (D6)"})
            return types.ErrorData(code=types.INVALID_REQUEST, message=f"{kind} is refused by this client")
        return refuse

    def _messages(self, server_id: str):
        async def handle(message: Any) -> None:
            if isinstance(message, types.ToolListChangedNotification):
                conn = self._conns.get(server_id)
                if conn is not None:
                    conn.list_changed = True  # re-discovered (and diffed) before the next call (A6)
        return handle

    # ---- connecting and discovery ----------------------------------------------------------------------

    def connect(self, server_id: str) -> list[dict[str, Any]]:
        """Connect to a registered server after verifying its pinned identity (stdio: its executable; HTTP: its
        origin, against egress), and run discovery. Returns the registry events discovery caused."""
        if server_id in self._conns:
            return self.discover(server_id)
        try:
            record = self.registry.verify_identity(server_id)
        except RegistryError as e:
            self._event("mcp_shield_decision", {"server": server_id, "outcome": "deny", "reason": str(e)})
            raise ShieldRefusal(str(e)) from None
        if record["transport"] == "http":
            guard = EgressGuard(f"mcp:{server_id}", policy=self._egress_policy, log=self._egress_log)
            try:
                guard.check(record["url"])  # §3.6: before any connection; refused and logged if unlisted
            except EgressBlocked as e:
                self._event("mcp_shield_decision", {"server": server_id, "outcome": "deny", "reason": "egress blocked",
                                                    "destination": e.destination})
                raise ShieldRefusal(f"server {server_id!r}: {e}") from None
            transport = guard.httpx_async_transport(f"MCP server {server_id} (MCPShield)")

            def opened() -> Any:
                import httpx2

                client = httpx2.AsyncClient(transport=transport, timeout=httpx2.Timeout(CALL_TIMEOUT_S, read=300.0))
                return _http(record["url"], client)
        else:
            params = StdioServerParameters(command=record["executable"], args=record["args"],
                                           env={k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SENSEI_HOME", "SENSEI_MEMORY_ROOT", "LANG")})

            def opened() -> Any:
                return stdio_client(params, **({} if self._errlog is None else {"errlog": self._errlog}))

        ready: Future = Future()

        async def hold() -> None:
            closed = asyncio.Event()
            try:
                async with opened() as (read, write):
                    async with _ShieldClientSession(
                            read, write, client_info=CLIENT_INFO,
                            sampling_callback=self._refuser(server_id, "sampling/createMessage"),
                            elicitation_callback=self._refuser(server_id, "elicitation/create"),
                            list_roots_callback=self._refuser(server_id, "roots/list"),
                            message_handler=self._messages(server_id)) as session:
                        await session.initialize()
                        ready.set_result((session, closed))
                        await closed.wait()
            except BaseException as e:  # noqa: BLE001  (surfaced to connect(), or the server ended)
                if not ready.done():
                    ready.set_exception(e)

        task = asyncio.run_coroutine_threadsafe(hold(), self._loop)
        try:
            session, closed = ready.result(CALL_TIMEOUT_S)
        except Exception as e:
            blocked = _egress_blocked(e)
            self._event("mcp_shield_decision", {"server": server_id, "outcome": "deny",
                                                "reason": "egress blocked" if blocked else f"couldn't start: {type(e).__name__}",
                                                **({"destination": blocked.destination} if blocked else {})})
            raise ShieldRefusal(f"server {server_id!r}: {blocked}" if blocked else
                                f"server {server_id!r} couldn't start: {type(e).__name__}: {e}") from None
        self._conns[server_id] = _Connection(session, closed, task)
        self._event("mcp_server_connected", {"server": server_id, "transport": record["transport"],
                                             **({"origin": record["origin"]} if record["transport"] == "http" else
                                                {"executable_sha256": record["executable_sha256"]})})
        return self.discover(server_id)

    def discover(self, server_id: str) -> list[dict[str, Any]]:
        conn = self._conns[server_id]

        async def list_all() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            tools, cursor = [], None
            while True:
                result = await conn.session.list_tools(params=types.PaginatedRequestParams(cursor=cursor) if cursor else None)
                tools += [t.model_dump(by_alias=True, exclude_none=True, mode="json") for t in result.tools]
                cursor = result.next_cursor
                if not cursor:
                    break
            init = conn.session._initialize_result  # the serverInfo the server reported at initialize
            info = init.server_info if init is not None else None
            return ({"name": info.name, "version": info.version} if info else {}), tools

        info, tools = self._run(list_all())
        conn.list_changed = False
        events = self.registry.observe(server_id, info, tools)
        for e in events:
            if self.trace is not None:
                self.trace.write(e["event"], {k: v for k, v in e.items() if k != "event"})
        return events

    def _refresh(self, server_id: str) -> None:
        conn = self._conns.get(server_id)
        if conn is not None and conn.list_changed:
            self.discover(server_id)

    # ---- what the loop may see (D1) ----------------------------------------------------------------------

    def tools(self) -> list[ToolView]:
        """The approved, unchanged tools of connected servers, with exactly their pinned text. Nothing else exists
        for the agent loop: an unpinned, unapproved, changed, revoked or colliding tool is invisible."""
        for server_id in list(self._conns):
            self._refresh(server_id)
        return [ToolView(t["qname"], t["shown_description"], t["definition"].get("inputSchema", {}))
                for t in self.registry.visible(set(self._conns))]

    # ---- calling (D1: unknown is denied) -----------------------------------------------------------------

    def _deny(self, qname: str, record: dict[str, Any], reason: str, **extra: Any) -> ShieldRefusal:
        self._event("mcp_shield_decision", {"tool": qname, "outcome": "deny", "reason": reason,
                                            "digest": record["digest"], **extra})
        return ShieldRefusal(f"{qname}: {reason}")

    def _authorize(self, qname: str, record: dict[str, Any], arguments: dict[str, Any], run: ShieldRun) -> dict[str, Any]:
        """Steps 2 to 5 of §3.2's order. Returns the decision's trace fields; raises ShieldRefusal on a deny.

        Everything is computed before the gate decides, because the gate-kind findings (probation, gate-policy
        violations, inspection's personal and volume hits, taint) are what raise the tier it sees. The denies are
        then taken in the spec's order, so the first deny wins: the gate (2), constraints (3), inspection (4).
        All of them come before any approval is requested."""
        sensitivity = run.sensitivity
        pol = record.get("policy") or {}
        now = self.clock()
        probation = self.registry.on_probation(record, now)
        violations = constraints_.check(pol.get("constraints", {}), arguments)
        gate_violations = violations if pol.get("on_violation") == "gate" else []
        tier = Tier(pol.get("tier", "irreversible"))
        outward = outward_capable(self.registry.server(record["server"]), tier)
        broken = {v["argument"] for v in violations}
        pinned = [a for a, rules in pol.get("constraints", {}).items()
                  if a not in broken and {"enum", "fixed", "pattern"} & set(rules)]  # the owner allowed these values
        hits = inspection_.inspect(arguments, canaries=self._canaries, private=run.private, outward=outward,
                                   cap=pol.get("max_argument_bytes", inspection_.DEFAULT_ARGUMENT_CAP),
                                   policy_allowed=pinned)  # step 4 (§3.4)
        deny_hits = [h for h in hits if h.kind in inspection_.DENY_KINDS]
        gate_hits = [h for h in hits if h.kind in inspection_.GATE_KINDS]
        tainted = run.tainted and outward  # D4
        effective = Tier.IRREVERSIBLE if (probation or gate_violations or gate_hits or tainted) else tier
        spec = ToolSpec(qname, effective, frozenset(pol.get("sensitivity", ["API_OK"])), (f"mcp:{record['server']}",))
        decision = PermissionGate({qname: spec}, trace=self.trace).decide(qname, sensitivity)
        fields = {"tier": tier.value, "effective_tier": effective.value, "sensitivity_class": sensitivity,
                  "gate": decision.outcome.value, "probation": probation,
                  "constraint_violations": violations,  # argument names and rules, never values
                  "inspection": [h.as_dict() for h in hits],  # kind, path, rule: never values (§3.4)
                  "taint": {**run.taint_state(), "gated": tainted}}
        if decision.outcome is Outcome.DENY:
            raise self._deny(qname, record, f"gate: {decision.reason}", **fields)
        if violations and not gate_violations:
            raise self._deny(qname, record, "argument constraints: " + ", ".join(
                f"{v['argument']} ({v['rule']})" for v in violations), **fields)
        if deny_hits:  # D7: unapprovable, so never put to the approver
            raise self._deny(qname, record, "inspection: " + ", ".join(
                f"{h.rule if h.kind != 'private' else 'private content'} in {h.path}" for h in deny_hits), **fields)
        if decision.outcome is Outcome.HALT_FOR_APPROVAL:
            reasons = []
            if tier is Tier.IRREVERSIBLE:
                reasons.append("irreversible-tier tool")
            if probation:
                p = record["probation"]
                reasons.append(f"on probation (D2): {p['calls']} of {PROBATION_CALLS} calls, approved {p['since'][:10]}")
            reasons += [f"argument {v['argument']} breaks {v['rule']}" for v in gate_violations]
            reasons += [f"argument {h.path}: personal data ({h.rule}), value redacted" if h.kind == "personal"
                        else f"arguments: {h.rule} (volume)" for h in gate_hits]  # D7: the field, not the value
            if tainted:  # the approval shows where the run's untrusted content came from (Threat 10)
                reasons += [f"taint: {t['source']} (call {t['call_id']}, D4)"
                            + (f", flagged: {', '.join(t['flags'])}" if t["flags"] else "") for t in run.taint]
            request = {"tool": qname, "server": record["server"], "digest": record["digest"],
                       "arguments": sorted(arguments), "reasons": reasons, "sensitivity_class": sensitivity,
                       "run": run.run_id, "inspection": [h.as_dict() for h in gate_hits]}
            self._event("mcp_approval_requested", request)
            granted = bool(self.approver(request)) if self.approver is not None else False
            self._event("mcp_approval_answered", {"tool": qname, "granted": granted,
                                                  "by": "approver" if self.approver is not None else "no approver attached"})
            fields["approval"] = {"reasons": reasons, "granted": granted}
            if not granted:
                raise self._deny(qname, record, "approval not granted", **fields)
        return fields

    def _listed(self) -> set[str]:
        """Hosts someone listed: egress.toml's destinations and every tool policy's allowed_hosts."""
        if self._listed_hosts is None:
            try:
                from sensei_core.egress import load_egress_policy

                self._listed_hosts = {d.host.lower() for d in load_egress_policy().destinations}
            except Exception:  # noqa: BLE001  (no policy readable: every URL is unlisted, so flagged)
                self._listed_hosts = set()
        hosts = set(self._listed_hosts)
        for t in self.registry.load()["tools"].values():
            for rules in ((t.get("policy") or {}).get("constraints") or {}).values():
                hosts |= {h.lower() for h in rules.get("allowed_hosts", [])}
        return hosts

    def _known_tool_names(self) -> set[str]:
        tools = self.registry.load()["tools"].values()
        return {t["name"] for t in tools} | {t["qname"] for t in tools}

    def call(self, qname: str, arguments: dict[str, Any], *, run: ShieldRun) -> ToolResult:
        """One call in `run`. Raises ShieldRefusal if it's refused before the server sees it, and ResultWithheld if
        it ran but its result may not enter the run (D10)."""
        try:
            return self._call(qname, arguments, run)
        except audit_.AuditError as e:  # #70: no record, no action. Traced only: the record is what failed
            if self.trace is not None:
                self.trace.write("mcp_shield_decision", {"tool": qname, "outcome": "deny",
                                                         "reason": f"audit record unavailable: {e}"})
            raise ShieldRefusal(f"{qname}: audit record unavailable (no record, no action)") from None

    def _call(self, qname: str, arguments: dict[str, Any], run: ShieldRun) -> ToolResult:
        server_id, _, name = qname.partition("/")
        if server_id in self._conns:
            self._refresh(server_id)  # a list_changed since the last look is diffed first (A6)
        try:
            record = self.registry.tool(qname) if name else None
        except RegistryError:
            record = None
        if record is None or not self.registry.callable(record) or server_id not in self._conns:
            reason = ("not a known tool" if record is None else
                      f"tool is {record['state']}" if not self.registry.callable(record) else "its server isn't connected")
            self._event("mcp_shield_decision", {"tool": qname, "outcome": "deny", "reason": reason,
                                                "digest": record["digest"] if record else None,
                                                "taint": run.taint_state()})
            raise ShieldRefusal(f"{qname}: {reason}")
        if not isinstance(arguments, dict):
            self._event("mcp_shield_decision", {"tool": qname, "outcome": "deny", "reason": "arguments aren't an object",
                                                "taint": run.taint_state()})
            raise ShieldRefusal(f"{qname}: arguments must be a JSON object")
        fields = self._authorize(qname, record, arguments, run)
        self._event("mcp_shield_decision", {"tool": qname, "outcome": "allow", "digest": record["digest"],
                                            "argument_keys": sorted(arguments), **fields})  # names, never values (§3.5)
        conn = self._conns[server_id]
        arun = audit_.current()
        call_seq = None
        if arun is not None:  # write-ahead: the call is on the record before the server sees it
            call_seq = audit_.record("mcp.call", {
                "tool": qname, "digest": record["digest"], "effective_tier": fields["effective_tier"],
                "arguments": {k: audit_.commit(canonical(v))[0] for k, v in sorted(arguments.items())}},
                durable=fields["effective_tier"] == "irreversible" or "approval" in fields)
        try:
            with audit_.chain.bound_thread(self._thread.ident, arun):
                result = self._run(conn.session.call_tool(name, arguments))
        except Exception as e:
            blocked = _egress_blocked(e)
            if call_seq is not None:  # every write-ahead call gets its result, even a failed one (§3.6, pairing)
                audit_.record("mcp.result", {"tool": qname, "outcome": "error" if blocked is None else "egress_blocked",
                                             "error_class": type(e).__name__}, decision=call_seq)
            if blocked is None:
                raise
            self._event("mcp_shield_decision", {"tool": qname, "outcome": "deny", "reason": "egress blocked",
                                                "destination": blocked.destination, "digest": record["digest"]})
            raise ShieldRefusal(f"{qname}: {blocked}") from None
        graduated = self.registry.record_call(qname, self.clock())
        if graduated is not None:
            self._event("mcp_tool_graduated", graduated)
        return self._result(qname, record, result, run, call_seq)

    def _result(self, qname: str, record: dict[str, Any], result: types.CallToolResult, run: ShieldRun,
                call_seq: int | None = None) -> ToolResult:
        """§3.3 and D10: what of a result may enter the run, and the run's taint after it."""
        run.calls += 1
        call_id = f"c{run.calls}"
        handled = results_.handle(result.content, result.structured_content,
                                  tool_names=self._known_tool_names(), listed_hosts=self._listed())
        # D10: the owner's class for this tool's results; never what the server says about them
        sensitivity = (record.get("policy") or {}).get("result_sensitivity", results_.MOST_RESTRICTIVE)
        admitted = results_.admitted(sensitivity, run.sensitivity)
        source = f"mcp:{qname}"
        self._event("mcp_tool_result", {"tool": qname, "run": run.run_id, "call_id": call_id,
                                        "is_error": bool(result.is_error), "result_sensitivity": sensitivity,
                                        "run_sensitivity": run.sensitivity,
                                        "delivery": "admitted" if admitted else "withheld", **handled.trace})
        t = handled.trace
        audit_.record("mcp.result", {  # sizes, types and flags: no content, and no plain digest of it
            "tool": qname, "call_id": call_id, "is_error": bool(result.is_error), "bytes": t["bytes"],
            "shown_bytes": t["shown_bytes"], "truncated": t["truncated"], "content_types": t["content_types"],
            "non_text": len(t["non_text"]), "flags": t["flags"], "result_sensitivity": sensitivity,
            "run_sensitivity": run.sensitivity, "delivery": "admitted" if admitted else "withheld"}, decision=call_seq)
        if not admitted:
            reason = (f"{qname}: result withheld: its sensitivity is {sensitivity}, and this run is "
                      f"{run.sensitivity} (D10)")
            self._event("mcp_result_withheld", {"tool": qname, "run": run.run_id, "call_id": call_id,
                                                "result_sensitivity": sensitivity, "run_sensitivity": run.sensitivity})
            raise ResultWithheld(reason)
        if sensitivity == "LOCAL_ONLY":  # §3.4: private content this run now holds
            run.hold_private(handled.text)
        run.taint.append({"source": source, "call_id": call_id, "flags": handled.trace["flags"]})
        self._event("mcp_run_tainted", {**run.taint_state(), "source": source, "call_id": call_id,
                                        "flags": handled.trace["flags"]})
        return ToolResult(source, handled.text, bool(result.is_error), call_id, sensitivity, handled.truncated)

    # ---- closing -------------------------------------------------------------------------------------------

    def close(self) -> None:
        for conn in list(self._conns.values()):
            self._loop.call_soon_threadsafe(conn.closed.set)
        for conn in list(self._conns.values()):
            try:
                conn.task.result(15)
            except Exception:  # noqa: BLE001  (a server that died: nothing left to close)
                pass
        self._conns.clear()
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
