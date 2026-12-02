"""The record's signing key (specs/audit-trail.md §3.7, D2): one Ed25519 key per store, held like an API key.

The private key is a 32-byte Ed25519 seed, base64-encoded, read through credentials.py's broker: from the macOS
Keychain (account "sensei", service "sensei-audit-signing-key") by default, or from SENSEI_AUDIT_SIGNING_KEY when
SENSEI_KEY_SOURCE=env is chosen explicitly (a host without a Keychain, such as the core container). Nothing falls
back from one source to the other. The key is read when a signer is loaded, held only by the Signer object, and
never logged, traced or written to the record. The public key's fingerprint (SHA-256 of the raw public key) is
what the owner pins and the record names.

Ed25519 comes from the `cryptography` package, which PyJWT[crypto] (#50) already installs: no new dependency.
"""

from __future__ import annotations

import base64
import hashlib
import shutil
import subprocess
from typing import Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from sensei_core.credentials import AUDIT_KEY_SERVICE, KEYCHAIN_ACCOUNT, secret_reader

SEED_BYTES = 32


class AuditKeyError(ValueError):
    """The configured signing key is missing or unreadable."""


def fingerprint(public_raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(public_raw).hexdigest()


class Signer:
    """An Ed25519 signing key. Holds the key in memory only; its repr never shows it."""

    def __init__(self, seed: bytes) -> None:
        if len(seed) != SEED_BYTES:
            raise AuditKeyError(f"an audit signing key is a {SEED_BYTES}-byte Ed25519 seed")
        self._key = Ed25519PrivateKey.from_private_bytes(seed)
        self.public_raw = self._key.public_key().public_bytes(serialization.Encoding.Raw,
                                                              serialization.PublicFormat.Raw)
        self.fingerprint = fingerprint(self.public_raw)

    @classmethod
    def generate(cls) -> "Signer":
        return cls(Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))

    def seed_b64(self) -> str:
        """The seed, base64: only for handing the key to its store (the Keychain, or an operator's environment)."""
        return base64.b64encode(self._key.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())).decode()

    def sign(self, message: bytes) -> bytes:
        return self._key.sign(message)

    def __repr__(self) -> str:
        return f"Signer({self.fingerprint})"


def verify(public_raw: bytes, message: bytes, signature: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, message)
        return True
    except (InvalidSignature, ValueError):
        return False


def load_signer(environ: dict[str, str] | None = None,
                reader: Callable[[], str | None] | None = None) -> Signer | None:
    """The configured signing key (SENSEI_KEY_SOURCE: the Keychain, or the environment), or None if absent.
    A value that isn't a base64 32-byte seed raises: a broken key is never treated as no key."""
    raw = (reader or secret_reader(AUDIT_KEY_SERVICE, environ))()
    if raw is None:
        return None
    try:
        seed = base64.b64decode(raw.strip(), validate=True)
    except ValueError:
        raise AuditKeyError("the audit signing key isn't valid base64") from None
    return Signer(seed)


def store_in_keychain(signer: Signer, *, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                      timeout: float = 10.0) -> None:
    """Add the key to the Keychain. The command goes to `security -i` on stdin, so the key never appears in a
    process's arguments (where other processes could read it)."""
    security = shutil.which("security")
    if security is None:
        raise AuditKeyError("there is no Keychain on this host: choose SENSEI_KEY_SOURCE=env and set "
                        "SENSEI_AUDIT_SIGNING_KEY instead")
    command = f"add-generic-password -a {KEYCHAIN_ACCOUNT} -s {AUDIT_KEY_SERVICE} -U -w {signer.seed_b64()}\n"
    out = runner([security, "-i"], input=command, capture_output=True, text=True, timeout=timeout, check=False)
    if out.returncode != 0:
        raise AuditKeyError(f"the Keychain refused the key (security exited {out.returncode})")
