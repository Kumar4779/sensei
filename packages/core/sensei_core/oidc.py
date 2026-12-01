"""OIDC verification for the gateway (#50): JWTs from one configured issuer, mapped onto the local token scopes.

Configured from the environment (no issuer, no OIDC):
  SENSEI_OIDC_ISSUER        the issuer, exactly as it appears in tokens' `iss` (https)
  SENSEI_OIDC_AUDIENCE      the audience Sensei's tokens must carry in `aud`
  SENSEI_OIDC_JWKS_URL      optional: the issuer's JWKS, if not its discovery document's jwks_uri on its own origin
  SENSEI_OIDC_SCOPES_CLAIM  optional: the claim holding scopes (default `scope`, a space-separated string; a list
                            such as `scp` or `roles` works too)

A token is accepted only if:
  - its signature verifies against a key in the issuer's JWKS (RS256 or ES256; never `none`, never a shared secret);
  - `iss` is the configured issuer, `aud` includes the configured audience, and `exp` hasn't passed (30 s leeway);
  - it carries `sub`, and at least one Sensei scope: a scopes-claim value `sensei:<scope>`, for <scope> one of
    run, memory-read, memory-write, admin. Other values are ignored.
The result is the same Principal a local token gives, so both pass through one authorisation path.

The discovery document and the JWKS are fetched through core's egress guard as backend "oidc" (egress.toml's
[oidc_issuer] rule recognises only the configured issuer's origins), and each fetch is written to the egress log.
Keys are cached for 10 minutes; an unknown key id triggers at most one refetch a minute.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

import jwt

from sensei_core.egress import (OIDC_ISSUER_ENV, OIDC_JWKS_ENV, EgressGuard, EgressLog, EgressPolicy,
                                default_egress_path)
from sensei_core.tokens import SCOPES, Principal, TokenError

AUDIENCE_ENV = "SENSEI_OIDC_AUDIENCE"
SCOPES_CLAIM_ENV = "SENSEI_OIDC_SCOPES_CLAIM"
SCOPE_PREFIX = "sensei:"
ALGORITHMS = ("RS256", "ES256")
LEEWAY_S = 30
JWKS_TTL_S = 600
REFETCH_MIN_S = 60


class OidcConfigError(ValueError):
    pass


@dataclass(frozen=True)
class OidcConfig:
    issuer: str
    audience: str
    jwks_url: str | None = None
    scopes_claim: str = "scope"

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "OidcConfig | None":
        env = os.environ if environ is None else environ
        issuer = env.get(OIDC_ISSUER_ENV, "").strip()
        if not issuer:
            return None
        audience = env.get(AUDIENCE_ENV, "").strip()
        if not audience:
            raise OidcConfigError(f"{OIDC_ISSUER_ENV} is set but {AUDIENCE_ENV} isn't: tokens must name an audience")
        if urllib.parse.urlsplit(issuer).scheme != "https":
            raise OidcConfigError(f"{OIDC_ISSUER_ENV} must be an https URL")
        return cls(issuer, audience, env.get(OIDC_JWKS_ENV, "").strip() or None,
                   env.get(SCOPES_CLAIM_ENV, "").strip() or "scope")


def scopes_from(claims: dict[str, Any], claim: str) -> frozenset[str]:
    raw = claims.get(claim)
    values = raw.split() if isinstance(raw, str) else [v for v in raw if isinstance(v, str)] if isinstance(raw, list) else []
    return frozenset(v[len(SCOPE_PREFIX):] for v in values if v.startswith(SCOPE_PREFIX) and v[len(SCOPE_PREFIX):] in SCOPES)


class OidcVerifier:
    def __init__(self, config: OidcConfig, *, log: EgressLog | None = None, policy: EgressPolicy | None = None,
                 transport: Callable[..., Any] | None = None, clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.guard = EgressGuard("oidc", policy=policy, log=log, transport=transport)
        self.clock = clock
        self._keys: jwt.PyJWKSet | None = None
        self._fetched_at = 0.0
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None, *, log: EgressLog | None = None) -> "OidcVerifier | None":
        config = OidcConfig.from_env(environ)
        return None if config is None else cls(config, log=log)

    # ---- fetching, through the egress guard, logged ---------------------------------------------

    def _get(self, url: str, purpose: str) -> dict[str, Any]:
        request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        error, body = None, b""
        try:
            with self.guard(request, timeout=10) as response:
                body = response.read()
            return json.loads(body.decode("utf-8"))
        except (OSError, ValueError) as e:
            error = type(e).__name__
            raise TokenError(f"the issuer's {purpose} couldn't be fetched ({error})") from None
        finally:
            sink = self.guard.log if self.guard.log is not None else EgressLog(default_egress_path(), self.guard.policy)
            if error is not None or body:
                sink.record_transfer(backend="oidc", purpose=purpose, model="", host=urllib.parse.urlsplit(url).hostname or "",
                                     request=b"", content_type="application/json", response_bytes=len(body),
                                     error_class=error)

    def _jwks_url(self) -> str:
        if self.config.jwks_url:
            return self.config.jwks_url
        doc = self._get(self.config.issuer.rstrip("/") + "/.well-known/openid-configuration", "oidc_discovery")
        if doc.get("issuer") != self.config.issuer or not isinstance(doc.get("jwks_uri"), str):
            raise TokenError("the issuer's discovery document doesn't match the configured issuer")
        return doc["jwks_uri"]

    def _refresh(self) -> None:
        self._keys = jwt.PyJWKSet.from_dict(self._get(self._jwks_url(), "oidc_jwks"))
        self._fetched_at = self.clock()

    def _key(self, kid: str | None) -> Any:
        with self._lock:
            now = self.clock()
            if self._keys is None or now - self._fetched_at > JWKS_TTL_S:
                self._refresh()
            found = self._find(kid)
            if found is None and now - self._fetched_at > REFETCH_MIN_S:
                self._refresh()  # a rotated key: one refetch, at most once a minute
                found = self._find(kid)
            if found is None:
                raise TokenError("unknown signing key")
            return found

    def _find(self, kid: str | None) -> Any:
        keys = self._keys.keys if self._keys is not None else []
        matches = [k for k in keys if kid is None or k.key_id == kid]
        return matches[0] if len(matches) == 1 or (kid is not None and matches) else None

    # ---- verifying -----------------------------------------------------------------------------

    def verify(self, token: str) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise TokenError("malformed") from None
        alg = header.get("alg")
        if alg not in ALGORITHMS:
            raise TokenError(f"algorithm {alg!r} not accepted")
        key = self._key(header.get("kid"))
        try:
            claims = jwt.decode(token, key.key, algorithms=[alg], audience=self.config.audience,
                                issuer=self.config.issuer, leeway=LEEWAY_S,
                                options={"require": ["exp", "iss", "aud", "sub"]})
        except jwt.ExpiredSignatureError:
            raise TokenError("expired") from None
        except jwt.InvalidAudienceError:
            raise TokenError("wrong audience") from None
        except jwt.InvalidIssuerError:
            raise TokenError("wrong issuer") from None
        except jwt.InvalidSignatureError:
            raise TokenError("bad signature") from None
        except jwt.PyJWTError as e:
            raise TokenError(f"invalid ({type(e).__name__})") from None
        scopes = scopes_from(claims, self.config.scopes_claim)
        if not scopes:
            raise TokenError("no Sensei scopes in the token")
        return Principal("oidc", str(claims["sub"]), scopes)
