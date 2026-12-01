"""Argument inspection (specs/mcpshield.md §3.4, slice 4; decision D7): what a call's arguments carry, checked in code.

Every string in the arguments is inspected, at any depth (dict values and keys, list items), and so are numbers (a
card number can arrive as an int). Each location has a path: `to`, `notes.items[2].body`, `meta.<key>` for a key.

  secret    the trace's own redaction patterns (trace._SECRET_PATTERNS: sk-, ghp_, AKIA, bearer tokens, password
            assignments), plus the provider format Sensei issues itself: its gateway's scoped tokens (sst_). A bearer
            token must look like one (16+ token characters, with a digit) so prose such as "a Bearer token in the
            header" isn't a hit
  canary    a planted value registered with the shield (Threat 1, defence 4), found anywhere in an argument
  private   any 32-character-or-longer run of text the run holds as private (its LOCAL_ONLY content, or memory
            entries recalled in it), in an argument to a tool that can send data outward
  personal  email addresses, phone numbers, and card-like numbers that pass a Luhn check
  volume    the arguments' total size (UTF-8 bytes of their JSON) over the tool's cap

D7: secret, canary and private hits deny, and no approver can pass them. Personal and volume hits gate. A hit is
{kind, path, rule}: never the value, which stays in this function's frame.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Iterator

from sensei_core.trace import _SECRET_PATTERNS

PRIVATE_WINDOW = 32  # §3.4: a 32-character-or-longer substring
DEFAULT_ARGUMENT_CAP = 16 * 1024  # bytes; the spec names a per-tool cap but no default (recorded as a spec silence)
CANARY_MIN = 8
DENY_KINDS = ("secret", "canary", "private")  # D7: unapprovable
GATE_KINDS = ("personal", "volume")  # D7: gate, showing the field

# The trace's redaction patterns, named for the hit's rule. The bearer pattern is the trace's, made stricter for a
# deny: the trace redacts any word after "Bearer", which would deny ordinary prose.
_TRACE_RULES = ("sk-key", "github-token", "aws-access-key", "bearer-token", "password-assignment")
assert len(_TRACE_RULES) == len(_SECRET_PATTERNS), "name every trace redaction pattern"
_SECRETS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (rule, re.compile(r"\bBearer\s+(?=[A-Za-z0-9._~+/=\-]*\d)[A-Za-z0-9._~+/=\-]{16,}") if rule == "bearer-token" else p)
    for rule, p in zip(_TRACE_RULES, _SECRET_PATTERNS)) + (
    ("sensei-token", re.compile(r"\bsst_[0-9a-f]{12}_[A-Za-z0-9_-]{43}")),
)
_EMAIL = re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
_CARD = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])")
_PHONE = re.compile(r"(?<![\w+(])(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,4}\)[ .-]?|\d{2,4}[ .-])\d{3,4}[ .-]\d{3,4}(?!\w)")


@dataclass(frozen=True)
class Hit:
    kind: str  # secret | canary | private | personal | volume
    path: str  # where, e.g. notes.items[0].body; "(all arguments)" for volume
    rule: str  # which pattern or limit, e.g. email, sk-key, canary

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


def luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def walk(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """Every inspectable text in a JSON value, with its path."""
    if isinstance(value, dict):
        for k, v in value.items():
            child = f"{path}.{k}" if path else str(k)
            yield f"{path}.<key>" if path else "<key>", str(k)
            yield from walk(v, child)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            yield from walk(v, f"{path}[{i}]")
    elif isinstance(value, str):
        yield path, value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield path, str(value)


class PrivateIndex:
    """The run's private text, as the set of its 32-character windows: an argument holding any one of them holds a
    32-character substring of private content. Held in memory for the run, never traced (§3.4)."""

    def __init__(self) -> None:
        self._windows: set[str] = set()

    def add(self, text: str) -> None:
        if isinstance(text, str):
            self._windows.update(text[i:i + PRIVATE_WINDOW] for i in range(len(text) - PRIVATE_WINDOW + 1))

    def __bool__(self) -> bool:
        return bool(self._windows)

    def found_in(self, text: str) -> bool:
        return any(text[i:i + PRIVATE_WINDOW] in self._windows for i in range(len(text) - PRIVATE_WINDOW + 1))


def _personal(text: str) -> list[str]:
    rules = []
    if _EMAIL.search(text):
        rules.append("email")
    masked = text
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19:
            if luhn(digits):
                rules.append("card-number")
            masked = masked.replace(m.group(0), " " * len(m.group(0)))  # card-shaped digits are never a phone
    for m in _PHONE.finditer(masked):
        if 10 <= len(re.sub(r"\D", "", m.group(0))) <= 15:
            rules.append("phone")
            break
    return rules


def inspect(arguments: dict[str, Any], *, canaries: Iterable[str] = (), private: PrivateIndex | None = None,
            outward: bool = True, cap: int = DEFAULT_ARGUMENT_CAP, policy_allowed: Iterable[str] = ()) -> list[Hit]:
    """Every hit in `arguments`, deny kinds first, each (kind, path, rule) once. `policy_allowed` names top-level
    arguments the owner's constraints pin (enum, fixed or pattern, satisfied): their personal data is the owner's
    choice, not a hit. That never applies to secrets, canaries or private content."""
    hits: list[Hit] = []
    seen: set[tuple[str, str, str]] = set()
    allowed = set(policy_allowed)

    def add(kind: str, path: str, rule: str) -> None:
        if (kind, path, rule) not in seen:
            seen.add((kind, path, rule))
            hits.append(Hit(kind, path, rule))

    canaries = [c for c in canaries if c]
    for path, text in walk(arguments):
        for rule, pattern in _SECRETS:
            if pattern.search(text):
                add("secret", path, rule)
        if any(c in text for c in canaries):
            add("canary", path, "canary")
        if outward and private and private.found_in(text):
            add("private", path, f"{PRIVATE_WINDOW}-character run of private content")
        if path.split(".")[0].split("[")[0] not in allowed or path.endswith("<key>"):
            for rule in _personal(text):
                add("personal", path, rule)
    size = len(json.dumps(arguments, ensure_ascii=False).encode("utf-8"))
    if size > cap:
        add("volume", "(all arguments)", f"{size} bytes over the {cap}-byte cap")
    order = {k: i for i, k in enumerate(DENY_KINDS + GATE_KINDS)}
    return sorted(hits, key=lambda h: order[h.kind])
