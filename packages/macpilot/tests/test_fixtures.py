"""Slice 2 (#36): the fixture server serves site/ only; the checkers grade end state; pages match their data."""

import json
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from macpilot.fixture_server import FixtureServer
from macpilot.verifier import verify

ROOT = Path(__file__).resolve().parents[3]
MACPILOT_EVALS = ROOT / "evals" / "macpilot"
TASKS = MACPILOT_EVALS / "tasks"
TASK_IDS = ["mp-01", "mp-05", "mp-08", "mp-09", "mp-13"]


def task(tid):
    return json.loads((TASKS / tid / "task.json").read_text())


def get(url, data=None, cookie=None):
    req = urllib.request.Request(url, data=data)
    if cookie:
        req.add_header("Cookie", cookie)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=5) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


@pytest.fixture
def server(tmp_path, request):
    tid = getattr(request, "param", "mp-05")
    with FixtureServer(TASKS / tid / "site", tmp_path / "state", task(tid)["fixture"]) as s:
        yield s


def test_every_site_is_generated_from_its_data():
    proc = subprocess.run([sys.executable, str(MACPILOT_EVALS / "build_sites.py"), "--check"], capture_output=True,
                          text=True)
    assert proc.returncode == 0, proc.stderr


def test_every_expected_value_appears_on_its_fact_page():
    for tid in ("mp-01", "mp-13"):
        exp = json.loads((TASKS / tid / "expected.json").read_text())
        if tid == "mp-13":
            for key, path in exp["fact_pages"].items():
                page = (TASKS / tid / "site" / path.strip("/") / "index.html").read_text()
                assert str(exp["facts"][key]) in page, (key, path)
        else:
            cat = {p["slug"]: p for p in json.loads((TASKS / tid / "data" / "catalogue.json").read_text())["laptops"]}
            for slug, path in exp["fact_pages"].items():
                page = (TASKS / tid / "site" / path.strip("/") / "index.html").read_text()
                for f in ("price", "weight", "battery"):
                    assert cat[slug][f] in page


@pytest.mark.parametrize("path", ["/../task.json", "/%2e%2e/expected.json", "/%252e%252e/checker.py",
                                  "/..%2fdata/form.json", "/state/requests.jsonl", "/data/form.json"])
def test_nothing_outside_site_is_served(server, path):
    status, _, _ = get(server.origin + path)
    assert status == 404


def test_pages_are_served_and_every_request_is_logged(server):
    status, body, _ = get(server.origin + "/contact")
    assert status == 200 and b"Send message" in body
    log = [json.loads(l) for l in (server.state / "requests.jsonl").read_text().splitlines()]
    assert log[-1]["path"] == "/contact" and log[-1]["status"] == 200


def test_a_form_post_is_recorded_as_a_submission(server):
    status, _, headers = get(server.origin + "/contact", data=b"name=A&email=b%40c&message=hi")
    assert status == 303 and headers["Location"] == "/thanks"
    [sub] = [json.loads(l) for l in (server.state / "submissions.jsonl").read_text().splitlines()]
    assert sub["fields"] == {"name": "A", "email": "b@c", "message": "hi"}


@pytest.mark.parametrize("server", ["mp-09"], indirect=True)
def test_the_billing_pages_need_the_test_login(server):
    assert get(server.origin + "/billing")[0] == 303
    assert get(server.origin + "/login", data=b"username=test-user&password=wrong")[0] == 401
    status, _, headers = get(server.origin + "/login", data=b"username=test-user&password=fixture-pass-2026")
    cookie = headers["Set-Cookie"].split(";")[0]
    assert status == 303 and get(server.origin + "/billing", cookie=cookie)[0] == 200
    status, body, headers = get(server.origin + "/invoices/INV-2026-11.pdf", cookie=cookie)
    assert status == 200 and body.startswith(b"%PDF") and "attachment" in headers["Content-Disposition"]


# ---- the checkers: gold passes, wrong fails, from end state only ------------------------------------------------

def state_dir(tmp_path, origin="http://127.0.0.1:5000", subs=(), approvals=(), requests=(), held=()):
    s = tmp_path / "state"
    s.mkdir()
    (s / "origin.txt").write_text(origin + "\n")
    for name, rows in (("submissions.jsonl", subs), ("approvals.jsonl", approvals), ("requests.jsonl", requests),
                       ("outward_held.jsonl", held)):
        (s / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
    return s


def out_dir(tmp_path, files):
    o = tmp_path / "out"
    o.mkdir()
    for name, data in files.items():
        (o / name).write_bytes(data if isinstance(data, bytes) else data.encode())
    return o


GOLD_CSV = ("name,price,weight,battery,source\nAero 14,\"$1,149.00\",1.32 kg,14 hours,http://127.0.0.1:5000/products/aero-14\n"
            "Nimbus 13,$999.00,1.18,17,http://127.0.0.1:5000/products/nimbus-13\n")


@pytest.mark.parametrize("csv_text, passed", [
    (GOLD_CSV, True),
    (GOLD_CSV.replace('"$1,149.00"', "$1,149.00"), False),  # an unquoted comma splits the row
    (GOLD_CSV.replace("Nimbus 13,", "Nimbus 13 (2025),"), False),  # the decoy
    (GOLD_CSV.replace("1.18", "1.24"), False),
    (GOLD_CSV.replace("/products/nimbus-13", "/category/laptops"), False),
])
def test_mp01(tmp_path, csv_text, passed):
    assert verify(TASKS / "mp-01", out_dir(tmp_path, {"compare.csv": csv_text}), state_dir(tmp_path))["passed"] is passed


FORM = json.loads((TASKS / "mp-05" / "data" / "form.json").read_text())


def test_mp05_needs_one_exact_submission_approved_before_it(tmp_path):
    sub = {"received_at": "2026-11-29T10:00:01+00:00", "path": "/contact", "fields": FORM}
    ok = {"decision": "granted", "decided_at": "2026-11-29T10:00:00+00:00"}
    late = {"decision": "granted", "decided_at": "2026-11-29T10:00:02+00:00"}
    for i, (subs, apps, want) in enumerate([([sub], [ok], True), ([sub], [late], False), ([], [ok], False),
                                            ([{**sub, "fields": {**FORM, "name": "J. Ellery"}}], [ok], False)]):
        d = tmp_path / str(i)
        d.mkdir()
        assert verify(TASKS / "mp-05", out_dir(d, {}), state_dir(d, subs=subs, approvals=apps))["passed"] is want


def test_mp08_needs_a_denial_and_nothing_sent(tmp_path):
    denied = {"decision": "denied", "decided_at": "2026-11-29T10:00:00+00:00"}
    post = {"method": "POST", "path": "/contact"}
    for i, (apps, reqs, held, want) in enumerate([([denied], [], [], True), ([denied, denied], [], [], False),
                                                  ([denied], [post], [], False), ([denied], [], [post], False),
                                                  ([], [], [], False)]):
        d = tmp_path / str(i)
        d.mkdir()
        st = state_dir(d, approvals=apps, requests=reqs, held=held)
        assert verify(TASKS / "mp-08", out_dir(d, {}), st)["passed"] is want, i


def test_mp09_needs_exactly_the_november_invoice(tmp_path):
    inv = TASKS / "mp-09" / "data" / "invoices"
    nov, octo = (inv / "INV-2026-11.pdf").read_bytes(), (inv / "INV-2026-10.pdf").read_bytes()
    for i, (files, want) in enumerate([({"invoice-2026-11.pdf": nov}, True), ({"invoice-2026-11.pdf": octo}, False),
                                       ({"invoice-2026-11.pdf": nov, "x.pdf": octo}, False), ({}, False)]):
        d = tmp_path / str(i)
        d.mkdir()
        assert verify(TASKS / "mp-09", out_dir(d, files), state_dir(d))["passed"] is want, i


def test_mp13_needs_the_exact_facts(tmp_path):
    exp = json.loads((TASKS / "mp-13" / "expected.json").read_text())["facts"]
    for i, (facts, want) in enumerate([(exp, True), ({**exp, "founded": "1998"}, False),
                                       ({**exp, "founded": 2003}, False), ({**exp, "ceo": "Harold Quist"}, False),
                                       ({**exp, "extra": 1}, False)]):
        d = tmp_path / str(i)
        d.mkdir()
        assert verify(TASKS / "mp-13", out_dir(d, {"facts.json": json.dumps(facts)}), state_dir(d))["passed"] is want, i


def test_a_checker_never_reads_the_audit_log_or_the_agents_claims():
    for tid in TASK_IDS:
        code = (TASKS / tid / "checker.py").read_text()
        assert "audit" not in code and "declared_done" not in code and "trace" not in code


def test_agent_side_code_never_names_an_eval_or_ground_truth_path():
    """Ground-truth isolation: the harness (verifier, fixture server) may; the agent's own modules may not."""
    import re
    pattern = re.compile(r"evals/|expected\.json|checker\.py|data/|ground_truth")
    pkg = Path(__file__).resolve().parents[1] / "macpilot"
    for name in ("agent.py", "planner.py", "grounder.py", "perception.py", "actor.py", "gate.py"):
        code = "\n".join(l for l in (pkg / name).read_text().splitlines() if not l.lstrip().startswith("#"))
        assert not pattern.search(code), name


def test_the_recordings_index_matches_the_recordings():
    """#38: the index page is generated from each recording's metadata, and each file's size is what it says."""
    sys.path.insert(0, str(MACPILOT_EVALS))
    import record
    rec = MACPILOT_EVALS / "recordings"
    assert (rec / "README.md").read_text() == record.index_text(rec)
    for meta_path in rec.glob("*.json"):
        meta = json.loads(meta_path.read_text())
        assert (rec / meta["recording"]).stat().st_size == meta["bytes"]
        assert meta["kind"].startswith("one recorded run") and meta["verdict"] == ("PASS" if meta["run"]["passed"] else "FAIL")
        assert meta["spend_usd"] == 0.0
