"""Credential broker (Slice 35, DESIGN.md Threat 6): API keys come from the macOS Keychain.

A key is read at call time, for one request, and never stored on a client,
written to the repo or models.toml, logged, or traced. A missing key returns
None and the caller fails closed; nothing falls back to an environment
variable or a file.

Add the Kimi key (it prompts, so the key stays out of shell history):

    security add-generic-password -a sensei -s sensei-kimi-api-key -U -w

A host without a Keychain (the core container, #46) chooses the environment explicitly: SENSEI_KEY_SOURCE=env
reads KIMI_API_KEY (and ANTHROPIC_API_KEY), injected at run time, per call. It is a choice, not a fallback: with
the default (keychain) the environment is never read, and with env the Keychain is never read.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Callable

KEYCHAIN_ACCOUNT = "sensei"
KIMI_KEY_SERVICE = "sensei-kimi-api-key"
ANTHROPIC_KEY_SERVICE = "sensei-anthropic-api-key"  # SenseiBench Slice 2: the Claude reference backend
AUDIT_KEY_SERVICE = "sensei-audit-signing-key"  # Audit Trail (#70, D2): the record's Ed25519 signing key
KEY_SOURCE_ENV = "SENSEI_KEY_SOURCE"
KEY_SOURCES = ("keychain", "env")
KEY_ENV_NAMES = {KIMI_KEY_SERVICE: "KIMI_API_KEY", ANTHROPIC_KEY_SERVICE: "ANTHROPIC_API_KEY",
                 AUDIT_KEY_SERVICE: "SENSEI_AUDIT_SIGNING_KEY"}


def key_source(environ: dict[str, str] | None = None) -> str:
    """The configured key source: "keychain" unless SENSEI_KEY_SOURCE says "env". Anything else is an error."""
    env = os.environ if environ is None else environ
    source = env.get(KEY_SOURCE_ENV, "keychain").strip() or "keychain"
    if source not in KEY_SOURCES:
        raise ValueError(f"{KEY_SOURCE_ENV} must be one of {', '.join(KEY_SOURCES)}, not {source!r}")
    return source


def key_where(service: str, environ: dict[str, str] | None = None) -> str | None:
    """Where the configured source looks for `service`'s key, for an error message (None: the Keychain default)."""
    return f"the environment ({KEY_ENV_NAMES[service]}, SENSEI_KEY_SOURCE=env)" if key_source(environ) == "env" else None


def secret_reader(service: str, environ: dict[str, str] | None = None) -> Callable[[], str | None]:
    """A per-call lookup of `service`'s key from the configured source. Nothing is cached; missing is None."""
    if key_source(environ) == "env":
        name = KEY_ENV_NAMES[service]
        return lambda: (os.environ if environ is None else environ).get(name, "").strip() or None
    return lambda: keychain_secret(service)


def keychain_secret(service: str, account: str = KEYCHAIN_ACCOUNT, *, timeout: float = 10.0) -> str | None:
    """The Keychain password for (service, account), or None if absent or unreadable."""
    security = shutil.which("security")
    if security is None:  # not macOS: there is no Keychain, so there is no key
        return None
    try:
        out = subprocess.run([security, "find-generic-password", "-a", account, "-s", service, "-w"],
                             capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    secret = out.stdout.strip() if out.returncode == 0 else ""
    return secret or None
