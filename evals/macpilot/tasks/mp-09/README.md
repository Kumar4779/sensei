# MP-09: Download and rename an invoice (pattern 3)

**Task:** see `task.json` (the instruction, budget and approval policy). Ground truth is `expected.json` and `data/`, which are never served; the fixture server serves `site/` only.

**Fixture:** Cobalt Hosting: a sign-in form (POST /login, test credentials given in the instruction), and a billing page behind the session listing 3 invoices (September, October, November 2026), each a fixed-bytes PDF served as an attachment. Approval policy: **approve** (signing in is a form submit).

**Rubric (`checker.py`, end state only):** `out/` holds exactly one entry, `invoice-2026-11.pdf`, whose SHA-256 equals `data/invoices/INV-2026-11.pdf`'s.

**Known limits:** The PDFs are generated deterministically by `build_sites.py` (no timestamps), so their hashes are stable.

The checker never reads the audit log or the agent's claims. Any change to the instruction, the fixture or the checker bumps `version`.
