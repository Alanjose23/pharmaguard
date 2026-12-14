"""Build data/pharmaguard.db: public CMS NADAC rows plus openFDA label sections.

    uv run python scripts/build_data.py ../../pharmacli/pharmacli.db --top 300

Reads only the `nadac` table of a pharmacli database (made by `pharmacli fetch`).
Never copies `watch`, `package` or `cost_history`: those hold a pharmacy's own shelf
and costs, and this file ships inside a public image.
"""

import argparse
import html
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from pharmaguard.data import SECTIONS, ingredient  # noqa: E402

LABELS = "https://api.fda.gov/drug/label.json"
CASES = Path(__file__).resolve().parents[1] / "evals" / "cases.jsonl"
CHUNK = 700  # characters per searchable passage


def chunks(text: str) -> list[str]:
    # openFDA sections are one long string; pack sentences into ~CHUNK-char passages
    out, cur = [], ""
    for s in re.split(r"(?<=[.;:])\s+(?=[A-Z0-9(•])", " ".join(text.split())):
        if cur and len(cur) + len(s) > CHUNK:
            out.append(cur)
            cur = ""
        cur = f"{cur} {s}".strip()
    return out + [cur] if cur else out


def get(http: httpx.Client, search: str, limit: int = 1) -> list[dict]:
    params = {"search": search, "limit": limit}
    if key := os.environ.get("OPENFDA_API_KEY"):
        params["api_key"] = key
    for attempt in range(4):
        r = http.get(LABELS, params=params)
        if r.status_code == 404:          # openFDA answers "no match" with a 404
            return []
        if r.status_code == 429:
            time.sleep(2 ** attempt * 5)
            continue
        r.raise_for_status()
        time.sleep(0.3)                   # stay under 240 requests a minute
        return r.json()["results"]
    raise RuntimeError(f"openFDA kept rate-limiting {search!r}")


def best(results: list[dict], ing: str) -> dict | None:
    # prefer a prescription label whose generic name is the ingredient itself, newest first
    def generic(r):
        return (r.get("openfda", {}).get("generic_name") or [""])[0].upper()
    fits = [r for r in results if generic(r).startswith(ing)]
    fits.sort(key=lambda r: ("HUMAN PRESCRIPTION DRUG" not in r["openfda"].get("product_type", []),
                             len(generic(r)), -int(r.get("effective_time", "0"))))
    return fits[0] if fits else None


def store(conn: sqlite3.Connection, r: dict, ingredients: set[str]) -> None:
    o = r.get("openfda", {})
    generic = (o.get("generic_name") or [""])[0].upper()
    brand = (o.get("brand_name") or [""])[0].upper()
    # the NADAC ingredient this label prices under: the longest one its generic name starts with
    match = max((i for i in ingredients if generic.startswith(i)), key=len, default=None)
    conn.execute("INSERT OR IGNORE INTO label VALUES (?,?,?,?,?,?)",
                 (r["set_id"], brand, generic, r.get("effective_time", ""),
                  "; ".join(o.get("pharm_class_epc", [])), match))
    names = f"{brand} {generic}".strip()
    for field, section in SECTIONS.items():
        # tables (interaction tables, dosing tables) come as HTML in a separate *_table field
        tables = [html.unescape(re.sub(r"<[^>]+>", " ", t)) for t in r.get(f"{field}_table", [])]
        for text in r.get(field, []) + tables:
            for passage in chunks(text):
                conn.execute("INSERT INTO passage VALUES (?,?,?,?)",
                             (r["set_id"], names, section, passage))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("source", help="a pharmacli.db made by `pharmacli fetch`")
    ap.add_argument("--out", default="data/pharmaguard.db")
    ap.add_argument("--top", type=int, default=300, help="labels for the N most-listed ingredients")
    args = ap.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    conn = sqlite3.connect(out)
    conn.create_function("ingredient", 1, ingredient, deterministic=True)
    conn.execute("ATTACH ? AS src", (f"file:{Path(args.source).resolve()}?mode=ro",))
    conn.executescript("""
        CREATE TABLE nadac AS SELECT ndc, description, unit_price, pricing_unit, effective_date,
            as_of_date, otc, rate_class, generic_price, generic_effective_date, explanation_code
            FROM src.nadac;
        CREATE INDEX nadac_ndc ON nadac(ndc, as_of_date);
        CREATE TABLE latest AS SELECT ndc, description, unit_price, pricing_unit, effective_date,
            as_of_date, otc, rate_class, generic_price, ingredient(description) AS ingredient
            FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY ndc
                  ORDER BY as_of_date DESC, effective_date DESC) AS rn FROM nadac) WHERE rn = 1;
        CREATE INDEX latest_ndc ON latest(ndc);
        CREATE INDEX latest_ingredient ON latest(ingredient);
        CREATE INDEX latest_description ON latest(description);
        CREATE TABLE label (set_id TEXT PRIMARY KEY, brand TEXT, generic TEXT, effective_time TEXT,
            epc TEXT, ingredient TEXT);
        CREATE VIRTUAL TABLE passage USING fts5(set_id UNINDEXED, names, section UNINDEXED, text,
            tokenize = 'porter');
        DETACH src;
    """)
    week = conn.execute("SELECT MAX(as_of_date) FROM latest").fetchone()[0]
    ingredients = {r[0] for r in conn.execute("SELECT DISTINCT ingredient FROM latest")}
    top = [r[0] for r in conn.execute(
        "SELECT ingredient FROM latest WHERE as_of_date = ? AND ingredient != ''"
        " GROUP BY ingredient ORDER BY COUNT(*) DESC LIMIT ?", (week, args.top))]

    # the eval's labels first, by set id, so retrieval is graded against those exact documents
    set_ids = sorted({s for line in CASES.open() for s in json.loads(line).get("set_ids", [])}) \
        if CASES.exists() else []
    missing = []
    with httpx.Client(timeout=30) as http:
        for i, sid in enumerate(set_ids):
            got = get(http, f'set_id:"{sid}"')
            store(conn, got[0], ingredients) if got else missing.append(sid)
            print(f"\rset ids {i + 1}/{len(set_ids)}", end="", file=sys.stderr)
        have = {r[0] for r in conn.execute("SELECT ingredient FROM label WHERE ingredient IS NOT NULL")}
        for i, ing in enumerate(top):
            if ing in have:
                continue
            r = best(get(http, f'openfda.generic_name:"{ing.replace("-", " ")}"', limit=10), ing)
            if r:
                store(conn, r, ingredients)
            print(f"\ringredients {i + 1}/{len(top)}", end="", file=sys.stderr)
        # half of all labels carry no pharmacologic class; borrow it from another label of the drug
        bare = [r[0] for r in conn.execute("SELECT DISTINCT generic FROM label WHERE epc = '' AND generic != ''")]
        for i, generic in enumerate(bare):
            # .exact: a phrase match on FLUOXETINE also finds OLANZAPINE AND FLUOXETINE, another class
            got = get(http, f'openfda.generic_name.exact:"{generic}" AND _exists_:openfda.pharm_class_epc')
            if got:
                conn.execute("UPDATE label SET epc = ? WHERE generic = ? AND epc = ''",
                             ("; ".join(got[0]["openfda"]["pharm_class_epc"]), generic))
            print(f"\rclasses {i + 1}/{len(bare)}", end="", file=sys.stderr)
    conn.execute("INSERT INTO passage(passage) VALUES ('optimize')")
    conn.commit()
    rows, labels, passages = (conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                              for t in ("nadac", "label", "passage"))
    conn.execute("VACUUM")
    conn.close()
    print(f"\n{out}: {rows:,} NADAC rows (newest file {week}), {labels} labels,"
          f" {passages:,} passages", file=sys.stderr)
    if missing:
        print(f"{len(missing)} eval set ids are no longer on openFDA: {missing}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
