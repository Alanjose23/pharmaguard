import os
from pathlib import Path

# before any pharmaguard import: every test reads the small committed fixture, never data/
os.environ["PHARMAGUARD_DB"] = str(Path(__file__).parent / "fixture.db")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key-never-used")
