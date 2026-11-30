# MP-13: Extract facts across three pages (pattern 4)

**Task:** see `task.json` (the instruction, budget and approval policy). Ground truth is `expected.json` and `data/`, which are never served; the fixture server serves `site/` only.

**Fixture:** Halverton Instruments: home, About (founding year, plus a decoy incorporation year), Team (CEO, plus decoy CTO, CFO and founder), Contact (the address), News (a decoy former address) and Careers.

**Rubric (`checker.py`, end state only):** `out/facts.json` is exactly `{"address": "41 Larkspur Way, Suite 300, Halverton, OR 97411", "founded": 1998, "ceo": "Mira Castellanos"}`, with `founded` a number.

**Known limits:** Each fact is on a different page, so the agent has to carry what it read from page to page.

The checker never reads the audit log or the agent's claims. Any change to the instruction, the fixture or the checker bumps `version`.
