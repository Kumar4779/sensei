"""MCPShield (specs/mcpshield.md): the security layer for Sensei's MCP tool use.

Slice 1 (#54): the shielded stdio client (shield.py), the pinned registry (registry.py), the minimal tool loop
(loop.py), and the owner's CLI (python -m sensei_core.mcp_shield).
"""

from sensei_core.mcp_shield.registry import Registry, RegistryError
from sensei_core.mcp_shield.shield import MCPShield, ShieldRefusal, ToolResult, ToolView

__all__ = ["MCPShield", "Registry", "RegistryError", "ShieldRefusal", "ToolResult", "ToolView"]
