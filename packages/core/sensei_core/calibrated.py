"""Calibrated routing (Routing Slice 1, #34): per task family, the route the SenseiBench evidence earns.

The rules Router decides every run. A task family may instead be routed by its calibrated choice, but only if:
  1. the family is enabled in routing.toml (default: none; reverting a family is removing it from that list);
  2. the calibration (calibration.json, generated offline from the committed SenseiBench results by the
     repo's routing calibration script; this package only ever reads the generated file) marks it graduated: its calibrated choice's pass^k is >= the rules choice's, at a
     lower or comparable cost per solved trial on comparable figures (an estimate is never ranked against an actual).
Both are checked when the policy is loaded: enabling a family the evidence doesn't support is a ConfigError.

Hard constraints sit above calibration and are re-checked on every decision:
  - LOCAL_ONLY content always takes the rules route (local). No calibration outcome sends it to an API, and a
    LOCAL_ONLY family can't be enabled at all.
  - The calibrated route must be configured, have a client, legally receive the request's sensitivity, and serve
    exactly the model the evidence measured. Otherwise the rules decide, and the reason is traced.
  - Only the first route of a run is calibrated. Retries and escalation stay with the rules (no silent fallback).

Every executed calibrated decision is traced ("calibrated_decision") with the evidence row that decided it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sensei_core.config import ConfigError, Route, _read_manifest
from sensei_core.router import RouteDecision, RouteRequest

DEFAULT_CALIBRATION_PATH = Path(__file__).with_name("calibration.json")
DEFAULT_ROUTING_PATH = Path(__file__).with_name("routing.toml")
POLICY = "calibrated-v1"


@dataclass(frozen=True)
class CalibratedDecision:
    route: str
    model: str
    reason: str
    evidence: dict[str, Any]


def load_routing(path: str | Path = DEFAULT_ROUTING_PATH) -> list[str]:
    """The families routed by calibration, from [calibrated] enabled_families. Missing table or key: none."""
    raw = _read_manifest(path).get("calibrated", {})
    if not isinstance(raw, dict):
        raise ConfigError("[calibrated] must be a table")
    unknown = set(raw) - {"enabled_families"}
    if unknown:  # a misspelt key must not silently mean "nothing enabled", or anything else
        raise ConfigError(f"[calibrated] has unknown keys {sorted(unknown)}; expected ['enabled_families']")
    families = raw.get("enabled_families", [])
    if not isinstance(families, list) or not all(isinstance(f, str) and f for f in families):
        raise ConfigError("[calibrated] enabled_families must be a list of task family names")
    if len(set(families)) != len(families):
        raise ConfigError("[calibrated] enabled_families lists a family twice")
    return families


def load_calibration(path: str | Path = DEFAULT_CALIBRATION_PATH) -> dict[str, Any]:
    data = Path(path).read_bytes()
    calibration = json.loads(data)
    calibration["_sha256"] = "sha256:" + hashlib.sha256(data).hexdigest()
    return calibration


class CalibratedPolicy:
    name = POLICY

    def __init__(self, calibration: dict[str, Any], enabled: list[str]) -> None:
        families = calibration.get("routing_families", {})
        for family in enabled:
            entry = families.get(family)
            if entry is None:
                raise ConfigError(f"calibrated routing: no calibration for task family {family!r}")
            if entry["sensitivity_class"] == "LOCAL_ONLY":
                raise ConfigError(f"calibrated routing: {family!r} is LOCAL_ONLY; it always routes local, by rule")
            if not entry["graduated"]:
                raise ConfigError(f"calibrated routing: {family!r} hasn't graduated: {entry['verdict']}")
        self._families = {f: families[f] for f in enabled}
        self._sha = calibration.get("_sha256")

    @classmethod
    def load(cls, calibration_path: str | Path = DEFAULT_CALIBRATION_PATH,
             routing_path: str | Path = DEFAULT_ROUTING_PATH) -> "CalibratedPolicy | None":
        """The policy in force, or None when no family is enabled (the default: rules everywhere)."""
        enabled = load_routing(routing_path)
        return cls(load_calibration(calibration_path), enabled) if enabled else None

    @property
    def enabled(self) -> list[str]:
        return sorted(self._families)

    def decide(self, family: str | None, request: RouteRequest, rules: RouteDecision, routes: dict[str, Route],
               clients: set[str]) -> tuple[CalibratedDecision | None, str]:
        """(decision, why): a decision only when every constraint holds; otherwise None and the reason rules decide."""
        if request.sensitivity_class == "LOCAL_ONLY":
            return None, "LOCAL_ONLY: always the rules route (local), above calibration"
        entry = self._families.get(family) if family else None
        if entry is None:
            return None, "family not enabled for calibrated routing"
        if request.sensitivity_class != entry["sensitivity_class"] or request.difficulty != entry["difficulty"]:
            return None, (f"outside the calibrated conditions ({entry['sensitivity_class']}, {entry['difficulty']}): "
                          f"the request is ({request.sensitivity_class}, {request.difficulty})")
        if request.prior_failures:
            return None, "only a run's first route is calibrated; retries and escalation stay with the rules"
        choice = entry["calibrated_choice"]
        route = routes.get(choice["route"])
        if route is None or choice["route"] not in clients:
            return None, f"calibrated route {choice['route']!r} isn't configured with a client"
        if request.sensitivity_class not in route.sensitivity:
            return None, f"calibrated route {choice['route']!r} may not receive {request.sensitivity_class!r}"
        if route.model != choice["model"]:
            return None, (f"calibrated route {choice['route']!r} serves {route.model!r}; "
                          f"the evidence is for {choice['model']!r}")
        evidence = {**choice["evidence"], "calibration_sha256": self._sha, "rules_route": rules.route,
                    "rules_evidence": entry.get("rules_choice", {}).get("evidence")}
        return CalibratedDecision(choice["route"], route.model, entry["reason"], evidence), "calibrated"
