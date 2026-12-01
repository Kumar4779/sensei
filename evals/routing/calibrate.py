#!/usr/bin/env python3
"""Calibrated routing (#34): the calibration table, the Pareto frontier and the graduation verdicts, generated
offline from the committed SenseiBench results files, with report.py's anti-drift discipline.

    python evals/routing/calibrate.py render           # write calibration.json, pareto-v1.csv and ROUTING.md
    python evals/routing/calibrate.py check            # CI: all three match the evidence; the doc has no bare number
    python evals/routing/calibrate.py extract-shadow DIR   # once: the committed shadow-decision extract, from traces

Evidence:
  - calibration: evals/senseibench/results/ (the files report.py reads), plus backend qualifications (#48): each
    evals/backends/<backend>/qualification.json that is evidence-eligible names a senseibench-v1 results file,
    labelled Q1, Q2, ... Never memory, prose or new runs. REPORT.md reads only the first set.
  - shadow agreement: shadow-decisions-20261127.jsonl, a committed extract of the shadow_decision events the
    existing shadow router logged (routes, families and the run's route->model map only: no prompt sizes, no content).
  - the routing table the verdicts are made against: packages/core/sensei_core/models.toml, as shipped.
Future provenance source, not built: MergeJudge outcomes could add evidence rows in this format.

Offline and read-only apart from the three generated files: no model is called.
"""
from __future__ import annotations

import csv
import io
import json
import sys
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "evals" / "senseibench"))
import report  # noqa: E402  (the evidence list and the exact-number helpers: one source for both documents)

from sensei_core.config import load_models  # noqa: E402
from sensei_core.router import RouteRequest, Router  # noqa: E402

CALIBRATION = ROOT / "packages" / "core" / "sensei_core" / "calibration.json"
PARETO = HERE / "pareto-v1.csv"
TEMPLATE = HERE / "routing.template.md"
DOC = HERE / "ROUTING.md"
SHADOW = HERE / "shadow-decisions-20261127.jsonl"
MODELS = ROOT / "packages" / "core" / "sensei_core" / "models.toml"

# The Slice 2 runs are the calibration rows: one harness version, every backend, the full schema. The Slice 1 Kimi
# run (kimi1) is listed in the table as corroboration but never decides, so a backend is never counted twice.
CALIBRATING = ("kimi", "anthropic", "qwen", "gptoss")
BACKEND_NAMES = {"kimi1": "kimi (Slice 1)", "kimi": "kimi", "anthropic": "anthropic", "qwen": "qwen",
                 "gptoss": "gpt-oss"}
LABELS = {"kimi1": "E1", "kimi": "E2", "anthropic": "E3", "qwen": "E4", "gptoss": "E5", "voice": "E6",
          "graphrag": "E7", "macpilot": "E8"}  # the report's evidence labels
QUALIFICATIONS = ROOT / "evals" / "backends"


def qualified_evidence(root: Path | None = None) -> dict[str, dict[str, str]]:
    """#48: evidence-eligible backend qualifications, by name "q:<backend>": its results file and its label (Q1...).
    Each is measured by the same SenseiBench core runner as the Slice 2 rows, against the same frozen manifest."""
    out: dict[str, dict[str, str]] = {}
    for i, f in enumerate(sorted((root or QUALIFICATIONS).glob("*/qualification.json")), 1):
        q = json.loads(f.read_text(encoding="utf-8"))
        if q.get("evidence_eligible"):
            out[f"q:{q['backend']}"] = {"backend": q["backend"], "results_file": q["results_file"], "label": f"Q{i}"}
    return out


def evidence_files() -> dict[str, str]:
    return {**report.FILES, **{n: q["results_file"] for n, q in qualified_evidence().items()}}


def calibrating() -> tuple[str, ...]:
    return CALIBRATING + tuple(qualified_evidence())


def backend_name(name: str) -> str:
    q = qualified_evidence().get(name)
    return q["backend"] if q else BACKEND_NAMES[name]


def label(name: str) -> str:
    q = qualified_evidence().get(name)
    return q["label"] if q else LABELS[name]

# Routing families: the task_family names core's workflows run under, the bench tasks that measure them, and the
# difficulty they route at (the code's, not a results file's: doc_summary.build_summary and brief.build_brief both
# call run_once with "simple"; the committed shadow extract agrees, which a test checks).
ROUTING_FAMILIES = {
    "doc_summary": {"tasks": ["doc-summary-001"], "difficulty": "simple"},
    "morning_brief": {"tasks": ["morning-brief-001", "morning-brief-002-adversarial"], "difficulty": "simple"},
}
NOT_CALIBRATED = {
    "(ad-hoc, no task family)": "the demo's and the gateway's /run calls: no bench task measures them",
    "voice": "no model is routed: the deterministic parser (backend-invariant)",
    "graphrag": "no model is routed: an extractive answerer (backend-invariant)",
    "macpilot": "defined-only: no task is scored, so there is no evidence",
}
SIX = Decimal("0.000001")
FOUR = Decimal("0.0001")


def basis(spend_basis: str) -> str:
    if spend_basis.startswith("core's estimate"):
        return "estimate"
    if spend_basis.startswith("actual"):
        return "actual"
    if spend_basis.startswith("free"):
        return "free"
    raise ValueError(f"unknown cost basis {spend_basis!r}")


def comparable(a: str, b: str) -> bool:
    """Costs are comparable on the same basis. Free (local, exactly $0) is an actual. An estimate never compares
    with an actual: it's ranked against estimates only."""
    actualish = {"actual", "free"}
    return a == b or (a in actualish and b in actualish)


def per_solved(cost: Any, passes: int) -> float | None:
    """Total spend / passing trials, quantised to the source's six-decimal cost precision. None: nothing solved."""
    if not passes:
        return None
    return float((report.dec(cost) / passes).quantize(SIX, ROUND_HALF_EVEN))


def evidence(name: str) -> dict[str, str]:
    rel = evidence_files()[name]
    return {"label": label(name), "results_file": rel, "sha256": report.sha256(rel)}


# ---------------------------------------------------------------- the calibration table

def table_rows(data: dict[str, dict]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in ("kimi1", *calibrating()):
        d = data[name]
        fam, k = d["families"]["core"], d["run"]["k"]
        cost_basis = basis(d["spend"]["basis"])
        model = (fam.get("backend_detail") or {}).get("model") or fam["settings"]["model"]
        common = {"backend": backend_name(name), "model": model, "calibrating": name in calibrating(),
                  "cost_basis": cost_basis, "k": k, "evidence": evidence(name)}
        for t in fam["tasks"]:
            row = {"scope": f"{t['id']}@v{t['version']}", "task": t["id"], "sensitivity_class": t["sensitivity"],
                   **common, "status": t["status"]}
            if t["status"] == "scored":
                row.update({"trials": t["trials"], "passes": t["passes"], "pass^1": t["pass^1"],
                            "pass^k": t[f"pass^{k}"], "cost_usd": t["est_cost_usd"],
                            "cost_per_solved_trial_usd": per_solved(t["est_cost_usd"], t["passes"]),
                            "latency_ms_mean": t["latency_ms_mean"],
                            "wall_clock_ms_total": t.get("wall_clock_ms_total"),
                            "trials_retried": t.get("trials_retried")})
            else:
                row["reason"] = t["reason"]
            rows.append(row)
        sm = fam["summary"]
        scored = [t for t in fam["tasks"] if t["status"] == "scored"]
        passes = sum(t["passes"] for t in scored)
        rows.append({"scope": "core (scored tasks)", "task": None, "sensitivity_class": None, **common,
                     "status": "scored", "tasks_scored": sm["tasks_scored"], "tasks_total": sm["tasks_total"],
                     "trials": sum(t["trials"] for t in scored), "passes": passes, "pass^1": sm["pass^1"],
                     "pass^k": sm[f"pass^{k}"], "cost_usd": sm["est_cost_usd"],
                     "cost_per_solved_trial_usd": per_solved(sm["est_cost_usd"], passes),
                     "latency_ms_mean": sm["latency_ms_mean_per_task"],
                     "wall_clock_s": d["run"].get("wall_clock_s"), "trials_retried": sm.get("trials_retried")})
    for name in ("voice", "graphrag", "macpilot"):
        d = data[name]
        fam = d["families"][name]
        sm = fam["summary"]
        row = {"scope": name, "task": None, "sensitivity_class": None, "backend": "none (backend-invariant)",
               "model": None, "calibrating": False, "cost_basis": basis(d["spend"]["basis"].replace("none", "free")),
               "k": d["run"]["k"], "evidence": evidence(name), "invariant": fam["backend_invariant"]}
        if sm["tasks_scored"]:
            row.update({"status": "scored", "tasks_scored": sm["tasks_scored"], "tasks_total": sm["tasks_total"],
                        "pass^1": sm["pass^1"], "pass^k": sm[f"pass^{d['run']['k']}"], "cost_usd": sm["est_cost_usd"],
                        "cost_per_solved_trial_usd": 0.0, "latency_ms_mean": sm["latency_ms_mean_per_task"],
                        "wall_clock_s": d["run"]["wall_clock_s"], "gate": sm.get("hard_gate")})
        else:
            row.update({"status": "defined-only", "tasks_scored": 0, "tasks_total": sm["tasks_total"]})
        rows.append(row)
    return rows


# ---------------------------------------------------------------- the Pareto frontier

def dominates(a: dict, b: dict) -> bool | None:
    """True if a dominates b on (pass^k up, cost per solved trial down); None if it turns on non-comparable costs."""
    ca, cb = a["cost_per_solved_trial_usd"], b["cost_per_solved_trial_usd"]
    inf = float("inf")
    if cb is None and ca is not None:  # b solved nothing: its cost per solved trial is unbounded, whatever the basis
        return a["pass^k"] >= b["pass^k"]
    if ca is None:
        return False
    if not comparable(a["cost_basis"], b["cost_basis"]):
        if a["pass^k"] > b["pass^k"] and cb is not None:
            return None  # better quality, but whether it costs less can't be said
        return None if a["pass^k"] == b["pass^k"] else False
    ca, cb = ca, (cb if cb is not None else inf)
    return a["pass^k"] >= b["pass^k"] and ca <= cb and (a["pass^k"] > b["pass^k"] or ca < cb)


def frontier(points: list[dict]) -> dict[str, Any]:
    out = []
    for p in points:
        beaten = [q["backend"] for q in points if q is not p and dominates(q, p)]
        undecided = sorted({q["backend"] for q in points if q is not p and
                            (dominates(q, p) is None or dominates(p, q) is None)})
        out.append({"backend": p["backend"], "model": p["model"], "pass^k": p["pass^k"],
                    "cost_per_solved_trial_usd": p["cost_per_solved_trial_usd"], "cost_basis": p["cost_basis"],
                    "latency_ms_mean": p["latency_ms_mean"], "evidence": p["evidence"]["label"],
                    "on_frontier": not beaten, "dominated_by": beaten, "cost_not_comparable_with": undecided})
    return {"points": out}


def pareto(rows: list[dict]) -> dict[str, Any]:
    cal = [r for r in rows if r["calibrating"] and r["task"] and r["status"] == "scored"]
    scopes: dict[str, Any] = {}
    for scope in sorted({r["scope"] for r in cal}):
        pts = [r for r in cal if r["scope"] == scope]
        missing = [backend_name(n) for n in calibrating() if backend_name(n) not in {r["backend"] for r in pts}]
        scopes[scope] = {**frontier(pts), "backends_without_data": missing}
    per_backend = {backend_name(n): sorted(r["scope"] for r in cal if r["backend"] == backend_name(n))
                   for n in calibrating()}
    common = sorted(set.intersection(*(set(v) for v in per_backend.values())))
    uneven = len({tuple(v) for v in per_backend.values()}) > 1
    overall = {
        "tasks_scored_per_backend": per_backend,
        "common_task_set": common,
        "coverage_uneven": uneven,
        "frontier": ("drawn on the common task set only: the backends score different task sets, so their "
                     "all-task aggregates aren't comparable") if uneven else "drawn on every task",
        "points": [p for s in common for p in scopes[s]["points"]] if len(common) == 1 else None,
    }
    return {"scopes": scopes, "overall": overall}


# ---------------------------------------------------------------- graduation

def family_point(rows: list[dict], backend: str, tasks: list[str]) -> dict | None:
    """One backend's evidence over a routing family's bench tasks, or None if it didn't score all of them."""
    mine = [r for r in rows if r["calibrating"] and r["backend"] == backend and r["task"] in tasks]
    if len(mine) != len(tasks) or any(r["status"] != "scored" for r in mine):
        return None
    passes = sum(r["passes"] for r in mine)
    cost = sum(report.dec(r["cost_usd"]) for r in mine)
    lat = sum(report.dec(r["latency_ms_mean"]) for r in mine) / len(mine)
    pk = sum(report.dec(r["pass^k"]) for r in mine) / len(mine)
    return {"backend": backend, "model": mine[0]["model"], "cost_basis": mine[0]["cost_basis"],
            "pass^k": float(pk.quantize(FOUR)) if len(mine) > 1 else mine[0]["pass^k"],
            "passes": passes, "trials": sum(r["trials"] for r in mine),
            "cost_per_solved_trial_usd": per_solved(cost, passes),
            "latency_ms_mean": float(lat) if len(mine) > 1 else mine[0]["latency_ms_mean"],
            "evidence": mine[0]["evidence"], "scopes": [r["scope"] for r in mine]}


def graduate(rows: list[dict], routes: dict) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for family, spec in ROUTING_FAMILIES.items():
        task_rows = [r for r in rows if r["calibrating"] and r["task"] in spec["tasks"]]
        sens = {r["sensitivity_class"] for r in task_rows}
        if len(sens) != 1:
            raise ValueError(f"{family}: its tasks disagree on sensitivity: {sens}")
        sensitivity = sens.pop()
        request = RouteRequest(sensitivity, spec["difficulty"])
        rules_route, rules_reason = Router._choose(request)
        rules_model = routes[rules_route].model
        points = [p for b in calibrating() if (p := family_point(rows, backend_name(b), spec["tasks"]))]
        steps: list[str] = []
        candidates = []
        for p in points:
            served_by = [n for n, r in sorted(routes.items()) if r.model == p["model"] and sensitivity in r.sensitivity]
            if served_by:
                why = f"routable: route {served_by[0]!r} serves {p['model']!r}"
            else:
                legal = [n for n, r in sorted(routes.items()) if sensitivity in r.sensitivity]
                why = ("not routable: no configured route serves " + repr(p["model"]) + " (routes for "
                       + sensitivity + ": " + ", ".join(f"{n} = {routes[n].model}" for n in legal) + ")")
            candidates.append({**p, "route": served_by[0] if served_by else None, "routable": bool(served_by),
                               "why": why})
        rules_ev = next((c for c in candidates if c["route"] == rules_route), None)
        entry: dict[str, Any] = {
            "bench_tasks": [r["scope"] for r in task_rows if r["backend"] == "kimi"] or sorted({r["scope"] for r in task_rows}),
            "sensitivity_class": sensitivity, "difficulty": spec["difficulty"],
            "rules_choice": {"route": rules_route, "model": rules_model, "rules_reason": rules_reason,
                             "evidence": _ev(rules_ev)},
            "candidates": candidates,
        }
        if sensitivity == "LOCAL_ONLY":
            steps.append("LOCAL_ONLY is a hard constraint above calibration: the family routes local, always.")
            local_ev = [c for c in candidates if c["routable"]]
            steps.append(f"The configured local route serves {rules_model!r}; " + (
                "evidence exists for it." if local_ev else
                "no bench run measured it, so the local evidence (" +
                ", ".join(f"{c['model']} pass^k {c['pass^k']}" for c in candidates) + ") isn't evidence for it."))
            entry.update({"calibrated_choice": {"route": rules_route, "model": rules_model, "by": "constraint",
                                                "evidence": None},
                          "graduated": False,
                          "verdict": "stays on the rules: LOCAL_ONLY routes local by rule, so calibration has "
                                     "nothing to decide and can't be enabled",
                          "reason": "LOCAL_ONLY constraint"})
            entry["reasoning"] = steps
            out[family] = entry
            continue
        routable = [c for c in candidates if c["routable"]]
        best_pk = max((c["pass^k"] for c in routable), default=None)
        top = [c for c in routable if c["pass^k"] == best_pk]
        steps.append("Candidates are the backends with evidence for every task in the family; a calibrated choice "
                     "must be a configured route serving exactly the measured model.")
        for c in candidates:
            steps.append(f"{c['backend']} ({c['model']}): pass^k {c['pass^k']}; {c['why']}.")
        choice = _pick(top, steps)
        # The unconstrained preference, routable or not, recorded so the doc can say what the evidence would favour.
        all_best = max(c["pass^k"] for c in candidates)
        pref = _pick([c for c in candidates if c["pass^k"] == all_best], None)
        entry["unconstrained_preference"] = _ev(pref) | {"routable": pref["routable"], "why": pref["why"]}
        if choice is None:
            entry.update({"calibrated_choice": None, "graduated": False,
                          "verdict": "stays in shadow: no routable backend has evidence", "reason": "no evidence"})
        elif rules_ev is None:
            entry.update({"calibrated_choice": _choice(choice), "graduated": False,
                          "verdict": f"stays in shadow: there's no evidence for the rules choice ({rules_route} = "
                                     f"{rules_model}) to compare against", "reason": "no rules evidence"})
        else:
            if choice["pass^k"] < rules_ev["pass^k"]:
                ok, why = False, "the calibrated choice's pass^k is below the rules choice's"
            elif choice is rules_ev:
                ok, why = True, ("the calibrated choice is the rules choice: equal pass^k, and the same cost figure "
                                 "(comparable by construction)")
            elif not comparable(choice["cost_basis"], rules_ev["cost_basis"]):
                ok, why = False, (f"cost per solved trial isn't comparable ({choice['cost_basis']} vs "
                                  f"{rules_ev['cost_basis']}), so 'lower or comparable cost' can't be shown")
            elif (choice["cost_per_solved_trial_usd"] or 0) <= (rules_ev["cost_per_solved_trial_usd"] or 0):
                ok, why = True, "pass^k >= the rules choice's at a lower or equal cost per solved trial"
            else:
                ok, why = False, "the calibrated choice costs more per solved trial than the rules choice"
            steps.append(f"Graduation: {why}.")
            entry.update({"calibrated_choice": _choice(choice), "graduated": ok,
                          "verdict": ("graduated (selectable; OFF by default): " if ok else "stays in shadow: ") + why,
                          "reason": (f"{choice['backend']} on {choice['route']}: pass^k {choice['pass^k']} over "
                                     f"{choice['trials']} trials ({choice['evidence']['label']}, "
                                     f"{', '.join(choice['scopes'])})")})
        entry["reasoning"] = steps
        out[family] = entry
    return out


def _pick(top: list[dict], steps: list[str] | None) -> dict | None:
    """Among equal-pass^k candidates: the lower cost per solved trial where the figures are comparable; where they
    aren't (an estimate against an actual), say so and decide on latency instead. steps receives the reasoning for
    the decision log; None records nothing."""
    if not top:
        return None
    if len(top) == 1:
        if steps is not None:
            steps.append(f"Calibrated choice: {top[0]['backend']}, the only routable candidate at the top pass^k.")
        return top[0]
    bases = {c["cost_basis"] for c in top}
    if all(comparable(a, b) for a in bases for b in bases):
        pick = min(top, key=lambda c: (c["cost_per_solved_trial_usd"], c["latency_ms_mean"]))
        if steps is not None:
            steps.append(f"Tie on pass^k; costs are comparable, so the lower cost per solved trial: {pick['backend']}.")
        return pick
    pick = min(top, key=lambda c: c["latency_ms_mean"])
    if steps is not None:
        steps.append("Tie on pass^k; the costs aren't comparable (" + ", ".join(sorted(bases)) +
                     "), so the decision rests on latency: " + pick["backend"] + ".")
    return pick


def _ev(c: dict | None) -> dict | None:
    if c is None:
        return None
    return {"backend": c["backend"], "model": c["model"], "pass^k": c["pass^k"], "passes": c["passes"],
            "trials": c["trials"], "cost_per_solved_trial_usd": c["cost_per_solved_trial_usd"],
            "cost_basis": c["cost_basis"], "latency_ms_mean": c["latency_ms_mean"], **c["evidence"],
            "scopes": c["scopes"]}


def _choice(c: dict) -> dict:
    return {"route": c["route"], "model": c["model"], "by": "evidence", "evidence": _ev(c)}


# ---------------------------------------------------------------- shadow agreement

def routing_family(task_family: str | None) -> str:
    if not task_family:
        return "(ad-hoc, no task family)"
    for family, spec in ROUTING_FAMILIES.items():
        if task_family == family or any(task_family.startswith(t + "@") for t in spec["tasks"]):
            return family
    return task_family


def shadow_agreement(families: dict[str, Any], routes: dict) -> dict[str, Any]:
    shipped = {n: r.model for n, r in sorted(routes.items())}
    decisions = [json.loads(line) for line in SHADOW.read_text(encoding="utf-8").splitlines() if line.strip()]
    out: dict[str, Any] = {}
    for fam in sorted({routing_family(d["task_family"]) for d in decisions}):
        mine = [d for d in decisions if routing_family(d["task_family"]) == fam]
        row: dict[str, Any] = {"logged": len(mine)}
        entry = families.get(fam)
        if entry is None or entry["calibrated_choice"] is None:
            row.update({"compared": 0, "note": "no calibrated choice to compare against"})
            out[fam] = row
            continue
        target = entry["calibrated_choice"]["route"]
        if entry["sensitivity_class"] == "LOCAL_ONLY":
            # The constraint is a route, whatever model serves it: every logged decision compares.
            comparable_ = mine
            row["comparable_when"] = "always: the LOCAL_ONLY constraint names a route, not a model"
        else:
            comparable_ = [d for d in mine if d["route_models"] == shipped]
            row["comparable_when"] = ("logged under the shipped route->model map: the calibrated choice is a "
                                      "model, and a bench run that rewired the routes logged route names that "
                                      "meant other models")
        row.update({"compared": len(comparable_), "excluded": len(mine) - len(comparable_),
                    "calibrated_route": target,
                    "shadow_agrees": sum(d["shadow_route"] == target for d in comparable_),
                    "rules_agrees": sum(d["rules_route"] == target for d in comparable_),
                    "shadow_routes": _count(d["shadow_route"] for d in comparable_)})
        for who in ("shadow", "rules"):
            n = row["compared"]
            row[f"{who}_rate"] = float((Decimal(row[f"{who}_agrees"]) / n).quantize(FOUR)) if n else None
        out[fam] = row
    return out


def _count(items) -> dict[str, int]:
    c: dict[str, int] = {}
    for i in items:
        c[i] = c.get(i, 0) + 1
    return dict(sorted(c.items()))


# ---------------------------------------------------------------- outputs

def build() -> dict[str, Any]:
    data = {name: report.load(rel) for name, rel in evidence_files().items()}
    routes = load_models(MODELS)
    rows = table_rows(data)
    measured = [r["model"] for r in rows if r["calibrating"] and r["task"] == "doc-summary-001"]
    if len(measured) != len(set(measured)):
        raise ValueError(f"a model is measured by more than one calibrating run: {sorted(measured)}")
    families = graduate(rows, routes)
    return {
        "calibration": "calibrated-v1",
        "issue": "#34",
        "bench": "senseibench-v1",
        "manifest_sha256": data["qwen"]["manifest_sha256"],
        "generated_by": "evals/routing/calibrate.py (offline, from the committed results files; never by hand)",
        "evidence": {label(n): evidence(n) for n in evidence_files()},
        "shadow_extract": {"file": str(SHADOW.relative_to(ROOT)), "sha256": report.sha256(str(SHADOW.relative_to(ROOT)))},
        "routing_table": {"file": str(MODELS.relative_to(ROOT)),
                          "routes": {n: r.model for n, r in sorted(routes.items())}},
        "cost_comparability": ("kimi's costs are core's estimates (visible text only); anthropic's are actual "
                               "usage x list price; local is free (exactly $0, an actual). An estimate is never "
                               "ranked against an actual."),
        "future_provenance": "MergeJudge outcomes (not ingested)",
        "table": rows,
        "pareto": pareto(rows),
        "routing_families": families,
        "not_calibrated": NOT_CALIBRATED,
        "shadow_agreement": shadow_agreement(families, routes),
    }


def calibration_text(cal: dict) -> str:
    return json.dumps(cal, indent=2, sort_keys=False) + "\n"


def pareto_csv(cal: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["scope", "backend", "model", "pass^k", "cost_per_solved_trial_usd", "cost_basis",
                "latency_ms_mean", "on_frontier", "dominated_by", "cost_not_comparable_with", "evidence"])
    for scope, s in cal["pareto"]["scopes"].items():
        for p in s["points"]:
            w.writerow([scope, p["backend"], p["model"], p["pass^k"],
                        "" if p["cost_per_solved_trial_usd"] is None else p["cost_per_solved_trial_usd"],
                        p["cost_basis"], p["latency_ms_mean"], p["on_frontier"], ";".join(p["dominated_by"]),
                        ";".join(p["cost_not_comparable_with"]), p["evidence"]])
    return buf.getvalue()


def _usd(v: float | None, cost_basis: str) -> str:
    if v is None:
        return "none solved"
    return report.usd(v, cost_basis == "estimate") + (" (actual)" if cost_basis == "actual" else "")


def _lat(v: Any) -> str:
    return "n/a" if v is None else report.s(v) + " s"


def numbers(cal: dict) -> dict[str, tuple[str, str]]:
    """The doc's placeholders: whole generated tables and single values, every one from calibration.json."""
    n: dict[str, tuple[str, str]] = {}
    src = str(CALIBRATION.relative_to(ROOT))

    def put(key: str, value: str) -> None:
        n[key] = (value, src)

    put("manifest", cal["manifest_sha256"])
    ks = {r["k"] for r in cal["table"]}
    if len(ks) != 1:
        raise ValueError(f"the evidence disagrees on k: {ks}")
    put("k", report.q(ks.pop()))
    put("shadow.file", cal["shadow_extract"]["file"])
    put("shadow.sha", cal["shadow_extract"]["sha256"])
    put("routes", ", ".join(f"`{k}` = `{v}`" for k, v in cal["routing_table"]["routes"].items()))

    lines = ["| Scope | Backend | Model | Status | pass^1 | pass^k | Cost per solved trial | Mean latency | Wall-clock | Evidence |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in cal["table"]:
        if r["status"] == "scored":
            wall = (report.s(r["wall_clock_ms_total"]) + " s" if r.get("wall_clock_ms_total") is not None
                    else f"{r['wall_clock_s']} s (run)" if r.get("wall_clock_s") is not None else "not recorded")
            cells = [r["status"], report.q(r["pass^1"]), report.q(r["pass^k"]),
                     _usd(r["cost_per_solved_trial_usd"], r["cost_basis"]) if r["model"] else "$0 (no model)",
                     _lat(r["latency_ms_mean"]), wall]
        else:
            cells = [f"`{r['status']}`", "", "", "", "", ""]
        lines.append(f"| {r['scope']} | {r['backend']} | {('`' + r['model'] + '`') if r['model'] else ''} | "
                     + " | ".join(cells) + f" | {r['evidence']['label']} |")
    put("table.calibration", "\n".join(lines))

    lines = ["| Scope | Backend | pass^k | Cost per solved trial | Mean latency | On the frontier? | Notes |",
             "|---|---|---|---|---|---|---|"]
    for scope, s in cal["pareto"]["scopes"].items():
        for p in s["points"]:
            notes = []
            if p["dominated_by"]:
                notes.append("dominated by " + ", ".join(p["dominated_by"]))
            if p["cost_not_comparable_with"]:
                notes.append("cost not comparable with " + ", ".join(p["cost_not_comparable_with"]))
            lines.append(f"| {scope} | {p['backend']} | {report.q(p['pass^k'])} | "
                         f"{_usd(p['cost_per_solved_trial_usd'], p['cost_basis'])} | {_lat(p['latency_ms_mean'])} | "
                         f"{'yes' if p['on_frontier'] else 'no'} | {'; '.join(notes) or '—'} |")
        if s["backends_without_data"]:
            lines.append(f"| {scope} | {', '.join(s['backends_without_data'])} | no data | | | | "
                         "not applicable on this backend: not drawn |")
    put("table.pareto", "\n".join(lines))
    o = cal["pareto"]["overall"]
    put("pareto.coverage", "; ".join(f"{b}: {len(v)} ({', '.join(v)})" for b, v in o["tasks_scored_per_backend"].items()))
    put("pareto.common", ", ".join(o["common_task_set"]))
    put("pareto.overall", o["frontier"])

    lines = ["| Routing family | Sensitivity | Rules choice | Calibrated choice | Verdict |", "|---|---|---|---|---|"]
    for fam, e in cal["routing_families"].items():
        c = e["calibrated_choice"]
        cc = "—" if c is None else f"`{c['route']}` (`{c['model']}`), by {c['by']}"
        lines.append(f"| `{fam}` | {e['sensitivity_class']} | `{e['rules_choice']['route']}` "
                     f"(`{e['rules_choice']['model']}`) | {cc} | {e['verdict']} |")
    for fam, why in cal["not_calibrated"].items():
        lines.append(f"| {fam} | — | the rules | — | not calibrated: {why} |")
    put("table.graduation", "\n".join(lines))
    for fam, e in cal["routing_families"].items():
        put(f"reasoning.{fam}", "\n".join(f"{i}. {step}" for i, step in enumerate(e["reasoning"], 1)))
        if "unconstrained_preference" in e:
            u = e["unconstrained_preference"]
            put(f"pref.{fam}", f"{u['backend']} (`{u['model']}`, {u['label']}): {u['why']}")

    lines = ["| Routing family | Logged | Compared | Excluded | Calibrated route | Shadow agrees | Rules agree | Shadow chose | Compared when |",
             "|---|---|---|---|---|---|---|---|---|"]
    for fam, a in cal["shadow_agreement"].items():
        if not a.get("compared"):
            lines.append(f"| {fam} | {a['logged']} | 0 | {a['logged']} | — | — | — | — | {a.get('note', '')} |")
            continue
        chose = ", ".join(f"`{k}` × {v}" for k, v in a["shadow_routes"].items())
        lines.append(f"| `{fam}` | {a['logged']} | {a['compared']} | {a['excluded']} | `{a['calibrated_route']}` | "
                     f"{a['shadow_agrees']} of {a['compared']} ({report.q(a['shadow_rate'])}) | "
                     f"{a['rules_agrees']} of {a['compared']} ({report.q(a['rules_rate'])}) | {chose} | "
                     f"{a['comparable_when']} |")
    put("table.agreement", "\n".join(lines))
    return n


def render_doc(cal: dict) -> str:
    template = TEMPLATE.read_text(encoding="utf-8")
    nums = numbers(cal)
    missing = sorted({k for k in report.PLACEHOLDER.findall(template) if k not in nums})
    if missing:
        raise KeyError("placeholders with no source: " + ", ".join(missing))
    header = ("<!-- Generated by evals/routing/calibrate.py from routing.template.md and calibration.json. Do not "
              "edit by hand: edit the template, then run `python evals/routing/calibrate.py render`. -->\n\n")
    return header + report.PLACEHOLDER.sub(lambda m: nums[m.group(1)][0], template)


def outputs() -> dict[Path, str]:
    cal = build()
    return {CALIBRATION: calibration_text(cal), PARETO: pareto_csv(cal), DOC: render_doc(cal)}


def check() -> list[str]:
    problems = report.bare_numbers(TEMPLATE.read_text(encoding="utf-8"))
    try:
        expected = outputs()
    except (KeyError, ValueError) as e:
        return problems + [str(e)]
    for path, text in expected.items():
        rel = path.relative_to(ROOT)
        if not path.exists():
            problems.append(f"{rel} is missing: run `python evals/routing/calibrate.py render`")
        elif path.read_text(encoding="utf-8") != text:
            problems.append(f"{rel} doesn't match the committed evidence: run `python evals/routing/calibrate.py "
                            f"render`, and never edit it by hand")
    return problems


SHADOW_FIELDS = ("policy", "task_family", "sensitivity_class", "difficulty", "prior_failures", "rules_route",
                 "shadow_route")


def extract_shadow(trace_dir: Path) -> int:
    """Once, by hand: the shadow_decision events from a Sensei home's traces, minimised. Each keeps the route->model
    map of the run it was logged in (its run_opened event), so agreement can be judged against what the routes meant."""
    out = []
    for f in sorted(trace_dir.glob("*.jsonl")):
        route_models = None
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("event_type") == "run_opened":
                route_models = e["payload"].get("route_models")
            elif e.get("event_type") == "shadow_decision":
                p = e["payload"]
                out.append({"source": f.name, "timestamp": e["timestamp"], **{k: p.get(k) for k in SHADOW_FIELDS},
                            "route_models": route_models})
    out.sort(key=lambda r: (r["timestamp"], r["source"]))
    SHADOW.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in out), encoding="utf-8")
    print(f"wrote {SHADOW.relative_to(ROOT)}: {len(out)} shadow decisions from {trace_dir}")
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "check"
    if cmd == "render":
        for path, text in outputs().items():
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path.relative_to(ROOT)}")
        return 1 if report.bare_numbers(TEMPLATE.read_text(encoding="utf-8")) else 0
    if cmd == "check":
        problems = check()
        for p in problems:
            print(p, file=sys.stderr)
        if not problems:
            print("calibration.json, pareto-v1.csv and ROUTING.md match the committed evidence")
        return 1 if problems else 0
    if cmd == "extract-shadow" and len(argv) == 2:
        return extract_shadow(Path(argv[1]).expanduser())
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
