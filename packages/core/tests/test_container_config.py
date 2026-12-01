"""#46: the core container's runtime contract, tested without a container.

Configuration comes from the environment; keys come from an explicitly chosen source; the local model server in a
container is named by SENSEI_OLLAMA_URL and accepted only if egress.toml recognises it. The image itself is checked
by container/smoke.sh (CI's container job).
"""

import socket
from pathlib import Path

import pytest

from sensei_core.clients import OLLAMA_BASE_URL, KimiClient, OllamaClient, ollama_base_url
from sensei_core.credentials import KIMI_KEY_SERVICE, key_source, secret_reader
from sensei_core.egress import EgressBlocked, EgressGuard, EgressPolicyError, load_egress_policy
from sensei_core.gateway import GatewayConfigError, local_setup
from sensei_core.router import FakeClient
from sensei_core.run_memory import RunMemory

CORE = Path(__file__).resolve().parents[1]
HOST = "http://host.docker.internal:11434"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test tried to open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


# ---- the local model server in a container: recognised, never a silent widening ---------------------------


def test_unset_the_policy_is_exactly_the_shipped_allowlist():
    plain = load_egress_policy(environ={})
    assert plain.configured_local is None
    assert {d.origin[1] for d in plain.destinations if d.backend == "ollama"} == {"localhost", "127.0.0.1"}


def test_the_container_host_is_accepted_for_ollama_only():
    policy = load_egress_policy(environ={"SENSEI_OLLAMA_URL": HOST})
    assert policy.configured_local is not None and policy.configured_local.local
    assert policy.match("ollama", HOST + "/api/generate")
    for backend in ("kimi", "anthropic", "deepgram", "elevenlabs"):
        assert policy.match(backend, HOST + "/api/generate") is None  # no other backend gains it
    assert len(policy.destinations) == len(load_egress_policy(environ={}).destinations) + 1


def test_loopback_needs_nothing_new():
    policy = load_egress_policy(environ={"SENSEI_OLLAMA_URL": "http://127.0.0.1:11434"})
    assert policy.configured_local is None and policy.match("ollama", "http://127.0.0.1:11434/api/tags")


@pytest.mark.parametrize("url", [
    "http://models.example.net:11434",  # a host egress.toml doesn't name
    "https://host.docker.internal:11434",  # the wrong scheme
    "http://host.docker.internal:8080",  # the wrong port
    "http://host.docker.internal.evil.example:11434",  # a lookalike
    "ftp://host.docker.internal:11434",
])
def test_anything_else_refuses_to_load(url):
    with pytest.raises(EgressPolicyError):
        load_egress_policy(environ={"SENSEI_OLLAMA_URL": url})


def test_a_bad_ollama_url_stops_the_gateway_setup(tmp_path):
    with pytest.raises(EgressPolicyError, match="not widened"):
        local_setup(tmp_path, {"SENSEI_OLLAMA_URL": "http://models.example.net:11434", "SENSEI_BACKENDS": "fake"})


def test_the_ollama_client_follows_the_setting_and_its_guard_accepts_it(monkeypatch):
    monkeypatch.setenv("SENSEI_OLLAMA_URL", HOST)
    assert ollama_base_url() == HOST
    client = OllamaClient("qwen3:14b")
    assert client.url == HOST + "/api/generate"
    assert client.egress_guard.policy.match("ollama", client.url)
    monkeypatch.delenv("SENSEI_OLLAMA_URL")
    assert ollama_base_url() == OLLAMA_BASE_URL


def test_the_container_host_still_cannot_reach_anything_else(tmp_path, monkeypatch):
    monkeypatch.setenv("SENSEI_OLLAMA_URL", HOST)
    sent = []
    guard = EgressGuard("ollama", transport=lambda r, timeout=None: sent.append(r))
    with pytest.raises(EgressBlocked):
        guard("http://host.docker.internal:22/", timeout=1)
    with pytest.raises(EgressBlocked):
        EgressGuard("kimi", transport=lambda r, timeout=None: sent.append(r))(HOST + "/api/tags", timeout=1)
    assert sent == []


# ---- keys: from an explicitly chosen source, never a fallback ---------------------------------------------


def test_the_key_source_is_the_keychain_unless_env_is_chosen():
    assert key_source({}) == "keychain" and key_source({"SENSEI_KEY_SOURCE": "env"}) == "env"
    with pytest.raises(ValueError):
        key_source({"SENSEI_KEY_SOURCE": "file"})


def test_env_keys_are_read_per_call_and_the_keychain_is_never_consulted(monkeypatch):
    import sensei_core.credentials as credentials

    monkeypatch.setattr(credentials, "keychain_secret", lambda *a, **k: pytest.fail("the Keychain was read"))
    env = {"SENSEI_KEY_SOURCE": "env"}
    read = secret_reader(KIMI_KEY_SERVICE, env)
    assert read() is None  # absent: the caller fails closed
    env["KIMI_API_KEY"] = " kimi-TEST-not-a-real-key "
    assert read() == "kimi-TEST-not-a-real-key"  # read at call time, so a rotated key is picked up


def test_keychain_mode_never_reads_the_environment(monkeypatch):
    import sensei_core.credentials as credentials

    monkeypatch.setattr(credentials, "keychain_secret", lambda service, **k: None)
    assert secret_reader(KIMI_KEY_SERVICE, {"KIMI_API_KEY": "present-but-not-chosen"})() is None


# ---- backends from the environment ----------------------------------------------------------------------


def test_fake_backends_put_a_fake_client_on_every_route_and_keyword_memory(tmp_path):
    ex, _, _ = local_setup(tmp_path, {"SENSEI_BACKENDS": "fake"})
    assert all(isinstance(c, FakeClient) for c in ex.clients.values())
    assert set(ex.clients) == {"local_private", "cheap_api", "frontier_api"}
    assert isinstance(ex.memory, RunMemory) and ex.memory.custodian.index is None  # no embedding model needed
    result = ex.run_once("hello", "LOCAL_ONLY", "simple", memory=True, remember=["The user likes genmaicha"])
    assert result.response == "fake local_private response"


def test_real_backends_take_the_kimi_key_from_the_chosen_source(tmp_path):
    ex, _, _ = local_setup(tmp_path, {"SENSEI_KEY_SOURCE": "env", "KIMI_API_KEY": "kimi-TEST-not-a-real-key"})
    kimi = ex.clients["cheap_api"]
    assert isinstance(kimi, KimiClient) and kimi._key() == "kimi-TEST-not-a-real-key"
    assert isinstance(ex.clients["local_private"], OllamaClient)


def test_a_missing_env_key_names_the_environment_not_the_keychain(tmp_path):
    """#50 (found executing the runbook): in a container the error must say where the key was looked for."""
    from sensei_core.clients import KimiKeyMissing

    ex, _, _ = local_setup(tmp_path, {"SENSEI_KEY_SOURCE": "env"})
    with pytest.raises(KimiKeyMissing) as err:
        ex.clients["cheap_api"].complete("hi")
    assert "KIMI_API_KEY" in str(err.value) and "Keychain" not in str(err.value) and "security" not in str(err.value)


def test_an_unknown_backend_setting_is_refused(tmp_path):
    with pytest.raises(GatewayConfigError, match="SENSEI_BACKENDS"):
        local_setup(tmp_path, {"SENSEI_BACKENDS": "cloud"})


def test_the_posture_probe_names_the_configured_local_model_server(monkeypatch):
    from sensei_core.containment import check_egress

    monkeypatch.setenv("SENSEI_OLLAMA_URL", HOST)
    r = check_egress()
    assert r.status == "pass" and "local model server: http://host.docker.internal:11434" in r.evidence


# ---- the image's inputs ----------------------------------------------------------------------------------


def test_the_dockerfile_pins_its_base_runs_unprivileged_and_bakes_in_no_secret():
    text = (CORE / "Dockerfile").read_text()
    [base] = [l for l in text.splitlines() if l.startswith("FROM ")]
    assert "@sha256:" in base  # pinned by digest, not a moving tag
    assert "\nUSER sensei\n" in text and "--constraint container/constraints.txt" in text
    instructions = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert not [l for l in instructions.splitlines() if l.startswith("ARG ")]
    for word in ("API_KEY", "GATEWAY_TOKEN", "SECRET", "PASSWORD"):
        assert word not in instructions
    assert 'VOLUME ["/data"]' in text and "SENSEI_HOME=/data" in text


def test_the_build_context_lets_in_only_the_package_and_its_pins():
    lines = [l for l in (CORE / ".dockerignore").read_text().splitlines() if l and not l.startswith("#")]
    assert lines[0] == "*"
    assert {l for l in lines if l.startswith("!")} == {"!pyproject.toml", "!sensei_core/", "!container/constraints.txt"}


def test_the_constraints_pin_every_dependency_pyproject_declares():
    import tomllib

    declared = tomllib.loads((CORE / "pyproject.toml").read_text())["project"]["dependencies"]
    pins = {l.split("==")[0].lower().replace("_", "-") for l in (CORE / "container" / "constraints.txt").read_text().splitlines()
            if "==" in l and not l.startswith("#")}
    for dep in declared:
        name = dep.split(">")[0].split("=")[0].split("<")[0].split("[")[0].strip().lower().replace("_", "-")
        assert name in pins, name


def test_every_subpackage_is_declared_so_the_image_ships_it():
    """#54: setuptools' explicit package list must name every subpackage, or a non-editable install (the image)
    ships without it."""
    import tomllib

    declared = set(tomllib.loads((CORE / "pyproject.toml").read_text())["tool"]["setuptools"]["packages"])
    found = {".".join(p.parent.relative_to(CORE).parts) for p in (CORE / "sensei_core").rglob("__init__.py")}
    assert found <= declared, sorted(found - declared)
