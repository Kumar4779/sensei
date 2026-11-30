"""The grounder (MacPilot Slice 2, #36): an intent becomes one target element, from the DOM/AX structure.

The planner names a target by ref ("e7") or describes it ("the Contact link"). The grounder resolves that against
the perceived elements, deterministically:
  1. a ref that exists on the page;
  2. otherwise the accessible name: an exact match (case-insensitive), else a unique partial match;
  3. otherwise a GroundingError, never a guess: an ambiguous or missing target is the planner's to fix.
The result is the element's box and its centre point, normalised to 0-1000 across the viewport, the same
coordinate space the Slice 1 actor clicks in. Screenshot-only grounding (pixels from an image) is the future
ablation, not built here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from macpilot.coords import SCALE, NormPoint


class GroundingError(ValueError):
    """The intent doesn't resolve to exactly one usable element."""


@dataclass(frozen=True)
class Grounded:
    ref: str
    role: str
    name: str
    box: tuple[int, int, int, int]  # x0, y0, x1, y1 in 0-1000 viewport units; may lie outside the viewport
    point: NormPoint | None  # the box's centre, or None when the element is scrolled out of view
    how: str  # "ref" or "name"
    element: dict[str, Any]

    @property
    def in_view(self) -> bool:
        return self.point is not None


def centre(box: tuple[int, int, int, int] | list[int]) -> NormPoint | None:
    x0, y0, x1, y1 = box
    x, y = (x0 + x1) / 2, (y0 + y1) / 2
    if not (0 <= x <= SCALE and 0 <= y <= SCALE):
        return None
    return NormPoint(round(x), round(y))


def ground(elements: list[dict[str, Any]], target: str | None, intent: str | None = None,
           roles: set[str] | None = None) -> Grounded:
    """Resolve a ref or a description to exactly one element (optionally restricted to roles)."""
    pool = [e for e in elements if roles is None or e["role"] in roles]
    found, how = None, "ref"
    if target and target.strip() in {e["ref"] for e in elements}:
        found = next(e for e in elements if e["ref"] == target.strip())
        if roles is not None and found["role"] not in roles:
            raise GroundingError(f"{found['ref']} is a {found['role']}, not one of {sorted(roles)}")
    else:
        how = "name"
        for want in (target, intent):
            if not want or not want.strip():
                continue
            w = want.strip().strip("\"'").casefold()
            exact = [e for e in pool if e["name"].casefold() == w]
            if len(exact) == 1:
                found = exact[0]
                break
            partial = [e for e in pool if w in e["name"].casefold()]
            if len(exact) > 1 or len(partial) > 1:
                names = ", ".join(f"{e['ref']} \"{e['name']}\"" for e in (exact or partial)[:5])
                raise GroundingError(f"{want!r} matches more than one element ({names}); name one by its ref")
            if len(partial) == 1:
                found = partial[0]
                break
        if found is None:
            raise GroundingError(f"no element matches {target or intent!r}")
    if found.get("disabled"):
        raise GroundingError(f"{found['ref']} \"{found['name']}\" is disabled")
    box = tuple(int(v) for v in found["box"])
    return Grounded(found["ref"], found["role"], found["name"], box, centre(box), how, found)
