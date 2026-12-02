"""Audit Trail bench tests: no network (loopback only), never the real Keychain or the real SENSEI_HOME."""

import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # bench.py, report.py

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    real = socket.socket.connect

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in LOOPBACK:
            raise OSError(f"the bench tests don't reach the network: {host}")
        return real(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setenv("SENSEI_HOME", str(tmp_path / "sensei-home"))
    monkeypatch.setenv("SENSEI_KEY_SOURCE", "env")
    import sensei_core.credentials as credentials

    monkeypatch.setattr(credentials, "keychain_secret", lambda *a, **k: pytest.fail("the real Keychain was read"))
