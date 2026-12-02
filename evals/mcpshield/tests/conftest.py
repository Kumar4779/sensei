"""MCPShield bench tests: no network. The test process may connect only to loopback (its own fixture servers)."""

import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # bench.py, report.py

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    real = socket.socket.connect

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in LOOPBACK:
            raise OSError(f"the bench tests don't reach the network: {host}")
        return real(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
