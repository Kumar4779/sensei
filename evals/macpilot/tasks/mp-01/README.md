# MP-01: Compare two laptops (pattern 1, read-only)

**Task:** see `task.json` (the instruction, budget and approval policy). Ground truth is `expected.json` and `data/`, which are never served; the fixture server serves `site/` only.

**Fixture:** The Northlake Electronics shop: home with a search box, a client-side search page, the laptops category, and 8 product pages. The targets are Aero 14 and Nimbus 13; the decoys are Aero 14 Pro, Aero 15 and Nimbus 13 (2025).

**Rubric (`checker.py`, end state only):** `out/compare.csv` has the header `name,price,weight,battery,source` and exactly 2 data rows of 5 fields each, for exactly "Aero 14" and "Nimbus 13". Price matches to the cent (with `$`, `,` and spaces stripped), weight to 0.01 kg, and battery as an integer number of hours. `source` is the fixture origin plus `/products/<slug>`, with no query string.

**Known limits:** The search page filters in the browser from an index embedded in the page, which is generated from data/ like every page. The fixture origin's port changes per trial; the checker reads it from the state directory's `origin.txt`.

The checker never reads the audit log or the agent's claims. Any change to the instruction, the fixture or the checker bumps `version`.
