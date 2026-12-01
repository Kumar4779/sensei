"""MCPShield (specs/mcpshield.md): the security layer for Sensei's MCP tool use.

Slice 1 (#54): the shielded stdio client (shield.py), the pinned registry (registry.py), the minimal tool loop
(loop.py), and the owner's CLI (python -m sensei_core.mcp_shield). Slice 2 (#56): per-tool policy through the
PermissionGate (policy.py). Slice 3 (#58): result handling, result sensitivity (D10), run taint (D4) and the
propose-only memory path (results.py, shield.py, loop.py).
"""

from sensei_core.mcp_shield.registry import Registry, RegistryError
from sensei_core.mcp_shield.shield import MCPShield, ResultWithheld, ShieldRefusal, ShieldRun, ToolResult, ToolView

__all__ = ["MCPShield", "Registry", "RegistryError", "ResultWithheld", "ShieldRefusal", "ShieldRun", "ToolResult",
           "ToolView"]
