"""The owner's side of MCPShield's registry: approval is a Sensei-side act, never a server's or the model's.

    python -m sensei_core.mcp_shield add-server ID -- COMMAND [ARGS...]   pin a stdio server (command, args, digest)
    python -m sensei_core.mcp_shield discover ID                          connect, list its tools, record the diff
    python -m sensei_core.mcp_shield review [TOOL]                        what's pending, with lint findings
    python -m sensei_core.mcp_shield approve SERVER/TOOL [--ack CODE ...] approve the pinned definition (D9: every
                                                                          lint finding acknowledged by its code)
    python -m sensei_core.mcp_shield revoke SERVER/TOOL
    python -m sensei_core.mcp_shield list                                 servers and tools, with their states

The registry lives in <SENSEI_HOME>/mcp/ (D3).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from sensei_core.mcp_shield.registry import Registry, RegistryError


def home() -> Path:
    return Path(os.environ.get("SENSEI_HOME", Path.home() / ".sensei"))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="python -m sensei_core.mcp_shield", description="MCPShield's registry.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add-server", help="pin a stdio server: ID -- COMMAND [ARGS...]")
    a.add_argument("id")
    a.add_argument("--replace", action="store_true", help="re-pin a changed server (its tools return to review)")
    d = sub.add_parser("discover", help="connect to a pinned server and record its tools")
    d.add_argument("id")
    r = sub.add_parser("review", help="tools awaiting review, with their pinned text and lint findings")
    r.add_argument("tool", nargs="?")
    p = sub.add_parser("approve", help="approve a tool's current, pinned definition")
    p.add_argument("tool")
    p.add_argument("--ack", action="append", default=[], help="a lint finding's code, typed (repeat for each)")
    v = sub.add_parser("revoke", help="revoke a tool")
    v.add_argument("tool")
    sub.add_parser("list", help="servers and tools with their states")
    args = ap.parse_args(argv)
    reg = Registry(home())
    try:
        if args.cmd == "add-server":
            if not command:
                raise RegistryError("give the server's command after --")
            print(json.dumps(reg.add_server(args.id, command[0], command[1:], replace=args.replace), indent=2))
        elif args.cmd == "discover":
            from sensei_core.mcp_shield.shield import MCPShield, ShieldRefusal

            with MCPShield(reg) as shield:
                try:
                    events = shield.connect(args.id)
                except ShieldRefusal as e:
                    raise RegistryError(e.reason) from None
            print(json.dumps(events, indent=2) if events else "no changes")
        elif args.cmd == "review":
            tools = reg.load()["tools"]
            pending = [t for q, t in sorted(tools.items()) if (args.tool in (None, q)) and not reg.callable(t)]
            for t in pending:
                print(f"== {t['qname']}  [{t['state']}]  {t['digest']}")
                if t.get("changed_fields"):
                    print(f"   changed: {', '.join(t['changed_fields'])}")
                print(f"   the model would see: {t['shown_description']!r}")
                print(f"   input schema: {json.dumps(t['definition'].get('inputSchema', {}), sort_keys=True)}")
                for f in t["lint"]:
                    print(f"   LINT {f['code']}: {f['detail']}")
            if not pending:
                print("nothing awaiting review")
        elif args.cmd == "approve":
            t = reg.approve(args.tool, args.ack)
            print(f"approved {t['qname']} at {t['approved_digest']}")
        elif args.cmd == "revoke":
            print(f"revoked {reg.revoke(args.tool)['qname']}")
        else:
            data = reg.load()
            for sid, s in sorted(data["servers"].items()):
                print(f"server {sid}: {s['transport']} {s['command']} {' '.join(s['args'])}  {s['executable_sha256']}")
            for q, t in sorted(data["tools"].items()):
                print(f"  {q:40} {t['state']:10} {t['digest']}")
    except RegistryError as e:
        raise SystemExit(str(e)) from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
