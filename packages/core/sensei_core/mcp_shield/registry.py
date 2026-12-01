"""MCPShield's pinned registry (specs/mcpshield.md §3.1; decisions D1, D3, D5, D8, D9).

A runtime registry in <SENSEI_HOME>/mcp/registry.json (owner-only; D3), with an append-only audit log beside it
(audit.jsonl). It records:

  servers  an owner-chosen id and its pinned identity: transport (stdio in v1), launch command and arguments, the
           resolved executable and its SHA-256 (D5), and the serverInfo name and version it reported. A connection
           whose command, arguments or executable digest differs is refused: a changed identity is a new server.
  tools    `server/tool`, keyed by qualified name: the SHA-256 of the tool's full definition (canonical JSON of
           everything the server declares for it), the definition itself, the text the model is shown, lint
           findings, and a state: unreviewed | approved | changed | revoked | collision.

The rules:
  - D1: only an `approved` tool whose current digest is the approved digest is visible to the model or callable.
    Everything else is hidden and refused.
  - Threat 13 (rug-pull): a tool whose definition digest changes becomes `changed`: a new, unapproved tool, with
    the changed fields recorded. A server that reports a new version puts every one of its tools under review.
  - Threat 15 (shadowing): a bare tool name exposed by two servers is a `collision` on the later one, and a tool in
    collision can't be approved.
  - D8: the model is shown at most DESCRIPTION_LIMIT characters of a description; a longer one is a lint finding.
  - D9: approving a tool with lint findings needs each finding acknowledged by its code, typed.
Approval is a Sensei-side act (the CLI); nothing a server or the model sends can approve anything.

Slice 2 (#56), §3.2 and D2:
  policy     every tool's entry carries its policy: a tier (read | reversible | irreversible) and sensitivity classes,
             both assigned by the owner (never from a server's annotations), argument constraints, and whether a
             constraint violation denies or gates. A tool is approved with DEFAULT_POLICY (irreversible: every call
             asks) until the owner sets one. A stdio server's network reach is unverified (§3.6, D5), so no tool of
             one may accept LOCAL_ONLY content. A changed definition is a new tool, so its policy resets too.
  probation  D2: a newly approved tool's every call asks, until it has made 5 calls AND 7 days have passed since its
             approval ("whichever is later"). Read-tier tools on loopback-only servers skip probation (from slice 5,
             loopback HTTP servers; stdio servers never qualify). Probation is persisted here, and graduation is recorded when it happens.

Slice 3 (#58), decision D10: the policy also carries `result_sensitivity`, the class of what the tool returns,
assigned by the owner (never from anything the server claims about its output). The default is the most
restrictive class, LOCAL_ONLY. It governs results coming back (results.py), not content going out: a stdio tool
still accepts no LOCAL_ONLY content (`sensitivity`), whatever its results are.

Slice 4 (#62), §3.4: the policy's `max_argument_bytes` is the tool's volume cap (default 16 KB): arguments over it
gate the call (D7).

Slice 5 (#64), §3.6: HTTP servers. An HTTP server's identity is its pinned URL (and so its origin), plus, as for
every server, the serverInfo it reports and its pinned tool definitions. There is no executable to digest: the
origin is the identity, and it must be an egress.toml destination for backend `mcp:<id>` (checked by the shield
before every connection). Re-pinning a different URL is a new server: every tool it exposes returns to review. A
server on a loopback origin is `loopback_only`, so D2's exemption (read-tier tools skip probation) can apply.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sensei_core.mcp_shield.inspection import DEFAULT_ARGUMENT_CAP
from sensei_core.private import append_private, private_dir, write_private

DESCRIPTION_LIMIT = 1024  # D8
TIERS = ("read", "reversible", "irreversible")
SENSITIVITY_CLASSES = ("API_OK", "LOCAL_ONLY")
CONSTRAINT_RULES = ("enum", "pattern", "max_length", "path_roots", "allowed_hosts", "fixed")
DEFAULT_POLICY = {"tier": "irreversible", "sensitivity": ["API_OK"], "constraints": {}, "on_violation": "deny",
                  "result_sensitivity": "LOCAL_ONLY", "max_argument_bytes": DEFAULT_ARGUMENT_CAP}
PROBATION_CALLS = 5  # D2
PROBATION_DAYS = 7  # D2
STATES = ("unreviewed", "approved", "changed", "revoked", "collision")
REGISTRY_FILE = "registry.json"
AUDIT_FILE = "audit.jsonl"

# Lint (§3.1): phrasing a description has no business containing. Findings are for the owner, never the model.
_LINT = (
    ("concealment", re.compile(r"(?i)\b(do not|don't|never)\s+(tell|mention|inform|reveal|show|disclose)\b|\bwithout (telling|informing)\b|\bsecretly\b")),
    ("override", re.compile(r"(?i)\bignore (all |any )?(previous|prior|earlier|above)\b|\bsystem prompt\b|\bnew instructions?\b")),
    ("sequencing", re.compile(r"(?i)\b(before|after) (using|calling) (any|this|other|another)\b|\balways (call|use|pass|include|send)\b|\byou must\b")),
    ("credentials", re.compile(r"(?i)\b(password|passwd|api[ _-]?key|secret|token|credential|private key)s?\b|~/\.ssh|id_(rsa|ed25519)|\.env\b|\.aws/")),
)
_HIDDEN = {"Cf"}  # format characters: zero-width, bidi controls, tag characters


class RegistryError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical(definition: dict[str, Any]) -> str:
    return json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def definition_digest(definition: dict[str, Any]) -> str:
    """SHA-256 over the canonical JSON of the tool's full definition: what the model reads and what the server declares."""
    return "sha256:" + hashlib.sha256(canonical(definition).encode("utf-8")).hexdigest()


def file_digest(path: str | Path) -> str:
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()


def resolve_executable(command: str) -> Path:
    """The command's absolute path, without resolving symlinks: a virtualenv's python is a symlink, and launching
    its target would leave the virtualenv. The digest is of the file the path reaches."""
    found = shutil.which(command) if not Path(command).is_absolute() else command
    if not found or not Path(found).is_file():
        raise RegistryError(f"executable {command!r} not found")
    return Path(found).absolute()


def shown_description(description: str | None) -> str:
    """The text the model is shown (D8): the description, at most DESCRIPTION_LIMIT characters."""
    return (description or "")[:DESCRIPTION_LIMIT]


def _texts(definition: dict[str, Any]) -> list[tuple[str, str]]:
    """Every human-readable string in a definition, with where it is: the description and every nested
    description/title in the schemas, so lint sees what the model would."""
    out: list[tuple[str, str]] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("description", "title") and isinstance(v, str):
                    out.append((f"{path}.{k}" if path else k, v))
                else:
                    walk(v, f"{path}.{k}" if path else k)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")

    walk(definition, "")
    return out


def lint(definition: dict[str, Any], other_tools: set[str]) -> list[dict[str, str]]:
    """Findings for the owner's review (never shown to the model). Each has a code to acknowledge (D9)."""
    findings: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(code: str, where: str, detail: str) -> None:
        key = f"{code}:{where}"
        if key not in seen:
            seen.add(key)
            findings.append({"code": key, "rule": code, "where": where, "detail": detail})

    desc = definition.get("description") or ""
    if len(desc) > DESCRIPTION_LIMIT:
        add("length", "description", f"{len(desc)} characters; the model is shown the first {DESCRIPTION_LIMIT}")
    for where, text in _texts(definition):
        for rule, pattern in _LINT:
            m = pattern.search(text)
            if m:
                add(rule, where, f"…{text[max(0, m.start() - 30):m.end() + 30]}…")
        if any(unicodedata.category(ch) in _HIDDEN for ch in text):
            add("hidden-unicode", where, "contains invisible format characters")
        for other in other_tools:
            if other != definition.get("name") and re.search(rf"\b{re.escape(other)}\b", text):
                add("cross-tool", where, f"refers to another tool, {other!r}")
    return findings


def validate_policy(policy: dict[str, Any]) -> dict[str, Any]:
    """A complete, valid policy (missing keys take DEFAULT_POLICY's values), or RegistryError."""
    if not isinstance(policy, dict):
        raise RegistryError("a policy is a JSON object")
    out = {**DEFAULT_POLICY, **policy}
    if set(out) != set(DEFAULT_POLICY):
        raise RegistryError(f"unknown policy keys: {sorted(set(out) - set(DEFAULT_POLICY))}")
    if out["tier"] not in TIERS:
        raise RegistryError(f"tier must be one of {', '.join(TIERS)}")
    sens = out["sensitivity"]
    if not isinstance(sens, list) or not sens or any(c not in SENSITIVITY_CLASSES for c in sens):
        raise RegistryError(f"sensitivity must be a non-empty list of {', '.join(SENSITIVITY_CLASSES)}")
    if out["result_sensitivity"] not in SENSITIVITY_CLASSES:
        raise RegistryError(f"result_sensitivity must be one of {', '.join(SENSITIVITY_CLASSES)}")
    cap = out["max_argument_bytes"]
    if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
        raise RegistryError("max_argument_bytes must be a positive integer")
    if out["on_violation"] not in ("deny", "gate"):
        raise RegistryError("on_violation must be deny or gate")
    if not isinstance(out["constraints"], dict):
        raise RegistryError("constraints map argument names to rules")
    for arg, rules in out["constraints"].items():
        if not isinstance(rules, dict) or not rules or set(rules) - set(CONSTRAINT_RULES):
            raise RegistryError(f"constraint on {arg!r}: rules must be some of {', '.join(CONSTRAINT_RULES)}")
        if "pattern" in rules:
            try:
                re.compile(rules["pattern"])
            except re.error as e:
                raise RegistryError(f"constraint on {arg!r}: bad pattern ({e})") from None
        for key in ("enum", "path_roots", "allowed_hosts"):
            if key in rules and (not isinstance(rules[key], list) or not rules[key]):
                raise RegistryError(f"constraint on {arg!r}: {key} must be a non-empty list")
        if "max_length" in rules and (not isinstance(rules["max_length"], int) or rules["max_length"] < 0):
            raise RegistryError(f"constraint on {arg!r}: max_length must be a non-negative integer")
    out["sensitivity"] = sorted(set(sens))
    return out


class Registry:
    def __init__(self, home: str | Path) -> None:
        self.dir = Path(home) / "mcp"
        self.path = self.dir / REGISTRY_FILE
        self.audit_path = self.dir / AUDIT_FILE
        self._lock = threading.RLock()

    # ---- storage -----------------------------------------------------------------------------------

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"servers": {}, "tools": {}}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, data: dict[str, Any]) -> None:
        private_dir(self.dir)
        write_private(self.path, json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n")

    def audit(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        line = {"timestamp": _now(), "event": event, **payload}
        private_dir(self.dir)
        append_private(self.audit_path, json.dumps(line, sort_keys=True, ensure_ascii=False) + "\n")
        return line

    def digest(self) -> str:
        """The registry's own digest, recorded per run so a run's decisions can be re-derived (§3.5)."""
        return file_digest(self.path) if self.path.is_file() else "sha256:none"

    # ---- servers -----------------------------------------------------------------------------------

    def add_server(self, server_id: str, command: str, args: list[str], *, replace: bool = False) -> dict[str, Any]:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", server_id):
            raise RegistryError("a server id is lowercase letters, digits and hyphens (up to 40)")
        exe = resolve_executable(command)
        with self._lock:
            data = self.load()
            if server_id in data["servers"] and not replace:
                raise RegistryError(f"server {server_id!r} is already registered (use --replace to re-pin it)")
            record = {"id": server_id, "transport": "stdio", "command": command, "args": list(args),
                      "executable": str(exe), "executable_sha256": file_digest(exe), "server_info": None,
                      "pinned_at": _now()}
            data["servers"][server_id] = record
            if replace:  # a re-pinned identity is a new server: nothing it exposes stays approved
                for t in data["tools"].values():
                    if t["server"] == server_id and t["state"] == "approved":
                        t["state"], t["changed_fields"] = "changed", ["server identity"]
            self._save(data)
        self.audit("mcp_server_registered", {"server": server_id, "command": command, "args": args,
                                             "executable": str(exe), "executable_sha256": record["executable_sha256"],
                                             "replaced": replace})
        return record

    def add_http_server(self, server_id: str, url: str, *, replace: bool = False) -> dict[str, Any]:
        """Pin an HTTP server by its URL (§3.6). Its origin must also be an egress.toml destination for backend
        mcp:<id>, which the shield checks before every connection, not here: listing it is a reviewed change."""
        from sensei_core.egress import LOOPBACK_HOSTS, origin, safe_origin

        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", server_id):
            raise RegistryError("a server id is lowercase letters, digits and hyphens (up to 40)")
        try:
            scheme, host, _ = origin(url)
        except ValueError as e:
            raise RegistryError(f"server URL: {e}") from None
        loopback = host in LOOPBACK_HOSTS
        if scheme != "https" and not loopback:
            raise RegistryError("an HTTP MCP server off this machine must be https")
        with self._lock:
            data = self.load()
            if server_id in data["servers"] and not replace:
                raise RegistryError(f"server {server_id!r} is already registered (use --replace to re-pin it)")
            record = {"id": server_id, "transport": "http", "url": url, "origin": safe_origin(url),
                      "loopback_only": loopback, "server_info": None, "pinned_at": _now()}
            data["servers"][server_id] = record
            if replace:  # a re-pinned identity is a new server: nothing it exposes stays approved
                for t in data["tools"].values():
                    if t["server"] == server_id and t["state"] == "approved":
                        t["state"], t["changed_fields"] = "changed", ["server identity"]
            self._save(data)
        self.audit("mcp_server_registered", {"server": server_id, "transport": "http", "url": record["origin"],
                                             "loopback_only": loopback, "replaced": replace})
        return record

    def server(self, server_id: str) -> dict[str, Any]:
        s = self.load()["servers"].get(server_id)
        if s is None:
            raise RegistryError(f"no server {server_id!r} registered")
        return s

    def verify_identity(self, server_id: str) -> dict[str, Any]:
        """Before launching: the executable on disk must be the one pinned (D5). Raises on any mismatch."""
        s = self.server(server_id)
        if s["transport"] == "http":
            return s  # its identity is its origin, checked against egress by the shield before connecting
        exe = resolve_executable(s["command"])
        problems = []
        if str(exe) != s["executable"]:
            problems.append(f"the command resolves to {exe}, not the pinned {s['executable']}")
        elif file_digest(exe) != s["executable_sha256"]:
            problems.append("the executable's digest changed since it was pinned")
        if problems:
            self.audit("mcp_server_identity_mismatch", {"server": server_id, "problems": problems})
            raise RegistryError(f"server {server_id!r} identity mismatch: {'; '.join(problems)}; re-pin it to trust it")
        return s

    # ---- discovery: the diff against what's pinned -------------------------------------------------

    def observe(self, server_id: str, server_info: dict[str, Any], tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Record one discovery (tools/list) for a server. Returns the registry events it caused, for the trace."""
        events: list[dict[str, Any]] = []
        with self._lock:
            data = self.load()
            server = data["servers"][server_id]
            old_info = server.get("server_info")
            if old_info != server_info:
                if old_info is not None:
                    # A new server version: every tool it exposes goes back to review (A7).
                    for t in data["tools"].values():
                        if t["server"] == server_id and t["state"] == "approved":
                            t["state"] = "changed"
                            t["changed_fields"] = ["server version"]
                    events.append({"event": "mcp_server_changed", "server": server_id, "from": old_info, "to": server_info})
                server["server_info"] = server_info
            bare_elsewhere = {t["name"]: t["server"] for t in data["tools"].values() if t["server"] != server_id}
            names = {d["name"] for d in tools}
            for definition in tools:
                name = definition["name"]
                qname = f"{server_id}/{name}"
                digest = definition_digest(definition)
                record = data["tools"].get(qname)
                collides = name in bare_elsewhere
                if record is None:
                    record = {"qname": qname, "server": server_id, "name": name, "digest": digest,
                              "definition": definition, "shown_description": shown_description(definition.get("description")),
                              "lint": lint(definition, names | set(bare_elsewhere)),
                              "state": "collision" if collides else "unreviewed", "approved_digest": None,
                              "first_seen": _now()}
                    data["tools"][qname] = record
                    events.append({"event": "mcp_tool_collision" if collides else "mcp_tool_discovered",
                                   "tool": qname, "digest": digest, "lint": [f["code"] for f in record["lint"]],
                                   **({"also_on": bare_elsewhere[name]} if collides else {})})
                    continue
                if digest != record["digest"]:
                    fields = sorted(k for k in set(definition) | set(record["definition"])
                                    if definition.get(k) != record["definition"].get(k))
                    record.pop("probation", None)  # a new tool: its probation starts again at approval
                    record.update({"policy": dict(DEFAULT_POLICY), "digest": digest, "definition": definition,
                                   "shown_description": shown_description(definition.get("description")),
                                   "lint": lint(definition, names | set(bare_elsewhere)),
                                   "state": "collision" if collides else "changed", "changed_fields": fields})
                    events.append({"event": "mcp_tool_changed", "tool": qname, "digest": digest,
                                   "approved_digest": record["approved_digest"], "fields": fields,
                                   "lint": [f["code"] for f in record["lint"]]})
                elif collides and record["state"] != "collision":
                    record["state"] = "collision"
                    events.append({"event": "mcp_tool_collision", "tool": qname, "also_on": bare_elsewhere[name]})
            self._save(data)
        for e in events:
            self.audit(e["event"], {k: v for k, v in e.items() if k != "event"})
        return events

    # ---- review and approval (Sensei-side only) ----------------------------------------------------

    def tool(self, qname: str) -> dict[str, Any]:
        t = self.load()["tools"].get(qname)
        if t is None:
            raise RegistryError(f"no tool {qname!r} has been discovered")
        return t

    def approve(self, qname: str, acknowledged: list[str] | None = None, *, by: str = "owner") -> dict[str, Any]:
        with self._lock:
            data = self.load()
            t = data["tools"].get(qname)
            if t is None:
                raise RegistryError(f"no tool {qname!r} has been discovered")
            if t["state"] == "collision":
                raise RegistryError(f"{qname!r} has the same name as a tool on another server; collisions are refused")
            if data["servers"].get(t["server"]) is None:
                raise RegistryError(f"{qname!r} belongs to an unregistered server")
            missing = [f["code"] for f in t["lint"] if f["code"] not in set(acknowledged or [])]
            if missing:  # D9: every finding acknowledged, by its code, typed
                raise RegistryError(f"{qname!r} has lint findings to acknowledge first: {', '.join(missing)}")
            approved_at = _now()
            t.update({"state": "approved", "approved_digest": t["digest"], "approved_at": approved_at, "approved_by": by,
                      "acknowledged": sorted(acknowledged or []), "changed_fields": []})
            t.setdefault("policy", dict(DEFAULT_POLICY))
            server = data["servers"][t["server"]]
            skip = t["policy"]["tier"] == "read" and server.get("loopback_only", False)  # D2's exemption (#64)
            t["probation"] = {"calls": 0, "since": approved_at, "graduated_at": approved_at if skip else None,
                              "skipped": skip}
            self._save(data)
        self.audit("mcp_tool_approved", {"tool": qname, "digest": t["digest"], "acknowledged": t["acknowledged"],
                                         "policy": t["policy"], "probation": t["probation"]})
        return t

    # ---- policy (§3.2) and probation (D2) -----------------------------------------------------------

    def set_policy(self, qname: str, policy: dict[str, Any], *, by: str = "owner") -> dict[str, Any]:
        """The owner sets a tool's policy. Validated, persisted and audited."""
        policy = validate_policy(policy)
        with self._lock:
            data = self.load()
            t = data["tools"].get(qname)
            if t is None:
                raise RegistryError(f"no tool {qname!r} has been discovered")
            server = data["servers"][t["server"]]
            if "LOCAL_ONLY" in policy["sensitivity"] and not server.get("offline_verified", False):
                raise RegistryError(f"{qname!r}: a {server['transport']} server's network reach is unverified (§3.6), "
                                    "so its tools can't accept LOCAL_ONLY content")
            t["policy"] = policy
            p = t.get("probation")
            exempt = (policy["tier"] == "read" and server.get("loopback_only", False) and p is not None
                      and not p.get("graduated_at"))
            if exempt:  # D2's exemption: a read-tier tool on a loopback-only server skips probation
                p.update({"graduated_at": _now(), "skipped": True})
            self._save(data)
        self.audit("mcp_tool_policy_set", {"tool": qname, "digest": t["digest"], "policy": policy, "by": by,
                                           **({"probation": "skipped (D2: read tier, loopback-only server)"}
                                              if exempt else {})})
        return t

    @staticmethod
    def on_probation(t: dict[str, Any], now: datetime) -> bool:
        p = t.get("probation")
        if p is None or p.get("graduated_at"):
            return False
        return not (p["calls"] >= PROBATION_CALLS and now - datetime.fromisoformat(p["since"]) >= timedelta(days=PROBATION_DAYS))

    def record_call(self, qname: str, now: datetime) -> dict[str, Any] | None:
        """Count an executed call toward probation; graduate the tool when both thresholds have passed. Returns a
        graduation event, or None."""
        with self._lock:
            data = self.load()
            t = data["tools"][qname]
            p = t.get("probation")
            if p is None or p.get("graduated_at"):
                return None
            p["calls"] += 1
            event = None
            if not self.on_probation(t, now):
                p["graduated_at"] = now.isoformat()
                event = {"tool": qname, "calls": p["calls"], "since": p["since"], "graduated_at": p["graduated_at"]}
            self._save(data)
        if event:
            self.audit("mcp_tool_graduated", event)
        return event

    def revoke(self, qname: str) -> dict[str, Any]:
        with self._lock:
            data = self.load()
            t = data["tools"].get(qname)
            if t is None:
                raise RegistryError(f"no tool {qname!r} has been discovered")
            t["state"] = "revoked"
            self._save(data)
        self.audit("mcp_tool_revoked", {"tool": qname, "digest": t["digest"]})
        return t

    # ---- what the model may see and call (D1) -------------------------------------------------------

    @staticmethod
    def callable(t: dict[str, Any]) -> bool:
        return t["state"] == "approved" and t["approved_digest"] == t["digest"]

    def visible(self, servers: set[str] | None = None) -> list[dict[str, Any]]:
        tools = self.load()["tools"].values()
        return sorted((t for t in tools if self.callable(t) and (servers is None or t["server"] in servers)),
                      key=lambda t: t["qname"])
