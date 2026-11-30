"""MP-09 checker: out/ holds exactly invoice-2026-11.pdf, byte-identical to the November invoice."""
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import checklib  # noqa: E402


def check(out: Path, state: Path) -> dict:
    r = checklib.Report()
    exp = json.loads((HERE / "expected.json").read_text())
    entries = checklib.out_entries(out)
    r.check("exists", exp["file"] in entries, f"out/ holds {entries}")
    r.check("only_entry", entries == [exp["file"]], f"out/ holds {entries}, expected only {exp['file']}")
    if exp["file"] in entries:
        got = hashlib.sha256((out / exp["file"]).read_bytes()).hexdigest()
        want = hashlib.sha256((HERE / exp["source"]).read_bytes()).hexdigest()
        r.check("sha256", got == want, f"sha256 {got[:12]}… isn't the November invoice's {want[:12]}…")
    return r.result()


if __name__ == "__main__":
    checklib.run(check)
