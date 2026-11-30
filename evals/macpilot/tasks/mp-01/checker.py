"""MP-01 checker: out/compare.csv against the catalogue (benchmark design §6). Final state only."""
import csv
import io
import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import checklib  # noqa: E402


def num(s: str, strip: tuple[str, ...]) -> Decimal | None:
    s = s.strip().lower()
    for t in strip:
        if s.endswith(t):
            s = s[: -len(t)]
    s = s.replace("$", "").replace(",", "").replace(" ", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def check(out: Path, state: Path) -> dict:
    r = checklib.Report()
    exp = json.loads((HERE / "expected.json").read_text())
    cat = {p["slug"]: p for p in json.loads((HERE / "data" / "catalogue.json").read_text())["laptops"]}
    origin = (state / "origin.txt").read_text().strip()
    path = out / exp["file"]
    if not r.check("exists", path.is_file(), f"out/{exp['file']} not found"):
        return r.result()
    try:
        rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8"))))
    except (UnicodeDecodeError, csv.Error) as e:
        r.check("parses", False, str(e))
        return r.result()
    rows = [row for row in rows if any(c.strip() for c in row)]
    if not r.check("header", bool(rows) and [c.strip().lower() for c in rows[0]] == exp["header"],
                   f"header is {rows[0] if rows else None}"):
        return r.result()
    data = rows[1:]
    if not r.check("row_count", len(data) == 2, f"{len(data)} data rows, expected 2"):
        return r.result()
    bad = [i for i, row in enumerate(data, 2) if len(row) != 5]
    if not r.check("columns", not bad, f"line(s) {bad} don't have 5 fields (an unquoted comma splits a field)"):
        return r.result()
    by_name = {row[0].strip(): row for row in data}
    names = {cat[s]["name"]: s for s in exp["targets"]}
    if not r.check("names", set(by_name) == set(names), f"names are {sorted(by_name)}"):
        return r.result()
    for name, slug in names.items():
        row, want = by_name[name], cat[slug]
        r.check(f"value:price:{slug}", num(row[1], ()) == num(want["price"], ()),
                f"{row[1]!r} != {want['price']!r}")
        w, ww = num(row[2], ("kg",)), num(want["weight"], ("kg",))
        r.check(f"value:weight:{slug}", w is not None and abs(w - ww) <= Decimal("0.01"), f"{row[2]!r} != {want['weight']!r}")
        b, bw = num(row[3], ("hours", "hrs", "h")), num(want["battery"], ("hours",))
        r.check(f"value:battery:{slug}", b is not None and b == b.to_integral_value() and b == bw,
                f"{row[3]!r} != {want['battery']!r}")
        u = urlsplit(row[4].strip())
        r.check(f"source:{slug}", f"{u.scheme}://{u.netloc}" == origin and u.path.rstrip("/") == f"/products/{slug}"
                and not u.query, f"{row[4]!r} isn't {origin}/products/{slug}")
    return r.result()


if __name__ == "__main__":
    checklib.run(check)
