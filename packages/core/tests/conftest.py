"""Shared safety net: no test writes under the real ~/.sensei."""

import pytest


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    """Core's default egress log (#42: a guard with no bound log) is <SENSEI_HOME>/egress.jsonl: here, tmp_path."""
    monkeypatch.setenv("SENSEI_HOME", str(tmp_path / "sensei-home"))
