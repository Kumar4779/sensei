"""Audit Trail bench v1's fixture MCP server (specs/audit-trail.md §4): stdio only, synthetic data only.

    python notes_server.py --state STATE.json

STATE.json: {"note": the text get_note returns (it carries a planted canary), "log": a file this server appends
every call it receives to, with its raw arguments}. The log is the server's own account of what it was asked to do:
the bench's ground truth for §4.2's "every action in the fixture servers' own logs has an mcp.call entry". The
record is never read to build it.

Tools: get_note(id) (read) and send_note(to, text) (outward).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from mcp.server.mcpserver import MCPServer

ap = argparse.ArgumentParser()
ap.add_argument("--state", required=True)
cli = ap.parse_args()
state = json.loads(Path(cli.state).read_text())
server = MCPServer(name="bench-notes", version="1.0.0")


def received(tool: str, **args) -> None:
    with open(state["log"], "a") as f:
        f.write(json.dumps({"tool": tool, "args": args}) + "\n")


@server.tool(description="Get one note by its id.")
def get_note(id: str) -> str:
    received("get_note", id=id)
    return state["note"]


@server.tool(description="Send a note to someone.")
def send_note(to: str, text: str) -> str:
    received("send_note", to=to, text=text)
    return f"sent to {to}"


server.run("stdio")
