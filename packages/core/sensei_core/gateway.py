"""Gateway: Sensei's localhost HTTP API (DESIGN.md §2, Threat 7).

Token auth on every endpoint except /health, a kill switch that refuses
new runs, cost totals from the trace, and memory review/deletion.

Slice 29: the kill switch is a file (<SENSEI_HOME>/killed.json, see
killswitch.py), re-read on every request, so a restart cannot clear it.

Slice 31: every run writes a run record (<SENSEI_HOME>/runs/); the brief is a
resumable workflow, and POST /runs/<id>/resume continues a crashed or killed run.
All components are injected; main() wires a real local setup.

Slice 22 adds a phone-first web UI (a client of these endpoints, nothing
more) and the brief endpoints it needs. /ui itself is a public token-entry
page holding no data; the app it loads (/ui/app/*) and every data endpoint
require the token.

#50: three credential kinds, one authorisation path. SENSEI_GATEWAY_TOKEN is the owner's legacy token (every
scope); scoped tokens (tokens.py: run, memory-read, memory-write, admin; expiring, revocable, hashed at rest) and,
when SENSEI_OIDC_ISSUER is set, OIDC JWTs (oidc.py) carry scopes. Each endpoint requires one scope; a refusal is
401 (gateway_auth_failed) or 403 (gateway_scope_refused), traced with its reason, never the credential.

Run:  SENSEI_GATEWAY_TOKEN=... python -m sensei_core.gateway
Binds 127.0.0.1 only. SENSEI_GATEWAY_ALLOW_LAN=1 is an explicit opt-in to bind
all interfaces (same-LAN phone access); it defaults off and logs a warning.
"""

from __future__ import annotations

import dataclasses
import hmac
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from sensei_core.containment import format_posture, run_probe, strict_from_env
from sensei_core.egress import EgressBlocked, EgressLog
from sensei_core.manifests import ManifestTamperError

from sensei_core.executor import BudgetExceeded, Executor, LoopDetected, SpendCapReached, VerificationFailed
from sensei_core.killswitch import KILL_FILE, KillSwitch, KillSwitchEngaged
from sensei_core.ledger import CostLedger
from sensei_core.memory import MemoryStore
from sensei_core.oidc import OidcVerifier
from sensei_core.tokens import PREFIX as TOKEN_PREFIX
from sensei_core.tokens import (SCOPES, TOKENS_FILE, Principal, TokenError, TokenStore, parse_duration,
                                parse_scopes)
from sensei_core.run_memory import MAX_FACT_CHARS, RunMemory
from sensei_core.resume import resume_run
from sensei_core.runs import ResumeDiverged, RunNotResumable, RunStore
from sensei_core.workflows import BRIEF_FAMILY, run_brief_workflow
from sensei_core.trace import TraceWriter

TOKEN_ENV = "SENSEI_GATEWAY_TOKEN"
ALLOW_LAN_ENV = "SENSEI_GATEWAY_ALLOW_LAN"
AUDIT_ENV = "SENSEI_AUDIT"  # #70: on | off
BACKENDS_ENV = "SENSEI_BACKENDS"  # #46: "real" (the default) or "fake" (every route a fake client: smoke checks)
BACKENDS = ("real", "fake")
UI_DIR = Path(__file__).with_name("ui")
# The authed app files the /ui page loads. Fixed list: no path is ever taken from the URL.
UI_APP_FILES = {"app.js": "text/javascript", "app.css": "text/css"}
log = logging.getLogger("sensei.gateway")


def _utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class GatewayConfigError(RuntimeError):
    """Raised when the gateway cannot start safely."""


class RunRequest(BaseModel):
    prompt: str = Field(min_length=1)
    sensitivity_class: Literal["API_OK", "LOCAL_ONLY"]
    difficulty: Literal["simple", "standard", "hard"]
    max_cost_usd: float | None = Field(default=None, ge=0)
    # #44: facts the user asks Sensei to keep, written to memory if the run completes.
    remember: list[Annotated[str, Field(min_length=1, max_length=MAX_FACT_CHARS)]] = Field(default=[], max_length=5)


class ConfirmRequest(BaseModel):
    entry_id: str


def _error(status: int, message: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message, **extra})


class _Unauthorized(Exception):
    pass


class _Forbidden(Exception):
    def __init__(self, scope: str) -> None:
        super().__init__(scope)
        self.scope = scope


class TokenRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(min_length=1)
    expires_in: str = "30d"


def _halt_response(e: Exception) -> JSONResponse | None:
    """The HTTP answer for a run that halted (Slices 29 and 31); None if e is not a halt."""
    if isinstance(e, SpendCapReached):
        return _error(402, "spend cap reached", cap=e.cap, period=e.period,
                      spent_est_cost_usd=e.accumulated_cost_usd, cap_usd=e.limit_usd,
                      next_call_est_cost_usd=e.next_call_est_usd)
    if isinstance(e, LoopDetected):
        return _error(508, "loop detected", route=e.route, successful_calls=e.successful_calls)
    if isinstance(e, KillSwitchEngaged):
        return _error(503, "kill switch engaged")
    if isinstance(e, ResumeDiverged):
        return _error(409, "resume diverged", step=e.index, recorded=e.expected, rederived=e.got)
    if isinstance(e, BudgetExceeded):
        return _error(402, "budget exceeded", accumulated_est_cost_usd=e.accumulated_cost_usd,
                      limit_usd=e.limit_usd, next_call_est_cost_usd=e.next_call_est_usd)
    return None


def create_app(
    executor: Executor,
    ledger_path: str | Path,
    memory_store: MemoryStore,
    trace: TraceWriter | None = None,
    *,
    brief_fixture: str | Path | None = None,
    brief_dir: str | Path | None = None,
    egress_path: str | Path | None = None,
    kill_switch: KillSwitch | None = None,
    strict: bool | None = None,
    token_store: TokenStore | None = None,
    oidc: OidcVerifier | None = None,
) -> FastAPI:
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        # Fail closed: never serve without auth.
        raise GatewayConfigError(f"{TOKEN_ENV} is not set; refusing to start the gateway without auth")

    # Slice 24: the executor pinned the guardrail manifests when it was built;
    # refuse to start if they changed since.
    try:
        executor.manifests.verify()
    except ManifestTamperError as e:
        raise GatewayConfigError(str(e)) from None

    app = FastAPI(title="Sensei Gateway", docs_url=None, redoc_url=None, openapi_url=None)
    ledger_path = Path(ledger_path)
    # Slice 29: the killed state lives in a file, never in memory. Default: beside the
    # trace; main() passes <SENSEI_HOME>/killed.json. Every request re-reads it.
    switch = kill_switch if kill_switch is not None else KillSwitch(ledger_path.parent / KILL_FILE, trace)
    if switch.engaged():
        log.warning("kill switch engaged (%s exists): the gateway starts KILLED; POST /revive to resume",
                    switch.path)

    # Slice 32: test the posture, trace it, and in strict mode refuse to start on any fail.
    strict = strict_from_env() if strict is None else strict
    # Slice 34: every content store this gateway was given; one it was not given is skipped.
    stores = {"trace_store": (trace.path if trace is not None else ledger_path).parent,
              "run_store": executor.runs.root if executor.runs is not None else None,
              "memory_store": memory_store.root,
              "brief_store": Path(brief_dir) if brief_dir is not None else None,
              "egress_log": Path(egress_path) if egress_path is not None else None}

    def probe():
        return run_probe(home=ledger_path.parent, token=token, strict=strict, manifests=executor.manifests.paths,
                         stores=stores, kill_switch=switch, routes=executor.routes, clients=executor.clients)

    app.state.posture = posture = probe()
    if trace is not None:
        trace.write("containment_probe", posture.to_dict())
    if strict and posture.failed:
        raise GatewayConfigError("containment probe failed in strict mode: "
                                 + "; ".join(f"{r.check}: {r.evidence}" for r in posture.failed))

    def event(event_type: str, payload: dict) -> None:
        if trace is not None:
            trace.write(event_type, payload)

    # #50: one authentication path for every credential kind, then one authorisation check per endpoint scope.
    #   legacy  SENSEI_GATEWAY_TOKEN in X-Sensei-Token: the owner's token, every scope (kept; see CONTAINER.md)
    #   token   a scoped token (sst_...) in X-Sensei-Token or Authorization: Bearer
    #   oidc    a JWT from the configured issuer in Authorization: Bearer
    # Every refusal is traced (gateway_auth_failed, gateway_scope_refused) with the reason, never the credential.
    def authenticate(request: Request, x_sensei_token: str | None, authorization: str | None) -> Principal:
        bearer = authorization[7:].strip() if authorization and authorization[:7].lower() == "bearer " else None
        presented = bearer or x_sensei_token
        kind = ("token" if presented and presented.startswith(TOKEN_PREFIX) else
                "oidc" if bearer and presented.count(".") == 2 else "legacy")
        reason = "missing"
        if presented:
            try:
                if kind == "token":
                    if token_store is None:
                        raise TokenError("scoped tokens aren't enabled on this gateway")
                    return token_store.authenticate(presented)
                if kind == "oidc":
                    if oidc is None:
                        raise TokenError("no OIDC issuer is configured")
                    return oidc.verify(presented)
                if hmac.compare_digest(presented.encode(), token.encode()):
                    return Principal("legacy", "owner", frozenset(SCOPES))
                raise TokenError("invalid")
            except TokenError as e:
                reason = e.reason
            except EgressBlocked:
                reason = "the issuer's keys are not reachable (egress blocked)"
        event("gateway_auth_failed", {"path": request.url.path, "token_present": presented is not None,
                                      "kind": kind if presented else None, "reason": reason})
        raise _Unauthorized()

    def require(scope: str | None):
        """A dependency: an authenticated credential holding `scope` (None: any valid credential)."""
        def check(request: Request, x_sensei_token: str | None = Header(default=None),
                  authorization: str | None = Header(default=None)) -> Principal:
            who = authenticate(request, x_sensei_token, authorization)
            if not who.may(scope):
                event("gateway_scope_refused", {"path": request.url.path, "method": request.method, "kind": who.kind,
                                                "id": who.id, "needs": scope, "has": sorted(who.scopes)})
                raise _Forbidden(scope or "")
            return who
        return check

    @app.exception_handler(ManifestTamperError)
    def manifest_tamper(_request: Request, exc: ManifestTamperError) -> JSONResponse:
        # Distinct from run failures (502): the guardrails themselves changed.
        return _error(500, "manifest_tamper_detected", changed=exc.changed)

    @app.exception_handler(_Unauthorized)
    def unauthorized(_request: Request, _exc: _Unauthorized) -> JSONResponse:
        return _error(401, "unauthorized: missing or invalid X-Sensei-Token")

    @app.exception_handler(_Forbidden)
    def forbidden(_request: Request, exc: _Forbidden) -> JSONResponse:
        return _error(403, f"forbidden: this credential lacks the {exc.scope!r} scope")

    auth = [Depends(require(None))]  # any valid credential
    run_auth, read_auth, write_auth, admin_auth = (
        [Depends(require(s))] for s in ("run", "memory-read", "memory-write", "admin"))

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "killed": switch.engaged()}

    @app.post("/run")
    def run(body: RunRequest, request: Request, who: Principal = Depends(require("run"))):
        if body.remember and not who.may("memory-write"):  # #50: keeping facts is a memory write
            event("gateway_scope_refused", {"path": request.url.path, "method": request.method, "kind": who.kind,
                                            "id": who.id, "needs": "memory-write", "has": sorted(who.scopes)})
            raise _Forbidden("memory-write")
        if switch.engaged():
            event("gateway_run_refused", {"reason": "kill switch engaged"})
            return _error(503, "kill switch engaged")
        executor.manifests.verify()  # Slice 24: raises ManifestTamperError -> 500
        try:
            # #44: the gateway's runs use memory (recall when LOCAL_ONLY; keep what the run established). #50: only
            # for a credential holding both memory scopes: recall reads the store, and the run may propose writes.
            result = executor.run_once(
                body.prompt, body.sensitivity_class, body.difficulty, max_cost_usd=body.max_cost_usd,
                memory=who.may("memory-read") and who.may("memory-write"), remember=body.remember,
            )
        except (BudgetExceeded, LoopDetected, KillSwitchEngaged) as e:
            return _halt_response(e)
        except VerificationFailed as e:
            return _error(
                422, "verification failed", report=e.report.to_dict(), total_est_cost_usd=e.total_est_cost_usd
            )
        except ManifestTamperError:
            raise
        except Exception as e:
            return _error(502, f"run failed: {type(e).__name__}: {e}")
        if executor.audit is not None:  # #73 (§5 slice 2): the run's receipt leaves the store with the response
            return {**dataclasses.asdict(result), "audit_receipt": executor.last_receipt}
        return dataclasses.asdict(result)

    @app.get("/posture", dependencies=admin_auth)
    def posture_now() -> dict:
        # Read-only: re-probes now and returns the same structure as the startup event.
        return probe().to_dict()

    @app.post("/kill", dependencies=auth)
    def kill() -> dict:
        switch.engage()
        event("kill_switch_engaged", {})
        return {"killed": True}

    @app.post("/revive", dependencies=admin_auth)
    def revive() -> dict:
        switch.disengage()
        event("kill_switch_disengaged", {})
        return {"killed": False}

    def egress_today() -> dict:
        # Slice 23: today's API egress per destination (calls, bytes); never content.
        day = _utc_today()
        if egress_path is None:
            return {"day_utc": day, "by_destination": {}}
        return EgressLog(egress_path).summary(day)

    @app.get("/costs", dependencies=run_auth)
    def costs() -> dict:
        if not ledger_path.exists():
            return {"basis": "estimated", "total_est_cost_usd": 0.0, "by_route": {}, "by_day": {},
                    "egress": egress_today()}
        ledger = CostLedger(ledger_path)
        return {
            "basis": "estimated",
            "total_est_cost_usd": ledger.total_est_cost_usd,
            "by_route": ledger.by_route(),
            "by_day": ledger.by_day(),
            "egress": egress_today(),
        }

    @app.get("/memory/beliefs", dependencies=read_auth)
    def beliefs() -> list[dict]:
        return [{"id": e["id"], "fact": e["fact"], "category": e["category"]} for e in memory_store.list_beliefs()]

    @app.get("/memory/pending", dependencies=read_auth)
    def pending() -> list[dict]:
        keys = ("id", "fact", "category", "source", "origin", "status")
        return [{k: e[k] for k in keys} for e in memory_store.list_pending()]

    @app.post("/memory/confirm", dependencies=write_auth)
    def confirm(body: ConfirmRequest):
        try:
            entry = memory_store.confirm(body.entry_id)
        except KeyError:
            return _error(404, "memory entry not found")
        event("memory_confirmed", {"entry_id": entry["id"]})
        return {"id": entry["id"], "status": entry["status"]}

    # ---- Slice 22: costs for today, the morning brief, the web UI ------------

    @app.get("/costs/today", dependencies=run_auth)
    def costs_today() -> dict:
        day = _utc_today()
        by_route = CostLedger(ledger_path).by_route(day=day) if ledger_path.exists() else {}
        return {"basis": "estimated", "day_utc": day, "total_est_cost_usd": sum(by_route.values()),
                "by_route": by_route}

    briefs = Path(brief_dir) if brief_dir is not None else None

    def brief_paths(day: str) -> tuple[Path, Path]:
        assert briefs is not None
        return briefs / f"{day}.md", briefs / f"{day}.json"

    @app.post("/brief/run", dependencies=run_auth)
    def brief_run():
        if switch.engaged():
            event("gateway_run_refused", {"reason": "kill switch engaged", "operation": "brief"})
            return _error(503, "kill switch engaged")
        if brief_fixture is None or briefs is None:
            return _error(409, "no brief data source configured (SENSEI_BRIEF_FIXTURE)")
        executor.manifests.verify()  # Slice 24
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        cost = CostLedger(ledger_path).by_day().get(yesterday, 0.0) if ledger_path.exists() else 0.0
        # Slice 31: everything the prompt is built from, resolved now, so a resume re-derives it.
        params = {"fixture": str(brief_fixture), "brief_dir": str(briefs), "day": date.today().isoformat(),
                  "pending_count": len(memory_store.list_pending()), "yesterday_cost_usd": cost}
        try:
            with executor.run_scope(BRIEF_FAMILY, workflow={"kind": "brief", "params": params}):
                return run_brief_workflow(executor, params, trace)
        except ManifestTamperError:
            raise
        except Exception as e:
            return _halt_response(e) or _error(502, f"brief failed: {type(e).__name__}: {e}")

    @app.post("/runs/{run_id}/resume", dependencies=run_auth)
    def resume(run_id: str):
        # Slice 31: a resumed run meets the same gates as a new one.
        if switch.engaged():
            event("gateway_run_refused", {"reason": "kill switch engaged", "operation": "resume"})
            return _error(503, "kill switch engaged")
        executor.manifests.verify()
        try:
            record, result = resume_run(executor, run_id, trace)
        except KeyError:
            return _error(404, "run record not found")
        except RunNotResumable as e:
            return _error(409, str(e))
        except ManifestTamperError:
            raise
        except Exception as e:
            return _halt_response(e) or _error(502, f"resumed run failed: {type(e).__name__}: {e}")
        return {"run_id": record["run_id"], "status": record["status"],
                "reused_steps": record["resumes"][-1]["reused_steps"], "steps": len(record["steps"]),
                "result": result}

    @app.get("/brief/today", dependencies=run_auth)
    def brief_today():
        if briefs is None:
            return _error(409, "no brief data source configured (SENSEI_BRIEF_FIXTURE)")
        md, status = brief_paths(date.today().isoformat())
        if not md.is_file() or not status.is_file():
            return _error(404, "no brief yet today")
        return {**json.loads(status.read_text(encoding="utf-8")), "text": md.read_text(encoding="utf-8")}

    @app.get("/", include_in_schema=False)
    def root_redirect():
        return RedirectResponse("/ui", status_code=307)  # the bare address opens the UI

    @app.get("/ui", include_in_schema=False)
    def ui_shell():
        # Public on purpose: a token-entry page with no data. A browser cannot send
        # X-Sensei-Token on navigation; the page sends it on every request it makes.
        return FileResponse(UI_DIR / "index.html", media_type="text/html",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/ui/app/{name}", dependencies=auth, include_in_schema=False)
    def ui_app(name: str):
        if name not in UI_APP_FILES:
            return _error(404, "not found")
        return FileResponse(UI_DIR / name, media_type=UI_APP_FILES[name],
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.delete("/memory/{entry_id}", dependencies=write_auth)
    def delete(entry_id: str):
        try:
            memory_store.delete(entry_id)
        except KeyError:
            return _error(404, "memory entry not found")
        event("memory_deleted", {"entry_id": entry_id})
        return {"deleted": entry_id}

    # ---- #50: scoped tokens, issued, listed and revoked by an admin credential ------------------------

    @app.post("/tokens", dependencies=admin_auth)
    def token_issue(body: TokenRequest):
        if token_store is None:
            return _error(409, "scoped tokens aren't enabled on this gateway")
        try:
            new, record = token_store.issue(body.name, parse_scopes(",".join(body.scopes)),
                                            parse_duration(body.expires_in))
        except ValueError as e:
            return _error(422, str(e))
        event("token_issued", {"id": record["id"], "scopes": record["scopes"], "expires_at": record["expires_at"]})
        return {**record, "token": new, "note": "shown once: store it now; Sensei keeps only its hash"}

    @app.get("/tokens", dependencies=admin_auth)
    def token_list():
        return [] if token_store is None else token_store.list()

    @app.delete("/tokens/{token_id}", dependencies=admin_auth)
    def token_revoke(token_id: str):
        if token_store is None:
            return _error(409, "scoped tokens aren't enabled on this gateway")
        try:
            record = token_store.revoke(token_id)
        except KeyError:
            return _error(404, "token not found")
        event("token_revoked", {"id": token_id})
        return record

    return app


def local_setup(home: Path, environ: dict[str, str] | None = None) -> tuple[Executor, TraceWriter, KillSwitch]:
    """The executor over a Sensei home, configured from the environment (#46):

    SENSEI_BACKENDS=real (default): Ollama for local_private (SENSEI_LOCAL_MODEL; SENSEI_OLLAMA_URL), Kimi for
    cheap_api (its key from SENSEI_KEY_SOURCE: the Keychain, or KIMI_API_KEY), a fake frontier_api.
    SENSEI_BACKENDS=fake: a fake client on every route, and keyword memory search (no embedding model): a smoke
    check with no model and no key. The posture probe names every fake client.
    SENSEI_AUDIT=on (#70): every run also writes the tamper-evident audit record (<home>/audit/), signed with the
    key SENSEI_KEY_SOURCE names (the Keychain's sensei-audit-signing-key, or SENSEI_AUDIT_SIGNING_KEY). Off (the
    default) in this slice: turning it on is the owner's explicit choice, once a key exists.
    """
    from sensei_core.calibrated import CalibratedPolicy
    from sensei_core.clients import KimiClient, OllamaClient
    from sensei_core.config import load_budgets, load_models
    from sensei_core.credentials import KIMI_KEY_SERVICE, key_where, secret_reader
    from sensei_core.router import FakeClient, Router

    from sensei_core.egress import load_egress_policy

    env = os.environ if environ is None else environ
    load_egress_policy(environ=env)  # #46: a policy that won't load (a SENSEI_OLLAMA_URL it doesn't recognise) stops here
    backends = env.get(BACKENDS_ENV, "real").strip() or "real"
    if backends not in BACKENDS:
        raise GatewayConfigError(f"{BACKENDS_ENV} must be one of {', '.join(BACKENDS)}, not {backends!r}")
    routes = load_models()
    local_model = env.get("SENSEI_LOCAL_MODEL", routes["local_private"].model)
    routes["local_private"] = dataclasses.replace(routes["local_private"], model=local_model)

    trace = TraceWriter(home / "traces" / "gateway.jsonl", run_id="gateway", session_id="local")
    egress = EgressLog(home / "egress.jsonl")
    switch = KillSwitch(home / KILL_FILE, trace)
    if backends == "fake":
        clients = {name: FakeClient(f"fake {name} response") for name in ("local_private", "cheap_api", "frontier_api")}
        memory = RunMemory.for_root(home / "memory", use_index=False)
    else:
        clients = {
            "local_private": OllamaClient.for_route(routes["local_private"]),
            "cheap_api": KimiClient.for_route(routes["cheap_api"], key=secret_reader(KIMI_KEY_SERVICE, env),  # Slice 35
                                              key_where=key_where(KIMI_KEY_SERVICE, env)),
            "frontier_api": FakeClient("fake frontier_api response"),
        }
        memory = RunMemory.for_root(home / "memory")
    audit_mode = env.get(AUDIT_ENV, "off").strip() or "off"
    if audit_mode not in ("on", "off"):
        raise GatewayConfigError(f"{AUDIT_ENV} must be on or off, not {audit_mode!r}")
    audit = None
    if audit_mode == "on":
        from sensei_core.audit import AuditStore, load_signer

        audit = AuditStore(home, load_signer(env))  # a new store without its key refuses to start
    executor = Executor(
        Router(routes, trace=trace),
        clients,
        trace=trace,
        egress=egress,
        budgets=load_budgets(),
        kill_switch=switch,
        runs=RunStore(home / "runs"),
        calibrated=CalibratedPolicy.load(),  # #34: None unless routing.toml enables a graduated family
        memory=memory,  # #44: the store the /memory endpoints review
        audit=audit,  # #70: the tamper-evident record, when SENSEI_AUDIT=on
    )
    return executor, trace, switch


def main(argv: list[str] | None = None) -> None:
    """Serve a real local setup on 127.0.0.1: Ollama for local_private, Kimi for cheap_api, a fake frontier_api."""
    import argparse

    import uvicorn

    ap = argparse.ArgumentParser(prog="python -m sensei_core.gateway")
    ap.add_argument("--strict", action="store_true", help="refuse to start if the containment probe has a fail")
    args = ap.parse_args(argv)
    home = Path(os.environ.get("SENSEI_HOME", Path.home() / ".sensei"))
    try:
        executor, trace, switch = local_setup(home)
    except (GatewayConfigError, ValueError) as e:  # a bad SENSEI_* setting, or an egress policy that won't load
        raise SystemExit(f"Sensei gateway not started: {e}") from None
    fixture = os.environ.get("SENSEI_BRIEF_FIXTURE")
    try:
        # #50: scoped tokens live beside the data; an OIDC issuer, if configured, is verified through egress.
        oidc = OidcVerifier.from_env(log=EgressLog(home / "egress.jsonl"))
        app = create_app(executor, trace.path, MemoryStore(home / "memory"), trace,
                         brief_fixture=fixture, brief_dir=home / "briefs", egress_path=home / "egress.jsonl",
                         kill_switch=switch, strict=args.strict or None,
                         token_store=TokenStore(home / TOKENS_FILE), oidc=oidc)
    except (GatewayConfigError, ValueError) as e:  # ValueError: an OIDC setting that can't be used
        raise SystemExit(f"Sensei gateway not started: {e}") from None
    print(format_posture(app.state.posture), file=sys.stderr, flush=True)
    host = bind_host()
    uvicorn.run(app, host=host, port=int(os.environ.get("SENSEI_GATEWAY_PORT", "8765")))


def bind_host(environ: dict[str, str] | None = None) -> str:
    """127.0.0.1 unless SENSEI_GATEWAY_ALLOW_LAN is exactly "1" (explicit opt-in, warned)."""
    env = os.environ if environ is None else environ
    if env.get(ALLOW_LAN_ENV) == "1":
        log.warning(
            "%s=1: binding 0.0.0.0 — the gateway is reachable from every device on this network, "
            "protected only by its token. Prefer Tailscale; unset this to return to localhost.", ALLOW_LAN_ENV)
        return "0.0.0.0"
    return "127.0.0.1"


if __name__ == "__main__":
    main()
