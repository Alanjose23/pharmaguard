"""Write evals/cases.jsonl: 120 golden cases.

    uv run python evals/make_cases.py PHARMACLI_CHECKOUT    # before build_data.py (label set ids)
    uv run python evals/make_cases.py PHARMACLI_CHECKOUT    # again after it (adds price cases)

Label, pair and refusal cases come from pharmacli's hand-written answer keys
(tests/rag_qa.jsonl, tests/pairs_qa.jsonl). Price and alternative cases are drawn
from the built database, so their gold answers are the CMS numbers themselves.
"""

import json
import random
import re
import sys
from pathlib import Path

from pharmacli.rageval import load_rows

HERE = Path(__file__).parent
FAST, WORK = "fast", "workhorse"


def main(checkout: str) -> int:
    tests = Path(checkout) / "tests"
    cases = []
    for r in load_rows(str(tests / "rag_qa.jsonl")):
        # biz-* cases ask about reimbursement rules (CFR, NY Medicaid): no tool here covers them
        if r["expect_lane"] == "documents" and not r["id"].startswith("biz-"):
            cases.append({"id": r["id"], "kind": "label", "q": r["q"], "tier": FAST,
                          "set_ids": list(dict.fromkeys(g["doc_id"] for g in r["gold"])),
                          "facts": r["facts"]})
        # ref-02 asked about a label pharmacli did not hold; here it is answerable, not out of scope
        elif r["expect_lane"] == "refuse" and r["id"] != "ref-02":
            cases.append({"id": r["id"], "kind": "refuse", "q": r["q"], "tier": FAST})
    for r in load_rows(str(tests / "pairs_qa.jsonl")):
        # the quote's opening words: PDF table residue after them would never match label text.
        # No passage means the labels state no interaction: graded on the answer, not retrieval.
        # "Intervention:Reserve" in the PDF text is "Intervention: Reserve" in the label
        quote = re.sub(r":(?=\S)", ": ", (r["passage"] or {}).get("quote", ""))
        words = re.split(r"(?<=[.\]])\s", quote)[0].split()[:10]
        cases.append({"id": r["id"], "kind": "pair", "tier": WORK, "drugs": [r["a"], r["b"]],
                      "q": f"What do the FDA labels say about taking {r['a']} together with {r['b']}?",
                      "set_ids": list(r["label_versions"]), "facts": [" ".join(words)] if words else [],
                      "expect": r["expect"]})

    db_path = HERE.parent / "data" / "pharmaguard.db"
    if db_path.exists():
        import sqlite3
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        week = conn.execute("SELECT MAX(as_of_date) FROM latest").fetchone()[0]
        rng = random.Random(7)
        # common generics: descriptions with many NDCs in the newest file, one price across them
        common = conn.execute(
            "SELECT description, MIN(unit_price) FROM latest WHERE as_of_date = ? AND rate_class = 'G'"
            " GROUP BY description HAVING COUNT(*) >= 8 AND MIN(unit_price) = MAX(unit_price)",
            (week,)).fetchall()
        for i, (desc, price) in enumerate(rng.sample(common, 23), 1):
            cases.append({"id": f"price-{i:02d}", "kind": "price", "tier": FAST, "drug": desc,
                          "q": f"What is the NADAC price of {desc.lower()}?",
                          "facts": [f"{float(price):.5f}"]})
        brands = conn.execute(
            "SELECT description, MIN(CAST(generic_price AS REAL)) FROM latest WHERE as_of_date = ?"
            " AND rate_class IN ('B', 'B-ANDA') AND CAST(generic_price AS REAL) > 0"
            " AND CAST(unit_price AS REAL) > CAST(generic_price AS REAL)"
            " GROUP BY description HAVING MIN(generic_price) = MAX(generic_price)", (week,)).fetchall()
        for i, (desc, g) in enumerate(rng.sample(brands, 22), 1):
            cases.append({"id": f"alt-{i:02d}", "kind": "alternatives", "tier": FAST, "drug": desc,
                          "q": f"Is there a cheaper generic for {desc.lower()}?",
                          "facts": [f"{g:.5f}"]})
    with open(HERE / "cases.jsonl", "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(c) + "\n" for c in cases)
    kinds = {}
    for c in cases:
        kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
    print(f"{len(cases)} cases: {kinds}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
