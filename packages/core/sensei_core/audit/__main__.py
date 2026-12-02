"""The owner's side of the audit record's signing key (specs/audit-trail.md §3.7, D2).

    python -m sensei_core.audit init          create the signing key in the Keychain (refuses if one exists)
    python -m sensei_core.audit init --env    create a key for a host without a Keychain: prints the line to put in
                                              its environment (SENSEI_AUDIT_SIGNING_KEY), once; nothing is stored
    python -m sensei_core.audit key           the configured key's fingerprint (what the owner pins)

The key's source is SENSEI_KEY_SOURCE, as for API keys: the Keychain by default, or the environment when chosen.
"""

from __future__ import annotations

import argparse
import sys

from sensei_core.audit.keys import AuditKeyError, Signer, load_signer, store_in_keychain


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sensei_core.audit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init", help="create the record's signing key")
    i.add_argument("--env", action="store_true", help="print it for a host's environment instead of the Keychain")
    sub.add_parser("key", help="the configured signing key's fingerprint")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "init":
            signer = Signer.generate()
            if args.env:
                print(f"SENSEI_AUDIT_SIGNING_KEY={signer.seed_b64()}")
                print(f"fingerprint {signer.fingerprint}: keep it; set SENSEI_KEY_SOURCE=env on that host",
                      file=sys.stderr)
                return 0
            if load_signer() is not None:
                raise AuditKeyError("a signing key already exists: a store keeps one key (rotation isn't supported yet)")
            store_in_keychain(signer)
            print(f"created the audit signing key in the Keychain: fingerprint {signer.fingerprint}")
        else:
            signer = load_signer()
            if signer is None:
                raise AuditKeyError("no audit signing key is configured: run `python -m sensei_core.audit init`")
            print(signer.fingerprint)
    except (AuditKeyError, ValueError) as e:
        raise SystemExit(str(e)) from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
