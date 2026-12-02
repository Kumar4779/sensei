"""Egress log (Slice 23) and egress enforcement (#42).

The log: one line per call that leaves the machine, in <SENSEI_HOME>/egress.jsonl (or the log a caller
names). A model call on an API route (tier cheap_api or frontier_api) records timestamp, route, model,
destination host, request and response sizes in bytes (UTF-8 payload, not HTTP framing), and a SHA-256
digest of the outbound prompt, so a given prompt can later be matched to its call without the log ever
holding it. A speech call (#19) records the same for binary payloads: sizes in bytes, a digest of the raw
request bytes, and the content type. Content is NEVER written: no prompt, no response, no audio. Local
routes write nothing.

Failed calls are logged too (ok=false, response_bytes=0, error_class), because a request may already have
left the machine before the failure.

Enforcement (#42): the destinations core may connect to are declared per backend and purpose in
egress.toml, a guardrail manifest next to tools.toml and models.toml. Every outbound connection core makes
goes through an EgressGuard, which checks the destination's origin (scheme, host, port) against that list
before the request is sent, and checks every redirect hop the same way. An unlisted destination is refused
before a byte leaves: the refusal is written to the egress log (decision "blocked") and the caller gets
EgressBlocked. It is fail-closed (the Executor stops the run: never a retry, never another route or host).

The local model in a container (#46): Ollama is listed on loopback, and inside a container loopback is the
container. SENSEI_OLLAMA_URL names the Ollama server instead; the policy accepts it as the "ollama" backend only if
egress.toml's [local_model_hosts] lists its host (http, Ollama's port). Anything else refuses to load: the
allowlist is never widened by an environment variable alone.

The OIDC issuer (#50): when the gateway verifies OIDC tokens, it fetches the issuer's discovery document and JWKS.
SENSEI_OIDC_ISSUER (and SENSEI_OIDC_JWKS_URL, if the keys live elsewhere) name those origins; the policy adds them
for backend "oidc" only, https only, and only if egress.toml's [oidc_issuer] rule is present. No content is sent:
the fetches are GETs of public keys, and each is logged.

The mode is egress.toml's choice: "enforce" (the default), or "log_only" for local development, which
records an unlisted destination (decision "unlisted_log_only") and lets the call through. Every egress-log
line carries the mode that was active when it was written ("egress_mode").
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sensei_core.private import append_private

API_TIERS = frozenset({"cheap_api", "frontier_api"})
EGRESS_POLICY_PATH = Path(__file__).with_name("egress.toml")
ENFORCE, LOG_ONLY = "enforce", "log_only"
MODES = (ENFORCE, LOG_ONLY)
DEFAULT_PORTS = {"https": 443, "http": 80}
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
OLLAMA_URL_ENV = "SENSEI_OLLAMA_URL"  # #46: where the local model server is, when it isn't this machine's loopback
OIDC_ISSUER_ENV = "SENSEI_OIDC_ISSUER"  # #50: the OIDC issuer the gateway trusts, a deliberate destination
OIDC_JWKS_ENV = "SENSEI_OIDC_JWKS_URL"  # #50: its JWKS, when not at the issuer's discovered jwks_uri on its origin
REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 5
# Dropped from a redirected request whose origin differs from the one it was sent to.
CREDENTIAL_HEADERS = frozenset({"authorization", "xi-api-key", "cookie", "x-api-key"})


def prompt_digest(prompt: str) -> str:
    return "sha256:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def bytes_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# ---- the policy ---------------------------------------------------------------------------------


class EgressPolicyError(ValueError):
    """egress.toml is malformed. Nothing is sent under a policy that can't be read."""


Origin = tuple[str, str, int]  # scheme, host, port


def origin(url: str) -> Origin:
    """A URL's origin. Raises ValueError for one that has no usable scheme or host."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in DEFAULT_PORTS or not host:
        raise ValueError(f"not an http(s) URL with a host: {scheme or '?'}://{host or '?'}")
    return scheme, host, parts.port or DEFAULT_PORTS[scheme]


def origin_str(o: Origin) -> str:
    scheme, host, port = o
    shown = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown}" + ("" if port == DEFAULT_PORTS[scheme] else f":{port}")


def safe_origin(url: str) -> str:
    """The origin to name in a log line or an error: never a path or a query (they can carry data)."""
    try:
        return origin_str(origin(url))
    except ValueError:
        return "unparseable"


@dataclass(frozen=True)
class Destination:
    backend: str
    purpose: str
    origin: Origin
    local: bool = False

    @property
    def host(self) -> str:
        return self.origin[1]


@dataclass(frozen=True)
class EgressPolicy:
    mode: str
    destinations: tuple[Destination, ...]
    configured_local: Destination | None = None  # #46: the SENSEI_OLLAMA_URL server, when one is configured
    oidc: tuple[Destination, ...] = ()  # #50: the configured OIDC issuer's origins, for backend "oidc" only

    def match(self, backend: str, url: str) -> Destination | None:
        try:
            o = origin(url)
        except ValueError:
            return None
        return next((d for d in self.destinations if d.backend == backend and d.origin == o), None)

    def backends(self) -> list[str]:
        return sorted({d.backend for d in self.destinations})


def load_egress_policy(path: str | Path | None = None, environ: dict[str, str] | None = None) -> EgressPolicy:
    """Parse egress.toml (or `path`), refusing one that changed since this process pinned it (Slice 24).

    SENSEI_OLLAMA_URL (in `environ`, default os.environ) adds the named local model server, if [local_model_hosts]
    recognises it; otherwise the policy refuses to load (#46)."""
    from sensei_core.config import _read_manifest

    path = Path(path) if path is not None else EGRESS_POLICY_PATH
    env = os.environ if environ is None else environ
    data = _read_manifest(path)
    mode = data.get("mode", ENFORCE)
    if mode not in MODES:
        raise EgressPolicyError(f"{path.name}: mode must be one of {', '.join(MODES)}, not {mode!r}")
    raw = data.get("destination", [])
    if not isinstance(raw, list):
        raise EgressPolicyError(f"{path.name}: [[destination]] must be an array of tables")
    destinations = []
    for i, d in enumerate(raw):
        if not isinstance(d, dict) or not all(isinstance(d.get(k), str) and d[k] for k in ("backend", "purpose", "url")):
            raise EgressPolicyError(f"{path.name}: destination {i} needs backend, purpose and url strings")
        try:
            o = origin(d["url"])
        except ValueError as e:
            raise EgressPolicyError(f"{path.name}: destination {i}: {e}") from None
        local = d.get("local", False) is True
        if local and o[1] not in LOOPBACK_HOSTS:
            raise EgressPolicyError(f"{path.name}: destination {i} is marked local but {o[1]} is not loopback")
        if o[0] != "https" and not local:
            raise EgressPolicyError(f"{path.name}: destination {i}: a destination off the machine must be https")
        destinations.append(Destination(d["backend"], d["purpose"], o, local))
    configured = _configured_local(path.name, data.get("local_model_hosts"), env.get(OLLAMA_URL_ENV, "").strip(),
                                   destinations)
    if configured is not None:
        destinations.append(configured)
    oidc = _configured_oidc(path.name, data.get("oidc_issuer"), env)
    destinations += oidc
    return EgressPolicy(mode, tuple(destinations), configured, tuple(oidc))


def _configured_oidc(name: str, rule: Any, env: dict[str, str]) -> list[Destination]:
    """The OIDC issuer's origins (#50), named by SENSEI_OIDC_ISSUER / SENSEI_OIDC_JWKS_URL, for backend "oidc"."""
    urls = [(k, env.get(k, "").strip()) for k in (OIDC_ISSUER_ENV, OIDC_JWKS_ENV)]
    urls = [(k, u) for k, u in urls if u]
    if not urls:
        return []
    if not isinstance(rule, dict) or rule.get("backend") != "oidc":
        raise EgressPolicyError(f"{OIDC_ISSUER_ENV} is set, but {name} has no [oidc_issuer] rule for backend \"oidc\"")
    out: list[Destination] = []
    for key, url in urls:
        try:
            o = origin(url)
        except ValueError as e:
            raise EgressPolicyError(f"{key}: {e}") from None
        if o[0] != "https":
            raise EgressPolicyError(f"{key} must be https: {origin_str(o)}; the allowlist is not widened")
        if all(d.origin != o for d in out):
            out.append(Destination("oidc", f"the OIDC issuer's discovery document and keys ({key})", o, False))
    return out


def _configured_local(name: str, rule: Any, url: str, listed: list[Destination]) -> Destination | None:
    """The local model server SENSEI_OLLAMA_URL names, if it is already listed or [local_model_hosts] recognises it."""
    if not url:
        return None
    try:
        o = origin(url)
    except ValueError as e:
        raise EgressPolicyError(f"{OLLAMA_URL_ENV}: {e}") from None
    if any(d.backend == "ollama" and d.origin == o for d in listed):
        return None  # this machine's loopback: already allowed
    if not isinstance(rule, dict):
        raise EgressPolicyError(f"{OLLAMA_URL_ENV} names {origin_str(o)}, but {name} has no [local_model_hosts]")
    hosts, port = rule.get("hosts"), rule.get("port")
    if rule.get("backend") != "ollama" or not isinstance(hosts, list) or not isinstance(port, int):
        raise EgressPolicyError(f"{name}: [local_model_hosts] needs backend = \"ollama\", hosts (a list) and port")
    scheme, host, got_port = o
    if scheme != "http" or got_port != port or host not in {str(h).lower() for h in hosts}:
        raise EgressPolicyError(
            f"{OLLAMA_URL_ENV} names {origin_str(o)}, which {name}'s [local_model_hosts] doesn't recognise as the local "
            f"model server (http, port {port}, host one of {', '.join(hosts)}); the allowlist is not widened")
    return Destination("ollama", f"the local model server named by {OLLAMA_URL_ENV}", o, True)


class EgressBlocked(RuntimeError):
    """A connection to a destination egress.toml doesn't list for this backend; refused before sending.

    Fail-closed: the Executor stops the run (no retry, no other route). Names the origin only, never a path,
    a query or a payload.
    """

    fail_closed = True
    error_class = "egress_blocked"

    def __init__(self, backend: str, destination: str, redirect_from: str | None = None) -> None:
        via = f" (a redirect from {redirect_from})" if redirect_from else ""
        super().__init__(f"egress blocked: backend {backend!r} may not connect to {destination}{via}; "
                         "it is not in the egress policy (egress.toml)")
        self.backend = backend
        self.destination = destination
        self.redirect_from = redirect_from


# ---- the log ------------------------------------------------------------------------------------


def default_egress_path() -> Path:
    return Path(os.environ.get("SENSEI_HOME", Path.home() / ".sensei")) / "egress.jsonl"


class EgressLog:
    def __init__(self, path: str | Path, policy: EgressPolicy | None = None) -> None:
        self.path = Path(path)
        self._policy = policy

    @property
    def mode(self) -> str:
        if self._policy is None:
            self._policy = load_egress_policy()
        return self._policy.mode

    def _append(self, line: dict[str, Any]) -> dict[str, Any]:
        line = {"timestamp": datetime.now(timezone.utc).isoformat(), **line}
        line.setdefault("egress_mode", self.mode)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        append_private(self.path, json.dumps(line, sort_keys=True) + "\n")  # Slice 33: 0600
        _audit(line)
        return line

    def record(
        self,
        *,
        route: str,
        model: str,
        host: str,
        prompt: str,
        response: str | None,
        error_class: str | None = None,
    ) -> dict[str, Any]:
        line = {
            "route": route,
            "model": model,
            "destination_host": host,
            "request_bytes": len(prompt.encode("utf-8")),
            "response_bytes": 0 if response is None else len(response.encode("utf-8")),
            "prompt_sha256": prompt_digest(prompt),
            "ok": error_class is None,
        }
        if error_class is not None:
            line["error_class"] = error_class
        return self._append(line)

    def record_transfer(
        self,
        *,
        backend: str,
        purpose: str,
        model: str,
        host: str,
        request: bytes,
        content_type: str,
        response_bytes: int,
        error_class: str | None = None,
    ) -> dict[str, Any]:
        """A call with a binary payload (#19: speech): sizes and a digest of the raw request bytes."""
        line = {
            "backend": backend,
            "purpose": purpose,
            "model": model,
            "destination_host": host,
            "content_type": content_type,
            "request_bytes": len(request),
            "response_bytes": response_bytes,
            "request_sha256": bytes_digest(request),
            "ok": error_class is None,
        }
        if error_class is not None:
            line["error_class"] = error_class
        return self._append(line)

    def record_policy(self, *, decision: str, mode: str, backend: str, destination: str, host: str,
                      redirect_from: str | None = None) -> dict[str, Any]:
        """A policy decision (#42): "blocked" (nothing was sent) or "unlisted_log_only" (sent, in log-only mode)."""
        line: dict[str, Any] = {
            "decision": decision,
            "egress_mode": mode,
            "backend": backend,
            "destination": destination,
            "destination_host": host,
            "ok": decision != "blocked",
        }
        if decision == "blocked":
            line.update(request_bytes=0, response_bytes=0, error_class=EgressBlocked.__name__)
        if redirect_from is not None:
            line["redirect_from"] = redirect_from
        return self._append(line)

    def record_exchange(self, *, backend: str, purpose: str, destination: str, host: str, method: str,
                        request: bytes, status: int | None, response_bytes: int, redirect_to: str | None = None,
                        error_class: str | None = None) -> dict[str, Any]:
        """One HTTP exchange (MCPShield slice 5, #64: an HTTP MCP server's requests): origin, method, status, sizes
        and a digest of the request body. Never a path, a query, a header or a payload."""
        line: dict[str, Any] = {
            "backend": backend,
            "purpose": purpose,
            "destination": destination,
            "destination_host": host,
            "method": method,
            "status": status,
            "request_bytes": len(request),
            "response_bytes": response_bytes,
            "request_sha256": bytes_digest(request),
            "ok": error_class is None,
        }
        if redirect_to is not None:
            line["redirect_to"] = redirect_to
        if error_class is not None:
            line["error_class"] = error_class
        return self._append(line)

    def lines(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with self.path.open(encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def summary(self, day: str) -> dict[str, Any]:
        """Calls and bytes per destination for one UTC day ('YYYY-MM-DD'), and refusals per destination."""
        by_dest: dict[str, dict[str, int]] = defaultdict(lambda: {"calls": 0, "request_bytes": 0,
                                                                  "response_bytes": 0, "total_bytes": 0})
        blocked: dict[str, int] = defaultdict(int)
        for line in self.lines():
            if datetime.fromisoformat(line["timestamp"]).astimezone(timezone.utc).date().isoformat() != day:
                continue
            if "decision" in line:  # a policy line, not a call
                if line["decision"] == "blocked":
                    blocked[line["destination_host"]] += 1
                continue
            d = by_dest[line["destination_host"]]
            d["calls"] += 1
            d["request_bytes"] += line["request_bytes"]
            d["response_bytes"] += line["response_bytes"]
            d["total_bytes"] += line["request_bytes"] + line["response_bytes"]
        return {"day_utc": day, "by_destination": dict(sorted(by_dest.items())),
                "blocked_by_destination": dict(sorted(blocked.items()))}


def _audit(line: dict[str, Any]) -> None:
    """#70: inside an audited run, every egress-log line goes to the tamper-evident record too, tied to the run's
    id (the egress log itself carries none). The log's plain SHA-256 digests aren't copied: the record never holds a
    plain digest of content (specs/audit-trail.md §3.4). An append that fails raises AuditError."""
    from sensei_core import audit

    if audit.current() is None:
        return
    kind = ("egress.blocked" if line.get("decision") == "blocked" else "egress.unlisted" if "decision" in line
            else "egress.exchange" if "method" in line else "egress.transfer" if "content_type" in line
            else "egress.call")
    body = {k: v for k, v in line.items() if not k.endswith("_sha256") and k != "timestamp"}
    audit.record(kind, body, durable=kind == "egress.blocked")


def destination_host(client: object, provider: str) -> str:
    """The client's declared destination_host, else the route's provider name (no real API client yet)."""
    host = getattr(client, "destination_host", None)
    return host if isinstance(host, str) and host else provider


# ---- enforcement --------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib follows redirects itself, unchecked. Here a 3xx comes back as an HTTPError for the guard to judge."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_DIRECT = urllib.request.build_opener(_NoRedirect())


def network_transport(request: urllib.request.Request, timeout: float | None = None) -> Any:
    """The real network, with redirects left to the guard."""
    return _DIRECT.open(request, timeout=timeout)


def _redirected(request: urllib.request.Request, code: int, url: str) -> urllib.request.Request:
    """The next hop's request, as a browser would build it: 307/308 keep the method and body; 301/302 turn a
    POST into a GET, and 303 turns anything into a GET, without a body. Credentials stay with their origin."""
    keep_body = code in (307, 308)
    method = request.get_method()
    if not keep_body and (code == 303 or method == "POST"):
        method = "GET"
    same_origin = safe_origin(url) == safe_origin(request.full_url)
    headers = {}
    for name, value in request.header_items():
        low = name.lower()
        if not keep_body and low in ("content-type", "content-length"):
            continue
        if not same_origin and low in CREDENTIAL_HEADERS:
            continue
        headers[name] = value
    return urllib.request.Request(url, data=request.data if keep_body else None, headers=headers, method=method)


class EgressGuard:
    """The enforcement point for one backend's connections. Call it as urllib's urlopen(request, timeout=...).

    `transport` is what actually opens a connection (the network by default; tests pass a fake). The guard
    checks the destination before handing a request to it, and follows redirects itself so each hop is
    checked before it is sent. `log` is where refusals go: the caller's egress log when bound (the Executor
    binds its own), else <SENSEI_HOME>/egress.jsonl.
    """

    def __init__(self, backend: str, *, policy: EgressPolicy | None = None, log: EgressLog | None = None,
                 transport: Callable[..., Any] | None = None) -> None:
        self.backend = backend
        self.policy = policy if policy is not None else load_egress_policy()
        self.log = log
        self.transport = transport if transport is not None else network_transport

    @property
    def mode(self) -> str:
        return self.policy.mode

    def bind(self, log: EgressLog | None) -> None:
        """Send this guard's records to `log`, unless it already has one."""
        if self.log is None and log is not None:
            self.log = log

    def sink(self) -> EgressLog:
        return self.log if self.log is not None else EgressLog(default_egress_path(), self.policy)

    def check(self, url: str, *, redirect_from: str | None = None) -> Destination | None:
        """The listed destination for `url`; or, if it isn't listed, refuse it (enforce) or record it (log_only)."""
        found = self.policy.match(self.backend, url)
        if found is not None:
            return found
        dest = safe_origin(url)
        host = urllib.parse.urlsplit(url).hostname or dest
        via = safe_origin(redirect_from) if redirect_from else None
        if self.policy.mode == LOG_ONLY:
            self.sink().record_policy(decision="unlisted_log_only", mode=LOG_ONLY, backend=self.backend,
                                      destination=dest, host=host, redirect_from=via)
            return None
        self.sink().record_policy(decision="blocked", mode=ENFORCE, backend=self.backend, destination=dest,
                                  host=host, redirect_from=via)
        raise EgressBlocked(self.backend, dest, via)

    def __call__(self, request: urllib.request.Request | str, timeout: float | None = None) -> Any:
        if isinstance(request, str):
            request = urllib.request.Request(request)
        self.check(request.full_url)
        for _ in range(MAX_REDIRECTS + 1):
            try:
                return self.transport(request, timeout=timeout)
            except urllib.error.HTTPError as e:
                location = e.headers.get("Location") if e.code in REDIRECT_CODES and e.headers else None
                if not location:
                    raise
                e.close()
                target = urllib.parse.urljoin(request.full_url, location)
                self.check(target, redirect_from=request.full_url)  # before the next hop is sent
                request = _redirected(request, e.code, target)
        raise urllib.error.URLError(f"more than {MAX_REDIRECTS} redirects")

    def httpx_transport(self, inner: Any = None) -> Any:
        """An httpx transport (the `anthropic` SDK's HTTP layer) that checks every request, redirects included,
        before `inner` (the network by default) sends it."""
        import httpx2

        guard = self

        class GuardedTransport(httpx2.BaseTransport):
            def __init__(self) -> None:
                self.inner = inner if inner is not None else httpx2.HTTPTransport()

            def handle_request(self, request: Any) -> Any:
                guard.check(str(request.url))
                return self.inner.handle_request(request)

            def close(self) -> None:
                self.inner.close()

        return GuardedTransport()

    def httpx_async_transport(self, purpose: str, inner: Any = None) -> Any:
        """An async httpx2 transport (the MCP SDK's HTTP layer, MCPShield slice 5) that checks every request before
        `inner` (the network by default) sends it, and judges every redirect at its hop: a 3xx pointing to an
        unlisted origin is refused there (logged "blocked", EgressBlocked), whether or not the client would follow
        it. Every exchange, allowed or refused, is written to the egress log, loopback included."""
        import httpx2

        guard = self

        class GuardedAsyncTransport(httpx2.AsyncBaseTransport):
            def __init__(self) -> None:
                self.inner = inner if inner is not None else httpx2.AsyncHTTPTransport()

            async def handle_async_request(self, request: Any) -> Any:
                url = str(request.url)
                guard.check(url)  # before a byte is sent
                try:
                    body = bytes(request.content)
                except Exception:  # noqa: BLE001  (a streamed body: its size isn't known here)
                    body = b""
                where = dict(backend=guard.backend, purpose=purpose, destination=safe_origin(url),
                             host=request.url.host, method=request.method, request=body)
                try:
                    response = await self.inner.handle_async_request(request)
                except Exception as e:
                    guard.sink().record_exchange(**where, status=None, response_bytes=0,
                                                 error_class=type(e).__name__)
                    raise
                size = int(response.headers.get("content-length", 0) or 0)  # streamed (SSE) responses: 0
                location = response.headers.get("location") if response.status_code in REDIRECT_CODES else None
                target = urllib.parse.urljoin(url, location) if location else None
                guard.sink().record_exchange(**where, status=response.status_code, response_bytes=size,
                                             redirect_to=safe_origin(target) if target else None)
                if target is not None:
                    try:
                        guard.check(target, redirect_from=url)  # the hop, judged before anyone follows it
                    except EgressBlocked:
                        await response.aclose()
                        raise
                return response

            async def aclose(self) -> None:
                await self.inner.aclose()

        return GuardedAsyncTransport()


def bind_egress(client: object, log: EgressLog | None) -> None:
    """Point a client's guard (if it has one) at `log`, unless it already has a log."""
    guard = getattr(client, "egress_guard", None)
    if isinstance(guard, EgressGuard):
        guard.bind(log)
