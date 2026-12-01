"""Argument constraints (specs/mcpshield.md §3.2, slice 2): checked in code, never by asking the model.

Per argument, any of:
  enum           the value is one of these
  pattern        the value is a string matching this regex in full
  max_length     the value (as text) is at most this long
  path_roots     the value is a path that, expanded, made absolute and with symlinks resolved, sits under one of
                 these roots (resolved the same way): `..` and symlinks can't climb out
  allowed_hosts  the value is a host, or a URL whose host, in this list (case-insensitive, exact)
  fixed          the value is exactly this, and must be present

An argument a call leaves out breaks no rule but `fixed` (nothing of it is sent). A violation names the argument and
the rule, never the value, so it can be traced (§3.5).
"""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any


def _resolved(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def _under(path: str, roots: list[str]) -> bool:
    p = _resolved(path)
    for root in roots:
        r = _resolved(root)
        if p == r or p.startswith(r.rstrip(os.sep) + os.sep):
            return True
    return False


def _host(value: str) -> str:
    return (urllib.parse.urlsplit(value).hostname or "") if "://" in value else value.strip().lower().rstrip(".")


def check(constraints: dict[str, dict[str, Any]], arguments: dict[str, Any]) -> list[dict[str, str]]:
    """Every rule the arguments break: [{"argument", "rule"}], in a stable order."""
    violations: list[dict[str, str]] = []
    for arg in sorted(constraints):
        rules = constraints[arg]
        if arg not in arguments:
            if "fixed" in rules:
                violations.append({"argument": arg, "rule": "fixed"})
            continue
        value = arguments[arg]
        text = value if isinstance(value, str) else None
        for rule in sorted(rules):
            want = rules[rule]
            ok = True
            if rule == "enum":
                ok = value in want
            elif rule == "fixed":
                ok = value == want
            elif rule == "pattern":
                ok = text is not None and re.fullmatch(want, text) is not None
            elif rule == "max_length":
                ok = len(text if text is not None else str(value)) <= want
            elif rule == "path_roots":
                ok = text is not None and _under(text, want)
            elif rule == "allowed_hosts":
                ok = text is not None and _host(text) in {h.lower() for h in want}
            if not ok:
                violations.append({"argument": arg, "rule": rule})
    return violations
