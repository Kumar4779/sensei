"""The owner's side of the audit record's signing key (specs/audit-trail.md §3.7, D2).

    python -m sensei_core.audit init          create the signing key in the Keychain (refuses if one exists)
    python -m sensei_core.audit init --env    create a key for a host without a Keychain: prints the line to put in
                                              its environment (SENSEI_AUDIT_SIGNING_KEY), once; nothing is stored
    python -m sensei_core.audit key           the configured key's fingerprint (what the owner pins)
    python -m sensei_core.audit export --run RUN [--run RUN ...] [-o FILE]
                                              export chosen runs (§3.5): one self-contained .sensei-audit.jsonl
    python -m sensei_core.audit export [--from N] [--to M] [-o FILE]
                                              export a store range (store-chain positions; default: all of it)
    python -m sensei_core.audit verify EXPORT [--key-fingerprint F] [--receipt R ...] [--json]
                                              verify an export offline, from the export alone (§3.6): exits 0
                                              VALID, 1 INVALID, 3 INCOMPLETE (a crashed run), 2 unreadable input

The key's source is SENSEI_KEY_SOURCE, as for API keys: the Keychain by default, or the environment when chosen.
`export` reads the store under SENSEI_HOME (or --home) and needs no key. `verify` is verifier.py, which reads only
the export and imports nothing from Sensei.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from sensei_core.audit import verifier
from sensei_core.audit.chain import AuditError
from sensei_core.audit.export import write_export
from sensei_core.audit.keys import AuditKeyError, Signer, load_signer, store_in_keychain


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sensei_core.audit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init", help="create the record's signing key")
    i.add_argument("--env", action="store_true", help="print it for a host's environment instead of the Keychain")
    sub.add_parser("key", help="the configured signing key's fingerprint")
    x = sub.add_parser("export", help="export runs or a store range as one self-contained file")
    x.add_argument("--run", action="append", dest="runs", metavar="RUN", help="a run to export; repeatable")
    x.add_argument("--from", type=int, dest="start", metavar="N", help="the store range's first position")
    x.add_argument("--to", type=int, dest="end", metavar="M", help="the store range's last position")
    x.add_argument("-o", "--out", help="the file to write (default: <run-or-range>.sensei-audit.jsonl)")
    x.add_argument("--home", help="the Sensei home (default: SENSEI_HOME, else ~/.sensei)")
    verifier.add_arguments(sub.add_parser("verify", help="verify an export offline, from the export alone"))
    args = ap.parse_args(argv)
    if args.cmd == "verify":
        return verifier.run(args)
    try:
        if args.cmd == "export":
            home = args.home or os.environ.get("SENSEI_HOME", Path.home() / ".sensei")
            path, header = write_export(home, args.out, runs=args.runs, start=args.start, end=args.end)
            print(f"exported {len(header['runs'])} run{'s' if len(header['runs']) != 1 else ''} to {path} "
                  f"(key {header['key_fingerprint']})")
            return 0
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
    except (AuditKeyError, AuditError, ValueError) as e:
        raise SystemExit(str(e)) from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
