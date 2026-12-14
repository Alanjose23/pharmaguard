"""Cut tests/fixture.db (a few drugs) from data/pharmaguard.db, so tests run without the full file."""

import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixture.db"
INGREDIENTS = ("ATORVASTATIN", "SIMVASTATIN", "LOVASTATIN", "LISINOPRIL", "CRESTOR", "LIPITOR")
GENERICS = ("LEVOTHYROXINE SODIUM", "ATORVASTATIN CALCIUM", "SIMVASTATIN", "LOVASTATIN",
            "ARIPIPRAZOLE", "FLUOXETINE")

OUT.unlink(missing_ok=True)
conn = sqlite3.connect(OUT)
conn.execute("ATTACH ? AS src", (f"file:{ROOT / 'data' / 'pharmaguard.db'}?mode=ro",))
ing = ",".join("?" * len(INGREDIENTS))
gen = ",".join("?" * len(GENERICS))
conn.executescript("""
    CREATE TABLE latest AS SELECT * FROM src.latest WHERE 0;
    CREATE TABLE nadac AS SELECT * FROM src.nadac WHERE 0;
    CREATE TABLE label AS SELECT * FROM src.label WHERE 0;
    CREATE VIRTUAL TABLE passage USING fts5(set_id UNINDEXED, names, section UNINDEXED, text,
        tokenize = 'porter');
""")
conn.execute(f"INSERT INTO latest SELECT * FROM src.latest WHERE ingredient IN ({ing})", INGREDIENTS)
conn.execute("INSERT INTO nadac SELECT * FROM src.nadac WHERE ndc IN (SELECT ndc FROM latest)")
# one label per generic, the first loaded, so resolution matches the full database
conn.execute(f"INSERT INTO label SELECT * FROM src.label WHERE rowid IN"
             f" (SELECT MIN(rowid) FROM src.label WHERE generic IN ({gen}) GROUP BY generic)", GENERICS)
conn.execute("INSERT INTO passage SELECT set_id, names, section, text FROM src.passage"
             " WHERE set_id IN (SELECT set_id FROM label)")
conn.commit()
conn.execute("DETACH src")
conn.execute("VACUUM")
print(OUT, f"{OUT.stat().st_size / 1e6:.1f} MB")
