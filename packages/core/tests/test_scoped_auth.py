"""#50: scoped tokens and OIDC verification, through one authorisation path.

No identity provider and no network: an RSA keypair is generated here, tokens are minted here, and the issuer's
discovery document and JWKS are served by a fake transport under core's egress guard.
"""

import io
import json
import os
import socket
import stat
import time
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from sensei_core import tokens as tokmod
from sensei_core.config import load_models
from sensei_core.egress import EgressBlocked, EgressLog, EgressPolicyError, load_egress_policy
from sensei_core.executor import Executor
from sensei_core.gateway import TOKEN_ENV, create_app
from sensei_core.memory import MemoryStore
from sensei_core.oidc import OidcConfig, OidcVerifier, scopes_from
from sensei_core.router import FakeClient, Router
from sensei_core.run_memory import RunMemory
from sensei_core.tokens import SCOPES, TokenError, TokenStore
from sensei_core.trace import TraceWriter, read_events

LEGACY = "legacy-owner-token-not-a-secret"
ISSUER = "https://id.example.test"
AUDIENCE = "sensei-gateway"
JWKS_URL = ISSUER + "/keys"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test tried to open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


# ---- the token store --------------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return TokenStore(tmp_path / "home" / "tokens.json")


def test_a_token_authenticates_with_exactly_its_scopes(store):
    token, record = store.issue("laptop", ["run", "memory-read"], timedelta(days=30))
    assert token.startswith("sst_") and record["scopes"] == ["run", "memory-read"]
    who = store.authenticate(token)
    assert (who.kind, who.id, who.scopes) == ("token", record["id"], frozenset({"run", "memory-read"}))
    assert who.may("run") and not who.may("admin")


def test_expired_revoked_unknown_and_tampered_tokens_are_refused(store):
    now = datetime.now(timezone.utc)
    old, _ = store.issue("old", ["run"], timedelta(hours=1), now=now - timedelta(hours=2))
    with pytest.raises(TokenError, match="expired"):
        store.authenticate(old)
    token, record = store.issue("phone", ["run"], timedelta(days=1))
    store.revoke(record["id"])
    with pytest.raises(TokenError, match="revoked"):
        store.authenticate(token)
    good, _ = store.issue("good", ["run"], timedelta(days=1))
    for bad in (good[:-1] + ("A" if good[-1] != "A" else "B"), "sst_000000000000_" + "x" * 43, "not-a-token"):
        with pytest.raises(TokenError):
            store.authenticate(bad)


def test_the_store_never_holds_a_plaintext_token(store):
    issued = [store.issue(f"t{i}", ["run"], timedelta(days=1))[0] for i in range(5)]
    raw = store.path.read_bytes()
    for token in issued:
        secret = token.split("_", 2)[2]  # sst_<id>_<secret>: the id has no "_", but the secret (base64url) may
        assert token.encode() not in raw and secret.encode() not in raw  # neither the token nor its secret part
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert all("sha256" not in r for r in store.list())  # listing shows no digest either


@pytest.mark.parametrize("scopes, expiry", [(["root"], "1d"), ([], "1d"), (["run"], "0d"), (["run"], "400d"),
                                            (["run"], "forever")])
def test_bad_scopes_and_expiries_are_refused(scopes, expiry):
    with pytest.raises(ValueError):
        tokmod.parse_scopes(",".join(scopes))
        tokmod.parse_duration(expiry)


def test_the_cli_issues_once_lists_without_secrets_and_revokes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SENSEI_HOME", str(tmp_path))
    tokmod.main(["issue", "--name", "cli", "--scopes", "run,admin", "--expires-in", "12h"])
    out = capsys.readouterr().out
    token = out.split("store it now): ")[1].strip()
    tid = json.loads(out.split("\n\ntoken")[0])["id"]
    assert token.encode() not in (tmp_path / "tokens.json").read_bytes()
    tokmod.main(["list"])
    assert token not in capsys.readouterr().out
    tokmod.main(["revoke", tid])
    with pytest.raises(TokenError, match="revoked"):
        tokmod.default_store().authenticate(token)


# ---- the gateway: scope enforcement per endpoint class ------------------------------------------------------


@pytest.fixture
def gw(tmp_path, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, LEGACY)
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="g", session_id="s")
    local = FakeClient("local answer")
    memory = MemoryStore(tmp_path / "memory")
    ex = Executor(Router(load_models(), trace=trace), {"local_private": local, "cheap_api": FakeClient("cheap"),
                                                       "frontier_api": FakeClient("f")},
                  trace=trace, memory=RunMemory(memory))
    tokens = TokenStore(tmp_path / "tokens.json")
    app = create_app(ex, trace.path, memory, trace, token_store=tokens)
    return TestClient(app), tokens, trace, memory, local


RUN_BODY = {"prompt": "hello", "sensitivity_class": "LOCAL_ONLY", "difficulty": "simple"}
# (method, path, json, scope) for every endpoint; None: any valid credential.
ENDPOINTS = [
    ("post", "/run", RUN_BODY, "run"),
    ("get", "/costs", None, "run"),
    ("get", "/costs/today", None, "run"),
    ("get", "/memory/beliefs", None, "memory-read"),
    ("get", "/memory/pending", None, "memory-read"),
    ("post", "/memory/confirm", {"entry_id": "0" * 32}, "memory-write"),
    ("delete", "/memory/" + "0" * 32, None, "memory-write"),
    ("get", "/posture", None, "admin"),
    ("post", "/revive", None, "admin"),
    ("get", "/tokens", None, "admin"),
    ("post", "/kill", None, None),
]


def call(client, method, path, body, headers):
    kw = {"headers": headers}
    if body is not None:
        kw["json"] = body
    return getattr(client, method)(path, **kw)


@pytest.mark.parametrize("scope", SCOPES)
def test_each_scope_opens_exactly_its_endpoint_class(gw, scope):
    client, tokens, trace, _, _ = gw
    token, _ = tokens.issue(scope, [scope], timedelta(days=1))
    for method, path, body, needs in ENDPOINTS:
        if path == "/kill":
            continue  # tested on its own: it engages the switch
        r = call(client, method, path, body, {"X-Sensei-Token": token})
        if needs == scope:
            assert r.status_code not in (401, 403), (scope, path, r.status_code)
        else:
            assert r.status_code == 403, (scope, path, r.status_code)
    refused = [e["payload"] for e in read_events(trace.path) if e["event_type"] == "gateway_scope_refused"]
    assert refused and all(p["kind"] == "token" and p["needs"] != scope for p in refused)
    assert token not in trace.path.read_text()


def test_any_valid_credential_can_stop_sensei_but_only_admin_can_revive_it(gw):
    client, tokens, _, _, _ = gw
    run_only, _ = tokens.issue("r", ["run"], timedelta(days=1))
    assert client.post("/kill", headers={"X-Sensei-Token": run_only}).status_code == 200
    assert client.post("/revive", headers={"X-Sensei-Token": run_only}).status_code == 403
    assert client.post("/revive", headers={"X-Sensei-Token": LEGACY}).status_code == 200


def test_the_legacy_token_keeps_every_scope(gw):
    client, _, _, _, _ = gw
    for method, path, body, _needs in ENDPOINTS:
        if path != "/kill":
            assert call(client, method, path, body, {"X-Sensei-Token": LEGACY}).status_code not in (401, 403), path


def test_expired_and_revoked_tokens_get_401_and_the_reason_is_logged(gw):
    client, tokens, trace, _, _ = gw
    expired, _ = tokens.issue("x", ["run"], timedelta(hours=1), now=datetime.now(timezone.utc) - timedelta(hours=3))
    revoked, rec = tokens.issue("y", ["run"], timedelta(days=1))
    assert client.post("/run", json=RUN_BODY, headers={"X-Sensei-Token": revoked}).status_code == 200
    tokens.revoke(rec["id"])
    for token in (expired, revoked):
        assert client.post("/run", json=RUN_BODY, headers={"X-Sensei-Token": token}).status_code == 401
    reasons = [e["payload"]["reason"] for e in read_events(trace.path) if e["event_type"] == "gateway_auth_failed"]
    assert reasons == ["expired", "revoked"]
    assert expired not in trace.path.read_text() and revoked not in trace.path.read_text()


def test_tokens_are_issued_listed_and_revoked_through_the_gateway_by_admin_only(gw):
    client, _, trace, _, _ = gw
    admin = {"X-Sensei-Token": LEGACY}
    r = client.post("/tokens", json={"name": "phone", "scopes": ["run"], "expires_in": "7d"}, headers=admin)
    assert r.status_code == 200
    new, tid = r.json()["token"], r.json()["id"]
    assert client.post("/run", json=RUN_BODY, headers={"Authorization": f"Bearer {new}"}).status_code == 200
    assert client.post("/tokens", json={"name": "x", "scopes": ["admin"]}, headers={"X-Sensei-Token": new}).status_code == 403
    listed = client.get("/tokens", headers=admin).json()
    assert [t["id"] for t in listed] == [tid] and new not in json.dumps(listed)
    assert client.delete(f"/tokens/{tid}", headers=admin).status_code == 200
    assert client.post("/run", json=RUN_BODY, headers={"X-Sensei-Token": new}).status_code == 401
    assert client.post("/tokens", json={"name": "bad", "scopes": ["root"]}, headers=admin).status_code == 422
    assert new not in trace.path.read_text()


def test_keeping_a_fact_needs_memory_write_and_recall_needs_both_memory_scopes(gw):
    client, tokens, trace, memory, local = gw
    memory.write("The user's dentist is Dr. Okafor")
    run_only, _ = tokens.issue("r", ["run"], timedelta(days=1))
    body = {**RUN_BODY, "prompt": "Who is my dentist?"}
    r = client.post("/run", json={**body, "remember": ["The user likes tea"]}, headers={"X-Sensei-Token": run_only})
    assert r.status_code == 403 and len(memory.list_beliefs()) == 1
    assert client.post("/run", json=body, headers={"X-Sensei-Token": run_only}).status_code == 200
    assert "Okafor" not in local.prompts[-1]  # a run-only credential gets no memory in its run
    both, _ = tokens.issue("m", ["run", "memory-read", "memory-write"], timedelta(days=1))
    client.post("/run", json=body, headers={"X-Sensei-Token": both})
    assert "Okafor" in local.prompts[-1]


# ---- OIDC ---------------------------------------------------------------------------------------------------


@pytest.fixture
def keys():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwks_of(private, kid="k1"):
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    return {"keys": [{**jwk, "kid": kid, "use": "sig", "alg": "RS256"}]}


def mint(private, *, iss=ISSUER, aud=AUDIENCE, exp_in=300, scope="sensei:run", kid="k1", sub="user-1", alg="RS256"):
    now = int(time.time())
    claims = {"iss": iss, "aud": aud, "sub": sub, "iat": now, "exp": now + exp_in}
    if scope is not None:
        claims["scope"] = scope
    return jwt.encode(claims, private, algorithm=alg, headers={"kid": kid})


class Issuer:
    """The fake network for one issuer: its discovery document and JWKS, and a record of what was fetched."""

    def __init__(self, jwks, jwks_uri=JWKS_URL):
        self.jwks, self.jwks_uri, self.fetched = jwks, jwks_uri, []

    def __call__(self, request, timeout=None):
        self.fetched.append(request.full_url)
        if request.full_url.endswith("/.well-known/openid-configuration"):
            body = {"issuer": ISSUER, "jwks_uri": self.jwks_uri}
        elif request.full_url == self.jwks_uri:
            body = self.jwks
        else:
            raise AssertionError(f"unexpected fetch {request.full_url}")
        return io.BytesIO(json.dumps(body).encode())


@pytest.fixture
def oidc_env(monkeypatch):
    monkeypatch.setenv("SENSEI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("SENSEI_OIDC_AUDIENCE", AUDIENCE)


def verifier(issuer_net, log):
    return OidcVerifier(OidcConfig(ISSUER, AUDIENCE), log=log, transport=issuer_net)


def test_the_oidc_accept_reject_matrix(oidc_env, keys, tmp_path):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    v = verifier(Issuer(jwks_of(keys)), EgressLog(tmp_path / "egress.jsonl"))
    ok = v.verify(mint(keys, scope="sensei:run sensei:memory-read openid"))
    assert (ok.kind, ok.id, ok.scopes) == ("oidc", "user-1", frozenset({"run", "memory-read"}))
    cases = {
        "expired": mint(keys, exp_in=-120),
        "wrong audience": mint(keys, aud="someone-else"),
        "wrong issuer": mint(keys, iss="https://evil.example.test"),
        "bad signature": mint(other),  # signed by another key, under our kid
        "no Sensei scopes in the token": mint(keys, scope="openid profile"),
        "unknown signing key": mint(keys, kid="rotated-away"),
        "algorithm 'HS256' not accepted": jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "exp": time.time() + 60},
                                                     "a-shared-secret-of-at-least-32-bytes!!", algorithm="HS256", headers={"kid": "k1"}),
        "algorithm 'none' not accepted": jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "x"}, None, algorithm="none"),
    }
    for reason, token in cases.items():
        with pytest.raises(TokenError) as caught:
            v.verify(token)
        assert caught.value.reason == reason, (reason, caught.value.reason)


def test_claims_map_onto_the_local_scopes_only(oidc_env):
    assert scopes_from({"scope": "sensei:admin sensei:root admin openid"}, "scope") == frozenset({"admin"})
    assert scopes_from({"scp": ["sensei:memory-write", "sensei:run"]}, "scp") == frozenset({"memory-write", "run"})
    assert scopes_from({"scope": 7}, "scope") == frozenset()


def test_the_jwks_fetch_goes_through_egress_and_is_logged(oidc_env, keys, tmp_path):
    net, log = Issuer(jwks_of(keys)), EgressLog(tmp_path / "egress.jsonl")
    v = verifier(net, log)
    v.verify(mint(keys))
    v.verify(mint(keys))
    assert net.fetched == [ISSUER + "/.well-known/openid-configuration", JWKS_URL]  # cached after the first
    lines = log.lines()
    assert [(l["backend"], l["purpose"], l["destination_host"]) for l in lines] == [
        ("oidc", "oidc_discovery", "id.example.test"), ("oidc", "oidc_jwks", "id.example.test")]


def test_a_jwks_on_an_undeclared_origin_is_refused_by_egress(oidc_env, keys, tmp_path):
    net, log = Issuer(jwks_of(keys), jwks_uri="https://keys.elsewhere.test/jwks"), EgressLog(tmp_path / "egress.jsonl")
    with pytest.raises(EgressBlocked):
        verifier(net, log).verify(mint(keys))
    assert net.fetched == [ISSUER + "/.well-known/openid-configuration"]  # the JWKS fetch never left
    assert log.lines()[-1]["decision"] == "blocked"


def test_the_issuer_is_a_deliberate_https_destination_for_oidc_only():
    policy = load_egress_policy(environ={"SENSEI_OIDC_ISSUER": ISSUER, "SENSEI_OIDC_JWKS_URL": "https://keys.test/jwks"})
    assert [d.origin[1] for d in policy.oidc] == ["id.example.test", "keys.test"]
    assert policy.match("oidc", JWKS_URL) and policy.match("kimi", JWKS_URL) is None
    assert load_egress_policy(environ={}).oidc == ()
    with pytest.raises(EgressPolicyError, match="https"):
        load_egress_policy(environ={"SENSEI_OIDC_ISSUER": "http://id.example.test"})


def test_oidc_config_needs_an_audience_and_https():
    assert OidcConfig.from_env({}) is None
    with pytest.raises(ValueError, match="AUDIENCE"):
        OidcConfig.from_env({"SENSEI_OIDC_ISSUER": ISSUER})
    with pytest.raises(ValueError, match="https"):
        OidcConfig.from_env({"SENSEI_OIDC_ISSUER": "http://x.test", "SENSEI_OIDC_AUDIENCE": "a"})


def test_an_oidc_token_and_a_local_token_pass_through_one_authorisation_path(oidc_env, keys, tmp_path, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, LEGACY)
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="g", session_id="s")
    ex = Executor(Router(load_models(), trace=trace), {"local_private": FakeClient("l")}, trace=trace)
    log = EgressLog(tmp_path / "egress.jsonl")
    client = TestClient(create_app(ex, trace.path, MemoryStore(tmp_path / "m"), trace,
                                   token_store=TokenStore(tmp_path / "tokens.json"),
                                   oidc=verifier(Issuer(jwks_of(keys)), log)))
    bearer = {"Authorization": f"Bearer {mint(keys, scope='sensei:run')}"}
    assert client.post("/run", json=RUN_BODY, headers=bearer).status_code == 200
    assert client.get("/posture", headers=bearer).status_code == 403
    expired = {"Authorization": f"Bearer {mint(keys, exp_in=-120)}"}
    assert client.post("/run", json=RUN_BODY, headers=expired).status_code == 401
    events = [e for e in read_events(trace.path) if e["event_type"] in ("gateway_scope_refused", "gateway_auth_failed")]
    assert [(e["event_type"], e["payload"]["kind"]) for e in events] == [("gateway_scope_refused", "oidc"),
                                                                         ("gateway_auth_failed", "oidc")]
    assert events[1]["payload"]["reason"] == "expired"


def test_without_an_issuer_a_jwt_is_refused(tmp_path, keys, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, LEGACY)
    trace = TraceWriter(tmp_path / "trace.jsonl", run_id="g", session_id="s")
    ex = Executor(Router(load_models(), trace=trace), {"local_private": FakeClient("l")}, trace=trace)
    client = TestClient(create_app(ex, trace.path, MemoryStore(tmp_path / "m"), trace))
    r = client.post("/run", json=RUN_BODY, headers={"Authorization": f"Bearer {mint(keys)}"})
    assert r.status_code == 401
    [failed] = [e["payload"] for e in read_events(trace.path) if e["event_type"] == "gateway_auth_failed"]
    assert failed["reason"] == "no OIDC issuer is configured"
