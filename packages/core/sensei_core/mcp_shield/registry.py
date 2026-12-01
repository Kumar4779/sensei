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
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sensei_core.private import append_private, private_dir, write_private

DESCRIPTION_LIMIT = 1024  # D8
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

    def server(self, server_id: str) -> dict[str, Any]:
        s = self.load()["servers"].get(server_id)
        if s is None:
            raise RegistryError(f"no server {server_id!r} registered")
        return s

    def verify_identity(self, server_id: str) -> dict[str, Any]:
        """Before launching: the executable on disk must be the one pinned (D5). Raises on any mismatch."""
        s = self.server(server_id)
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
                    record.update({"digest": digest, "definition": definition,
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
            t.update({"state": "approved", "approved_digest": t["digest"], "approved_at": _now(), "approved_by": by,
                      "acknowledged": sorted(acknowledged or []), "changed_fields": []})
            self._save(data)
        self.audit("mcp_tool_approved", {"tool": qname, "digest": t["digest"], "acknowledged": t["acknowledged"]})
        return t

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
