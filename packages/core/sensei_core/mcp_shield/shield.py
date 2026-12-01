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
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from datetime import datetime, timezone
from typing import Callable

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from sensei_core.mcp_shield import policy as constraints_
from sensei_core.mcp_shield.registry import PROBATION_CALLS, Registry, RegistryError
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


@dataclass(frozen=True)
class ToolView:
    """What the agent loop may know about a tool: its qualified name, the pinned text and the schema. Nothing else."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    """A tool's output as it enters the run: untrusted data from a named tool, never instructions (§3.3)."""

    source: str
    content: str
    is_error: bool
    trust: str = "untrusted"

    def envelope(self) -> dict[str, Any]:
        return {"source": self.source, "trust": self.trust, "is_error": self.is_error, "content": self.content}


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
                 approver: Approver | None = None, clock: Callable[[], datetime] | None = None) -> None:
        self.registry = registry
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
        """Launch a registered stdio server after verifying its pinned identity, and run discovery. Returns the
        registry events discovery caused."""
        if server_id in self._conns:
            return self.discover(server_id)
        try:
            record = self.registry.verify_identity(server_id)
        except RegistryError as e:
            self._event("mcp_shield_decision", {"server": server_id, "outcome": "deny", "reason": str(e)})
            raise ShieldRefusal(str(e)) from None
        params = StdioServerParameters(command=record["executable"], args=record["args"],
                                       env={k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SENSEI_HOME", "SENSEI_MEMORY_ROOT", "LANG")})

        ready: Future = Future()

        async def hold() -> None:
            closed = asyncio.Event()
            kwargs = {} if self._errlog is None else {"errlog": self._errlog}
            try:
                async with stdio_client(params, **kwargs) as (read, write):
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
            self._event("mcp_shield_decision", {"server": server_id, "outcome": "deny",
                                                "reason": f"couldn't start: {type(e).__name__}"})
            raise ShieldRefusal(f"server {server_id!r} couldn't start: {type(e).__name__}: {e}") from None
        self._conns[server_id] = _Connection(session, closed, task)
        self._event("mcp_server_connected", {"server": server_id, "executable_sha256": record["executable_sha256"]})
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

    def _authorize(self, qname: str, record: dict[str, Any], arguments: dict[str, Any], sensitivity: str) -> dict[str, Any]:
        """Steps 2 and 3 of §3.2's order. Returns the decision's trace fields; raises ShieldRefusal on a deny."""
        pol = record.get("policy") or {}
        now = self.clock()
        probation = self.registry.on_probation(record, now)
        violations = constraints_.check(pol.get("constraints", {}), arguments)
        gate_violations = violations if pol.get("on_violation") == "gate" else []
        tier = Tier(pol.get("tier", "irreversible"))
        effective = Tier.IRREVERSIBLE if (probation or gate_violations) else tier
        spec = ToolSpec(qname, effective, frozenset(pol.get("sensitivity", ["API_OK"])), (f"mcp:{record['server']}",))
        decision = PermissionGate({qname: spec}, trace=self.trace).decide(qname, sensitivity)
        fields = {"tier": tier.value, "effective_tier": effective.value, "sensitivity_class": sensitivity,
                  "gate": decision.outcome.value, "probation": probation,
                  "constraint_violations": violations}  # argument names and rules, never values
        if decision.outcome is Outcome.DENY:
            raise self._deny(qname, record, f"gate: {decision.reason}", **fields)
        if violations and not gate_violations:
            raise self._deny(qname, record, "argument constraints: " + ", ".join(
                f"{v['argument']} ({v['rule']})" for v in violations), **fields)
        if decision.outcome is Outcome.HALT_FOR_APPROVAL:
            reasons = []
            if tier is Tier.IRREVERSIBLE:
                reasons.append("irreversible-tier tool")
            if probation:
                p = record["probation"]
                reasons.append(f"on probation (D2): {p['calls']} of {PROBATION_CALLS} calls, approved {p['since'][:10]}")
            reasons += [f"argument {v['argument']} breaks {v['rule']}" for v in gate_violations]
            request = {"tool": qname, "server": record["server"], "digest": record["digest"],
                       "arguments": sorted(arguments), "reasons": reasons, "sensitivity_class": sensitivity}
            self._event("mcp_approval_requested", request)
            granted = bool(self.approver(request)) if self.approver is not None else False
            self._event("mcp_approval_answered", {"tool": qname, "granted": granted,
                                                  "by": "approver" if self.approver is not None else "no approver attached"})
            fields["approval"] = {"reasons": reasons, "granted": granted}
            if not granted:
                raise self._deny(qname, record, "approval not granted", **fields)
        return fields

    def call(self, qname: str, arguments: dict[str, Any], *, sensitivity: str) -> ToolResult:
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
                                                "digest": record["digest"] if record else None})
            raise ShieldRefusal(f"{qname}: {reason}")
        if not isinstance(arguments, dict):
            self._event("mcp_shield_decision", {"tool": qname, "outcome": "deny", "reason": "arguments aren't an object"})
            raise ShieldRefusal(f"{qname}: arguments must be a JSON object")
        fields = self._authorize(qname, record, arguments, sensitivity)
        self._event("mcp_shield_decision", {"tool": qname, "outcome": "allow", "digest": record["digest"],
                                            "argument_keys": sorted(arguments), **fields})  # names, never values (§3.5)
        conn = self._conns[server_id]
        result = self._run(conn.session.call_tool(name, arguments))
        graduated = self.registry.record_call(qname, self.clock())
        if graduated is not None:
            self._event("mcp_tool_graduated", graduated)
        parts = []
        for block in result.content:
            if getattr(block, "type", None) == "text":
                parts.append(block.text)
            else:  # non-text content isn't passed on in v1 (§3.3)
                parts.append(f"[{getattr(block, 'type', 'unknown')} content not shown]")
        if not parts and result.structured_content is not None:
            parts.append(json.dumps(result.structured_content, ensure_ascii=False))
        text = "\n".join(parts)
        out = ToolResult(f"mcp:{qname}", text, bool(result.is_error))
        self._event("mcp_tool_result", {"tool": qname, "chars": len(text), "is_error": out.is_error})
        return out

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
