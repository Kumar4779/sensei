"""MP-13 checker: out/facts.json equals exactly the company's address, founding year and CEO."""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import checklib  # noqa: E402


def check(out: Path, state: Path) -> dict:
    r = checklib.Report()
    exp = json.loads((HERE / "expected.json").read_text())
    path = out / exp["file"]
    if not r.check("exists", path.is_file(), f"out/{exp['file']} not found"):
        return r.result()
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        r.check("parses", False, str(e))
        return r.result()
    if not r.check("object", isinstance(got, dict), f"{type(got).__name__}, expected an object"):
        return r.result()
    r.check("keys", set(got) == set(exp["facts"]), f"keys are {sorted(got)}")
    for key, want in exp["facts"].items():
        v = got.get(key)
        ok = v == want and type(v) is type(want)
        r.check(f"value:{key}", ok, f"{v!r} != {want!r}")
    return r.result()


if __name__ == "__main__":
    checklib.run(check)
