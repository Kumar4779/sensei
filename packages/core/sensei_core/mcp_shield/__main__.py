"""The owner's side of MCPShield's registry: approval is a Sensei-side act, never a server's or the model's.

    python -m sensei_core.mcp_shield add-server ID -- COMMAND [ARGS...]   pin a stdio server (command, args, digest)
    python -m sensei_core.mcp_shield add-server ID --url URL              pin an HTTP server by its URL (§3.6; its
                                                                          origin must also be an egress.toml
                                                                          destination for backend mcp:ID)
    python -m sensei_core.mcp_shield discover ID                          connect, list its tools, record the diff
    python -m sensei_core.mcp_shield review [TOOL]                        what's pending, with lint findings
    python -m sensei_core.mcp_shield approve SERVER/TOOL [--ack CODE ...] approve the pinned definition (D9: every
                                                                          lint finding acknowledged by its code)
    python -m sensei_core.mcp_shield set-policy SERVER/TOOL [--tier T] [--sensitivity C ...]
                                     [--constraint ARG=JSON ...] [--on-violation deny|gate]
                                     [--result-sensitivity C] [--max-argument-bytes N]
                                                                          a tool's policy (§3.2): its tier, the
                                                                          sensitivity classes it accepts, argument
                                                                          constraints, and the class of its results
                                                                          (D10); owner-assigned, audited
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
    a = sub.add_parser("add-server", help="pin a stdio server (ID -- COMMAND [ARGS...]) or an HTTP one (ID --url URL)")
    a.add_argument("id")
    a.add_argument("--url", help="an HTTP server's URL (slice 5)")
    a.add_argument("--replace", action="store_true", help="re-pin a changed server (its tools return to review)")
    d = sub.add_parser("discover", help="connect to a pinned server and record its tools")
    d.add_argument("id")
    r = sub.add_parser("review", help="tools awaiting review, with their pinned text and lint findings")
    r.add_argument("tool", nargs="?")
    p = sub.add_parser("approve", help="approve a tool's current, pinned definition")
    p.add_argument("tool")
    p.add_argument("--ack", action="append", default=[], help="a lint finding's code, typed (repeat for each)")
    sp = sub.add_parser("set-policy", help="set a tool's tier, sensitivity classes and argument constraints")
    sp.add_argument("tool")
    sp.add_argument("--tier", choices=("read", "reversible", "irreversible"))
    sp.add_argument("--sensitivity", action="append", choices=("API_OK", "LOCAL_ONLY"))
    sp.add_argument("--constraint", action="append", default=[], metavar="ARG=JSON",
                    help='e.g. path=\'{"path_roots": ["~/notes"]}\' (repeat per argument)')
    sp.add_argument("--on-violation", choices=("deny", "gate"))
    sp.add_argument("--result-sensitivity", choices=("API_OK", "LOCAL_ONLY"),
                    help="the class of the tool's results (D10; default LOCAL_ONLY, the most restrictive)")
    sp.add_argument("--max-argument-bytes", type=int, help="the tool's argument volume cap (§3.4; default 16384)")
    v = sub.add_parser("revoke", help="revoke a tool")
    v.add_argument("tool")
    sub.add_parser("list", help="servers and tools with their states")
    args = ap.parse_args(argv)
    reg = Registry(home())
    try:
        if args.cmd == "add-server":
            if args.url and command:
                raise RegistryError("give an HTTP server's --url, or a stdio server's command after --, not both")
            if args.url:
                print(json.dumps(reg.add_http_server(args.id, args.url, replace=args.replace), indent=2))
            elif not command:
                raise RegistryError("give the server's command after --, or --url for an HTTP server")
            else:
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
        elif args.cmd == "set-policy":
            current = dict(reg.tool(args.tool).get("policy") or {})
            if args.tier:
                current["tier"] = args.tier
            if args.sensitivity:
                current["sensitivity"] = args.sensitivity
            if args.on_violation:
                current["on_violation"] = args.on_violation
            if args.result_sensitivity:
                current["result_sensitivity"] = args.result_sensitivity
            if args.max_argument_bytes is not None:
                current["max_argument_bytes"] = args.max_argument_bytes
            if args.constraint:
                cons = dict(current.get("constraints", {}))
                for item in args.constraint:
                    arg, _, raw = item.partition("=")
                    try:
                        cons[arg] = json.loads(raw)
                    except ValueError:
                        raise RegistryError(f"--constraint {arg}: not JSON") from None
                current["constraints"] = cons
            t = reg.set_policy(args.tool, current)
            print(json.dumps(t["policy"], indent=2))
        elif args.cmd == "revoke":
            print(f"revoked {reg.revoke(args.tool)['qname']}")
        else:
            data = reg.load()
            for sid, s in sorted(data["servers"].items()):
                print(f"server {sid}: http {s['url']}" if s["transport"] == "http" else
                      f"server {sid}: {s['transport']} {s['command']} {' '.join(s['args'])}  {s['executable_sha256']}")
            for q, t in sorted(data["tools"].items()):
                pol, prob = t.get("policy") or {}, t.get("probation") or {}
                status = ("graduated" if prob.get("graduated_at") else f"probation {prob.get('calls', 0)}/5") if prob else ""
                print(f"  {q:40} {t['state']:10} {pol.get('tier', '-'):12} {','.join(pol.get('sensitivity', [])):10} "
                      f"results:{pol.get('result_sensitivity', 'LOCAL_ONLY') if pol else '-':11} {status:14} {t['digest']}")
    except RegistryError as e:
        raise SystemExit(str(e)) from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
