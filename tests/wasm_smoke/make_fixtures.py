"""Write small Parquet fixtures for the DuckDB-WASM analytics smoke test.

Uses the pipeline's own writer (ParquetStore: ARTICLE_COLUMNS + the pinned
Arrow schema + zstd COPY, then export_themes_daily) so the fixtures are
byte-compatible with what CI publishes to docs/data/. The point of the smoke
test is to catch the python duckdb WRITER (constraints.txt) drifting ahead of
the duckdb-wasm READER pinned in docs/analytics.html.

Dates are relative to today so every 30/60/90-day dashboard window has rows.

Usage: python tests/wasm_smoke/make_fixtures.py [OUT_DIR]
       (default OUT_DIR: tests/wasm_smoke/fixtures)
"""

from __future__ import annotations

import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

# crawler.config.settings builds a global Settings() at import time and
# requires DATABASE_URL; nothing here connects to it (same as conftest.py).
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from crawler.storage.parquet_store import ARTICLE_COLUMNS, ParquetStore  # noqa: E402

UNIVERSITIES = [
    "Stanford University",
    "Massachusetts Institute of Technology",
    "University of Arizona",
    "Argonne National Laboratory",
    "ETH Zurich",
]
THEME_SETS = [
    ["nlp_llms", "generative_ai"],
    ["biomedical_ai", "computer_vision", "ai_ethics"],
    ["robotics"],
    ["hpc_systems", "ai_partnerships"],
    ["climate_ai", "ai_funding", "materials_ai"],
]
CATEGORIES = [
    "Scientific Breakthrough",
    "Major Funding",
    "Strategic Partnership",
    "Policy Impact",
]


def build_rows(today: date) -> list[dict]:
    rows = []
    for i in range(60):
        published = today - timedelta(days=(i * 3) % 100)  # spans 0-99 days
        ai = i % 5 != 4
        url = f"https://news.example.edu/{i}"
        row = {col: None for col in ARTICLE_COLUMNS}
        row.update(
            article_id=1_000_000 + i,
            url=url,
            url_hash=f"{i:064x}",
            hostname="news.example.edu",
            title=f"Fixture article {i}",
            author="Fixture Author" if i % 2 else None,
            # Exercise the NULL / empty-string filters too.
            university_name=(
                None if i % 11 == 0 else "" if i % 13 == 0 else UNIVERSITIES[i % len(UNIVERSITIES)]
            ),
            published_date=None if i == 59 else published,
            first_scraped=datetime.combine(published, datetime.min.time()),
            last_analyzed=datetime.combine(published, datetime.min.time()) + timedelta(hours=2),
            is_ai_related=ai,
            ai_confidence_score=0.9 if ai else 0.1,
            word_count=500 + i,
            language="en",
            consensus_summary=f"Summary {i}",
            claude_summary=f"Summary {i}",
            claude_key_points=[f"Point {i}a", f"Point {i}b"],
            relevance_score=float(1 + i % 10),
            # Some articles carry no themes / an empty list.
            themes=None if i % 7 == 6 else [] if i % 17 == 16 else THEME_SETS[i % len(THEME_SETS)],
            impact_scientific=None if i % 9 == 8 else float(1 + i % 10),
            impact_financial=None if i % 9 == 8 else float(1 + (i * 3) % 10),
            impact_partnership=None if i % 9 == 8 else float(1 + (i * 7) % 10),
        )
        if i < 10:  # editorial picks
            row.update(
                editorial_pick_rank=i + 1,
                editorial_note=f"Why story {i} matters",
                editorial_impact_category=CATEGORIES[i % len(CATEGORIES)],
                editorial_picked_at=datetime.combine(today, datetime.min.time()).isoformat(),
            )
        if i == 58:  # an unanalyzed backlog row
            row.update(last_analyzed=None, pending_content="Full text awaiting analysis")
        rows.append(row)
    return rows


def main() -> None:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "fixtures"
    out_dir.mkdir(parents=True, exist_ok=True)
    store = ParquetStore(out_dir)
    store._write_rows(build_rows(date.today()))
    pairs = store.export_themes_daily()
    print(f"Wrote {store.articles_path} and {store.themes_daily_path} ({pairs} theme-day pairs)")


if __name__ == "__main__":
    main()
