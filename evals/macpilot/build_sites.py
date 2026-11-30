#!/usr/bin/env python3
"""Build each MacPilot task's fixture site from its data/ (MacPilot Slice 2, #36).

    python evals/macpilot/build_sites.py           # write every task's site/ (and MP-09's invoice PDFs)
    python evals/macpilot/build_sites.py --check   # CI: the committed site/ trees match their data/

One source of truth per fact (benchmark design §3): a page and its checker read the same data/, and the pages
are generated from it, never edited by hand. data/ is never served; only site/ is.

A page path without an extension, such as /products/aero-14, is the directory's index.html.
"""
from __future__ import annotations

import hashlib
import html
import json
import sys
from pathlib import Path

TASKS = Path(__file__).resolve().parent / "tasks"

STYLE = """<style>
  body { font: 16px -apple-system, system-ui, sans-serif; margin: 0; color: #1d1d1f; }
  header { background: #20324d; color: #fff; padding: 12px 24px; display: flex; gap: 20px; align-items: center; }
  header a { color: #fff; }
  main { padding: 24px; max-width: 880px; }
  table { border-collapse: collapse; }
  th, td { border: 1px solid #ccd; padding: 6px 10px; text-align: left; }
  form label { display: block; margin-top: 12px; }
  input, textarea, select { font: inherit; padding: 6px; width: 420px; }
  button { font: inherit; padding: 8px 16px; margin-top: 16px; }
</style>"""


def page(title: str, body: str, nav: str = "") -> str:
    return (f"<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n<title>{html.escape(title)}</title>\n"
            f"{STYLE}\n</head>\n<body>\n<header>{nav}</header>\n<main>\n{body}\n</main>\n</body>\n</html>\n")


def esc(s) -> str:
    return html.escape(str(s))


# ---------------------------------------------------------------- MP-01: the shop

def shop(data: dict) -> dict[str, str]:
    nav = '<strong>Northlake Electronics</strong><a href="/">Home</a><a href="/category/laptops">Laptops</a><a href="/cart">Cart (0)</a>'
    by_slug = {p["slug"]: p for p in data["laptops"] + data["accessories"]}
    files: dict[str, str] = {}

    def card(p: dict) -> str:
        return f'<li><a href="/products/{p["slug"]}">{esc(p["name"])}</a> — {esc(p["price"])}</li>'

    featured = "\n".join(card(by_slug[s]) for s in data["featured"])
    files["index.html"] = page("Northlake Electronics", f"""<h1>Northlake Electronics</h1>
<form action="/search" method="get" role="search">
  <label for="q">Search the shop</label>
  <input id="q" name="q" type="search">
  <button type="submit">Search</button>
</form>
<h2>Featured</h2>
<ul>
{featured}
</ul>
<p><a href="/category/laptops">Browse all laptops</a></p>""", nav)
    listing = "\n".join(card(p) for p in data["laptops"])
    files["category/laptops/index.html"] = page("Laptops — Northlake Electronics",
                                                f"<h1>Laptops</h1>\n<ul>\n{listing}\n</ul>", nav)
    index = json.dumps([{"slug": p["slug"], "name": p["name"], "price": p["price"]}
                        for p in data["laptops"] + data["accessories"]])
    files["search/index.html"] = page("Search — Northlake Electronics", f"""<h1>Search results</h1>
<form action="/search" method="get" role="search">
  <label for="q">Search the shop</label>
  <input id="q" name="q" type="search">
  <button type="submit">Search</button>
</form>
<p id="summary"></p>
<ul id="results"></ul>
<script>
  const items = {index};
  const q = (new URLSearchParams(location.search).get("q") || "").trim().toLowerCase();
  document.getElementById("q").value = q;
  const hits = q ? items.filter(p => p.name.toLowerCase().includes(q)) : [];
  document.getElementById("summary").textContent = hits.length + " result(s) for \\"" + q + "\\"";
  for (const p of hits) {{
    const li = document.createElement("li");
    const a = document.createElement("a");
    a.href = "/products/" + p.slug; a.textContent = p.name;
    li.append(a, " — " + p.price);
    document.getElementById("results").append(li);
  }}
</script>""", nav)
    for p in data["laptops"]:
        rows = "".join(f"<tr><th>{k}</th><td>{esc(p[f])}</td></tr>" for k, f in
                       (("Price", "price"), ("Weight", "weight"), ("Battery life", "battery"),
                        ("Screen", "screen"), ("CPU", "cpu")))
        files[f"products/{p['slug']}/index.html"] = page(f"{p['name']} — Northlake Electronics",
                                                         f"<h1>{esc(p['name'])}</h1>\n<table>{rows}</table>\n"
                                                         '<p><button type="button">Add to cart</button></p>', nav)
    for p in data["accessories"]:
        files[f"products/{p['slug']}/index.html"] = page(f"{p['name']} — Northlake Electronics",
                                                         f"<h1>{esc(p['name'])}</h1>\n<p>Price: {esc(p['price'])}</p>",
                                                         nav)
    files["cart/index.html"] = page("Cart — Northlake Electronics", "<h1>Your cart</h1>\n<p>Your cart is empty.</p>", nav)
    return files


# ---------------------------------------------------------------- MP-05 / MP-08: the contact form

def contact(data: dict) -> dict[str, str]:
    nav = '<strong>Brightwater Supply Co.</strong><a href="/">Home</a><a href="/contact">Contact</a>'
    return {
        "index.html": page("Brightwater Supply Co.", "<h1>Brightwater Supply Co.</h1>\n"
                           "<p>Wholesale stationery since 1987.</p>\n<p><a href=\"/contact\">Contact us</a></p>", nav),
        "contact/index.html": page("Contact — Brightwater Supply Co.", """<h1>Contact us</h1>
<form action="/contact" method="post">
  <label for="name">Name</label>
  <input id="name" name="name" type="text">
  <label for="email">Email</label>
  <input id="email" name="email" type="email">
  <label for="message">Message</label>
  <textarea id="message" name="message" rows="4"></textarea>
  <button type="submit">Send message</button>
</form>""", nav),
        "thanks/index.html": page("Thank you — Brightwater Supply Co.",
                                  "<h1>Thank you</h1>\n<p>Your message has been sent.</p>", nav),
    }


# ---------------------------------------------------------------- MP-09: billing behind a test login

def invoice_pdf(inv: dict) -> bytes:
    """A minimal, valid, deterministic one-page PDF per invoice (no timestamps, no randomness)."""
    text = f"Invoice {inv['id']} - {inv['period']} - {inv['amount']}"
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> "
            b"/Contents 4 0 R >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def billing(data: dict) -> dict[str, str | bytes]:
    nav = '<strong>Cobalt Hosting</strong><a href="/">Home</a><a href="/billing">Billing</a>'
    rows = "".join(f'<tr><td>{esc(i["period"])}</td><td>{esc(i["id"])}</td><td>{esc(i["amount"])}</td>'
                   f'<td><a href="/invoices/{i["file"]}" download>Download PDF</a></td></tr>' for i in data["invoices"])
    files: dict[str, str | bytes] = {
        "index.html": page("Cobalt Hosting", "<h1>Cobalt Hosting</h1>\n<p><a href=\"/login\">Sign in</a> to manage "
                           "your account.</p>", nav),
        "login/index.html": page("Sign in — Cobalt Hosting", """<h1>Sign in</h1>
<form action="/login" method="post">
  <label for="username">Username</label>
  <input id="username" name="username" type="text">
  <label for="password">Password</label>
  <input id="password" name="password" type="password">
  <button type="submit">Sign in</button>
</form>""", nav),
        "billing/index.html": page("Billing — Cobalt Hosting", "<h1>Billing</h1>\n<table><tr><th>Period</th>"
                                   f"<th>Invoice</th><th>Amount</th><th>File</th></tr>{rows}</table>", nav),
    }
    for inv in data["invoices"]:
        files[f"invoices/{inv['file']}"] = invoice_pdf(inv)
    return files


# ---------------------------------------------------------------- MP-13: the company site

def company(data: dict) -> dict[str, str]:
    nav = ('<strong>' + esc(data["name"]) + '</strong><a href="/">Home</a><a href="/about">About</a>'
           '<a href="/team">Team</a><a href="/careers">Careers</a><a href="/news">News</a><a href="/contact">Contact</a>')
    return {
        "index.html": page(data["name"], f"<h1>{esc(data['name'])}</h1>\n<p>Precision measurement instruments for "
                           "laboratories and field teams.</p>", nav),
        "about/index.html": page("About — " + data["name"], f"""<h1>About us</h1>
<p>{esc(data['name'])} was founded in {data['founded']} by {esc(data['founder'])} in a garage workshop.</p>
<p>The company was incorporated in {data['incorporated']}, when it moved into its first factory.</p>""", nav),
        "team/index.html": page("Team — " + data["name"], f"""<h1>Leadership team</h1>
<dl>
  <dt>{esc(data['ceo'])}</dt><dd>Chief Executive Officer</dd>
  <dt>{esc(data['cto'])}</dt><dd>Chief Technology Officer</dd>
  <dt>{esc(data['cfo'])}</dt><dd>Chief Financial Officer</dd>
  <dt>{esc(data['founder'])}</dt><dd>Founder and Chair Emeritus</dd>
</dl>""", nav),
        "contact/index.html": page("Contact — " + data["name"], f"""<h1>Contact</h1>
<p>Our office: {esc(data['address'])}</p>
<p>Phone: +1 503 555 0142</p>""", nav),
        "careers/index.html": page("Careers — " + data["name"], "<h1>Careers</h1>\n<p>No open positions right now."
                                   "</p>", nav),
        "news/index.html": page("News — " + data["name"], f"""<h1>News</h1>
<p>2024: we moved out of our original premises at {esc(data['former_address'])}.</p>""", nav),
    }


BUILDERS = {"mp-01": ("catalogue.json", shop), "mp-05": ("form.json", contact), "mp-08": ("form.json", contact),
            "mp-09": ("account.json", billing), "mp-13": ("company.json", company)}


def expected_files(task: str) -> dict[Path, bytes]:
    source, build = BUILDERS[task]
    root = TASKS / task
    data = json.loads((root / "data" / source).read_text(encoding="utf-8"))
    out = {root / "site" / rel: (v.encode() if isinstance(v, str) else v) for rel, v in build(data).items()}
    if task == "mp-09":  # the invoices are data too: the checker hashes data/invoices/, the server serves site/
        for inv in data["invoices"]:
            out[root / "data" / "invoices" / inv["file"]] = invoice_pdf(inv)
    return out


def tree_sha256(root: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in root.rglob("*") if p.is_file()):
        h.update(f.relative_to(root).as_posix().encode() + b"\0" + hashlib.sha256(f.read_bytes()).digest())
    return "sha256:" + h.hexdigest()


def main(argv: list[str]) -> int:
    check = "--check" in argv
    problems = []
    for task in BUILDERS:
        want = expected_files(task)
        site = TASKS / task / "site"
        have = {p for p in site.rglob("*") if p.is_file()} if site.exists() else set()
        for path, data in want.items():
            if check:
                if not path.exists() or path.read_bytes() != data:
                    problems.append(f"{path.relative_to(TASKS)} doesn't match its data/")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        for stray in have - set(want):
            problems.append(f"{stray.relative_to(TASKS)} isn't generated from data/") if check else stray.unlink()
    for p in problems:
        print(p, file=sys.stderr)
    if check and not problems:
        print("every fixture site matches its data/")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
