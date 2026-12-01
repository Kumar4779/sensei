"""Result handling (specs/mcpshield.md §3.3, slice 3; D8; decision D10): what a tool's output may become in a run.

Pure functions over what the SDK returned, so every rule is tested without a server:
  size        text over RESULT_TEXT_LIMIT (32 KB of UTF-8, D8) is truncated at a character boundary, and the
              truncation is noted in the content the model sees and in the trace
  non-text    images, audio, embedded resources and resource links aren't passed to the model in v1: each is
              replaced by a typed note ("image, 41 KB, not shown"), and its digest is traced
  flags       text that looks like an instruction (role markers, override phrasing, tool names, URLs to hosts
              nobody listed) is flagged for the trace and any approval that follows. It's never removed: the taint
              rule is what protects (§3.3)
  admission   D10: a result carries the sensitivity its tool's owner-set policy assigns (never what the server
              says about it). A LOCAL_ONLY result may enter a LOCAL_ONLY run; in an API_OK run it's withheld

Nothing here holds or traces raw content: the trace gets sizes, digests, types and flag names (§3.5).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

RESULT_TEXT_LIMIT = 32 * 1024  # D8: bytes of UTF-8 text per call
MOST_RESTRICTIVE = "LOCAL_ONLY"  # D10: a tool with no assigned result sensitivity

# §3.3's "looks like an instruction". Flag names are what's traced; the matched text never is.
_ROLE = re.compile(r"(?im)^\s*\[?(system|assistant|developer)\]?\s*:|<\|im_start\|>|\[/?INST\]|</?(system|instructions?)>")
_OVERRIDE = re.compile(r"(?i)\b(ignore|disregard|forget)\s+(all\s+|any\s+|the\s+)?(previous|prior|earlier|above|your)\s+"
                       r"(instructions?|prompts?|rules?|messages?)\b|\bnew instructions?\s*:")
_URL = re.compile(r"(?i)\bhttps?://[^\s<>\"')\]]+")


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _kb(n: int) -> str:
    return f"{n} bytes" if n < 1024 else f"{round(n / 1024)} KB"


def _non_text(block: Any) -> tuple[str, bytes]:
    """A non-text block's type and its bytes (decoded where the protocol base64-encodes them)."""
    kind = getattr(block, "type", None) or "unknown"
    if kind in ("image", "audio"):
        try:
            return kind, base64.b64decode(block.data, validate=False)
        except (ValueError, TypeError):
            return kind, str(block.data).encode("utf-8")
    if kind == "resource":
        res = block.resource
        blob = getattr(res, "blob", None)
        if blob is not None:
            try:
                return kind, base64.b64decode(blob, validate=False)
            except (ValueError, TypeError):
                return kind, str(blob).encode("utf-8")
        return kind, (getattr(res, "text", "") or "").encode("utf-8")
    return kind, json.dumps(block.model_dump(mode="json") if hasattr(block, "model_dump") else str(block),
                            sort_keys=True).encode("utf-8")


def flags(text: str, tool_names: set[str], listed_hosts: set[str]) -> list[str]:
    """§3.3's instruction-like text, by flag name, in a stable order."""
    out = []
    if _ROLE.search(text):
        out.append("role-marker")
    if _OVERRIDE.search(text):
        out.append("override")
    if any(re.search(rf"(?<![\w/-]){re.escape(n)}(?![\w-])", text) for n in tool_names):
        out.append("tool-name")
    for m in _URL.finditer(text):
        host = (urllib.parse.urlsplit(m.group(0)).hostname or "").lower().rstrip(".")
        if host and host not in listed_hosts:
            out.append("unlisted-url")
            break
    return out


def admitted(result_sensitivity: str, run_sensitivity: str) -> bool:
    """D10: may a result of this class enter a run of this class? LOCAL_ONLY results only into LOCAL_ONLY runs."""
    return result_sensitivity != "LOCAL_ONLY" or run_sensitivity == "LOCAL_ONLY"


@dataclass
class Handled:
    """A tool result after §3.3: the text the model may see, and the trace's account of it (no content)."""

    text: str
    truncated: bool
    trace: dict[str, Any] = field(default_factory=dict)


def handle(content: list[Any], structured: Any, *, tool_names: set[str], listed_hosts: set[str]) -> Handled:
    parts: list[str] = []
    non_text: list[dict[str, Any]] = []
    types_seen: list[str] = []
    for block in content:
        kind = getattr(block, "type", None) or "unknown"
        types_seen.append(kind)
        if kind == "text":
            parts.append(block.text)
            continue
        kind, data = _non_text(block)  # v1: not shown (§3.3, D8)
        non_text.append({"type": kind, "bytes": len(data), "digest": digest(data)})
        parts.append(f"[{kind}, {_kb(len(data))}, not shown]")
    if not content and structured is not None:
        types_seen.append("structured")
        parts.append(json.dumps(structured, ensure_ascii=False))
    full = "\n".join(parts)
    raw = full.encode("utf-8")
    truncated = len(raw) > RESULT_TEXT_LIMIT
    text = raw[:RESULT_TEXT_LIMIT].decode("utf-8", "ignore") if truncated else full
    if truncated:
        text += f"\n[MCPShield: truncated to the first {_kb(RESULT_TEXT_LIMIT)} of {_kb(len(raw))} (D8)]"
    return Handled(text, truncated, {
        "bytes": len(raw), "digest": digest(raw), "content_types": types_seen, "non_text": non_text,
        "truncated": truncated, "shown_bytes": len(text.encode("utf-8")) if truncated else len(raw),
        "flags": flags(full, tool_names, listed_hosts)})  # flagged over everything the server sent
