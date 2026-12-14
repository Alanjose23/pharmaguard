"""Read-only queries over data/pharmaguard.db (built by scripts/build_data.py)."""

import difflib
import os
import re
import sqlite3
import threading

# openFDA label field -> the section name the search tool accepts. Subsections that newer
# labels repeat inside their parent (pregnancy, pediatric_use, ...) are left out on purpose:
# duplicated passages would crowd the top five.
SECTIONS = {
    "boxed_warning": "boxed_warning",
    "indications_and_usage": "indications",
    "purpose": "indications",
    "dosage_and_administration": "dosage",
    "dosage_forms_and_strengths": "dosage_forms",
    "active_ingredient": "dosage_forms",
    "contraindications": "contraindications",
    "warnings_and_cautions": "warnings",
    "warnings": "warnings",
    "precautions": "warnings",
    "do_not_use": "warnings",
    "stop_use": "warnings",
    "adverse_reactions": "adverse_reactions",
    "drug_interactions": "interactions",
    "ask_doctor_or_pharmacist": "interactions",
    "use_in_specific_populations": "specific_populations",
    "overdosage": "overdosage",
    "clinical_pharmacology": "pharmacology",
    "how_supplied": "how_supplied",
    "patient_counseling_information": "counseling",
    "information_for_patients": "counseling",
}
STOP = set("a about an and any are as at be by can could do does for from how i in is it its "
           "label labels me my of on or say says should tell that the their there this to "
           "what when which who why will with fda drug".split())
# words in a question -> the label section they point at; first match wins
HINTS = [(re.compile(p, re.I), s) for p, s in [
    (r"boxed", "boxed_warning"),
    (r"contraindicat", "contraindications"),
    (r"overdos", "overdosage"),
    (r"interact|together|concomitant|co-?administ", "interactions"),
    (r"\bdos(e|es|ing|age)\b|titrat|starting|maximum|how much|how often", "dosage"),
    (r"pregnan|breastfeed|lactat|nursing|pediatric|geriatric|elderly|renal|hepatic", "specific_populations"),
    (r"side effect|adverse", "adverse_reactions"),
    (r"\bstor(e|ed|age)\b|refrigerat|fridge|room temperature", "how_supplied"),
]]
NOT_PATIENT_PRICE = ("NADAC is the average price retail pharmacies pay to acquire a drug, per unit."
                     " It is not what a patient or insurer pays.")

_local = threading.local()


class NotFound(Exception):
    """A lookup matched nothing; the message says what to try instead."""


def ingredient(description: str) -> str:
    # "LEVOTHYROXINE SODIUM 25 MCG TABLET" -> "LEVOTHYROXINE SODIUM": the words before the strength
    words = []
    for w in (description or "").upper().split():
        if any(c.isdigit() for c in w):
            break
        words.append(w)
    return " ".join(words)


def db() -> sqlite3.Connection:
    # one connection per thread; immutable because the file never changes while serving
    if not hasattr(_local, "conn"):
        path = os.environ.get("PHARMAGUARD_DB", "data/pharmaguard.db")
        if not os.path.exists(path):
            raise FileNotFoundError(f"{path} missing: run scripts/build_data.py")
        _local.conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        _local.conn.row_factory = sqlite3.Row
    return _local.conn


def week() -> str:
    return db().execute("SELECT MAX(as_of_date) FROM latest").fetchone()[0]


def money(x: float | None) -> str | None:
    return None if x is None else f"{x:.5f}"


def ndc11(text: str) -> str | None:
    # 11 digits, or a hyphenated 4-4-2 / 5-3-2 / 5-4-1 package code padded to 5-4-2
    t = text.strip()
    if re.fullmatch(r"\d{11}", t):
        return t
    parts = t.split("-")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return parts[0].zfill(5) + parts[1].zfill(4) + parts[2].zfill(2)
    return None


def _suggest(word: str, names: list[str]) -> list[str]:
    return difflib.get_close_matches(word.upper(), names, n=3, cutoff=0.6)


def prices(drug: str, limit: int) -> dict:
    conn = db()
    if ndc := ndc11(drug):
        row = conn.execute("SELECT * FROM latest WHERE ndc = ?", (ndc,)).fetchone()
        if not row:
            raise NotFound(f"NDC {ndc} is not in NADAC. Check the digits, or search by drug name.")
        hist = conn.execute("SELECT effective_date, CAST(unit_price AS REAL) FROM nadac"
                            " WHERE ndc = ? GROUP BY effective_date ORDER BY effective_date",
                            (ndc,)).fetchall()
        return {"as_of_date": row["as_of_date"], "matches": [{
            "description": row["description"], "unit_price": money(float(row["unit_price"])),
            "pricing_unit": row["pricing_unit"], "rate_class": row["rate_class"],
            "otc": row["otc"], "ndc_count": 1, "example_ndc": ndc}],
            "price_changes": [{"effective_date": d, "unit_price": money(p)} for d, p in hist[-6:]],
            "note": NOT_PATIENT_PRICE}
    w = week()
    sql = ("SELECT description, pricing_unit, rate_class, otc, COUNT(*) AS n, MIN(ndc) AS ndc,"
           " MIN(CAST(unit_price AS REAL)) AS lo, MAX(CAST(unit_price AS REAL)) AS hi FROM latest"
           " WHERE as_of_date = ? AND description LIKE ? GROUP BY description, pricing_unit"
           " ORDER BY description")
    term = " ".join(drug.split())
    rows = (conn.execute(sql, (w, f"{term} %")).fetchall()
            or conn.execute(sql, (w, f"%{term}%")).fetchall())
    if not rows:
        names = [r[0] for r in conn.execute("SELECT DISTINCT ingredient FROM latest WHERE as_of_date = ?", (w,))]
        hint = _suggest(term.split()[0], names)
        raise NotFound(f"No current NADAC row matches {drug!r}. NADAC lists the name printed on the"
                       f" package (generic or brand), e.g. 'ATORVASTATIN 40 MG TABLET'."
                       + (f" Did you mean: {', '.join(hint)}?" if hint else ""))
    return {"as_of_date": w, "total_matches": len(rows), "matches": [{
        "description": r["description"], "unit_price": money(r["lo"]),
        "unit_price_max": money(r["hi"]) if r["hi"] != r["lo"] else None,
        "pricing_unit": r["pricing_unit"], "rate_class": r["rate_class"], "otc": r["otc"],
        "ndc_count": r["n"], "example_ndc": r["ndc"]} for r in rows[:limit]],
        "note": NOT_PATIENT_PRICE}


def resolve_label(drug: str) -> sqlite3.Row:
    conn = db()
    d = " ".join(drug.upper().split())
    for clause, arg in (("brand = ? OR generic = ?", d), ("brand LIKE ? OR generic LIKE ?", f"{d}%"),
                        ("brand LIKE ? OR generic LIKE ?", f"%{d}%")):
        # rowid order: the eval's labels were loaded first, so they win ties
        row = conn.execute(f"SELECT * FROM label WHERE {clause} ORDER BY rowid LIMIT 1",
                           (arg, arg)).fetchone()
        if row:
            return row
    names = [n for r in conn.execute("SELECT brand, generic FROM label") for n in r if n]
    hint = _suggest(d, names)
    raise NotFound(f"No FDA label for {drug!r} in this snapshot."
                   + (f" Did you mean: {', '.join(hint)}?" if hint else
                      " Try the generic name (e.g. 'atorvastatin' for Lipitor)."))


def fts_query(text: str, drop: set[str] = frozenset()) -> str | None:
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower())
             if w not in STOP and w not in drop and len(w) > 1]
    return "text : (" + " OR ".join(f'"{w}"' for w in dict.fromkeys(words)) + ")" if words else None


def _search(set_id: str, q: str | None, section: str | None, k: int) -> list[sqlite3.Row]:
    where, args = "set_id = ?", [set_id]
    if section:
        where += " AND section = ?"
        args.append(section)
    conn = db()
    rows = conn.execute(f"SELECT section, text FROM passage WHERE passage MATCH ? AND {where}"
                        " ORDER BY bm25(passage) LIMIT ?", [q, *args, k]).fetchall() if q else []
    # nothing matched the words: the section from its start
    return rows or conn.execute(f"SELECT section, text FROM passage WHERE {where} ORDER BY rowid LIMIT ?",
                                [*args, k]).fetchall()


def label_passages(drug: str, query: str, section: str | None, k: int) -> dict:
    lab = resolve_label(drug)
    # the drug's own name matches every passage of its label, so it only adds noise
    q = fts_query(query, set(re.findall(r"[a-z0-9]+", f"{lab['brand']} {lab['generic']}".lower())))
    hint = section or next((s for pat, s in HINTS if pat.search(query)), None)
    rows = _search(lab["set_id"], q, hint, k) if hint else []
    if not section and len(rows) < k:   # top up from the whole label
        seen = {r["text"] for r in rows}
        rows += [r for r in _search(lab["set_id"], q, None, 2 * k) if r["text"] not in seen][:k - len(rows)]
    if not rows:
        raise NotFound(f"The {lab['brand'] or lab['generic']} label has no {section!r} section."
                       " Call again without `section` to search the whole label.")
    return {"drug": lab["brand"] or lab["generic"], "generic": lab["generic"],
            "set_id": lab["set_id"], "label_effective": lab["effective_time"],
            "passages": [{"section": r["section"], "text": r["text"]} for r in rows]}


def alternatives(drug: str, limit: int) -> dict:
    conn = db()
    w = week()
    term = " ".join(drug.upper().split())
    if ndc := ndc11(drug):
        row = conn.execute("SELECT description FROM latest WHERE ndc = ?", (ndc,)).fetchone()
        if not row:
            raise NotFound(f"NDC {ndc} is not in NADAC.")
        term = row["description"]
    full, term = term, ingredient(term) or term   # "CRESTOR 10 MG TABLET" -> "CRESTOR"
    # the molecule NADAC prices under: from the label when the name is a brand, else the name
    try:
        lab = resolve_label(term)
        molecule = lab["ingredient"] or term
        epc = lab["epc"]
    except NotFound:
        molecule, epc = term, ""
    cheapest = ("SELECT description, pricing_unit, MIN(CAST(unit_price AS REAL)) AS lo, COUNT(*) AS n"
                " FROM latest WHERE as_of_date = ? AND ingredient = ? GROUP BY description, pricing_unit"
                " ORDER BY lo LIMIT ?")
    same = conn.execute(cheapest, (w, molecule, limit)).fetchall()
    brand = conn.execute(
        "SELECT description, CAST(unit_price AS REAL) AS p, CAST(generic_price AS REAL) AS g, pricing_unit"
        " FROM latest WHERE as_of_date = ? AND (description = ? OR description LIKE ?)"
        " AND rate_class IN ('B', 'B-ANDA')"
        " AND CAST(generic_price AS REAL) > 0 AND CAST(unit_price AS REAL) > CAST(generic_price AS REAL)"
        " GROUP BY description ORDER BY description = ? DESC, description LIMIT ?",
        (w, full, f"{term} %", full, limit)).fetchall()
    cls = []
    if epc:
        others = conn.execute("SELECT DISTINCT ingredient FROM label WHERE epc = ? AND ingredient != ?"
                              " AND ingredient IS NOT NULL", (epc, molecule)).fetchall()
        for (other,) in others:
            r = conn.execute(cheapest, (w, other, 1)).fetchone()
            if r:
                cls.append({"ingredient": other, "description": r["description"],
                            "unit_price": money(r["lo"]), "pricing_unit": r["pricing_unit"]})
        cls = sorted(cls, key=lambda c: float(c["unit_price"]))[:limit]
    if not (same or brand or cls):
        raise NotFound(f"No current NADAC products found for {drug!r}. Use lookup_cms_drug_price"
                       " to find the name NADAC uses, then call again with it.")
    return {"as_of_date": w, "molecule": molecule, "drug_class": epc or None,
            "same_molecule": [{"description": r["description"], "unit_price": money(r["lo"]),
                               "pricing_unit": r["pricing_unit"], "ndc_count": r["n"]} for r in same],
            "brand_vs_generic": [{"description": r["description"], "brand_unit_price": money(r["p"]),
                                  "generic_unit_price": money(r["g"]), "pricing_unit": r["pricing_unit"],
                                  "saving_pct": round((r["p"] - r["g"]) / r["p"] * 100, 1)} for r in brand],
            "same_class": cls,
            "note": NOT_PATIENT_PRICE + " Per-unit prices of different drugs or strengths are not"
                    " dose-equivalent, and any switch is a prescriber's decision."}
