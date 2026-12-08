"""Write small Parquet fixtures for the DuckDB-WASM analytics smoke test.

Uses the pipeline's own writer (ParquetStore: ARTICLE_COLUMNS + the pinned
Arrow schema + zstd COPY, then export_themes_daily) so the fixtures are
byte-compatible with what CI publishes to docs/data/. The point of the smoke
test is to catch the python duckdb WRITER (constraints.txt) drifting ahead of
the duckdb-wasm READER pinned in docs/analytics.html.

Dates are relative to today so every 30/60/90-day dashboard window has rows.
Topics rotate through ['ai'], ['quantum'], ['robotics'], ['ai', 'robotics']
and [] (NULL for the unanalyzed backlog row), with is_ai_related kept equal
to 'ai' in topics, so every topic scope has rows.

--legacy writes the same rows the way snapshots looked before the topic
columns existed: articles.parquet without topics/topics_source and an
AI-only themes_daily.parquet without a topic column. The dashboard must keep
loading those (a seeded old parquet can ship next to new JS).

Usage: python tests/wasm_smoke/make_fixtures.py
       (no arguments: writes BOTH tests/wasm_smoke/fixtures/current and
       tests/wasm_smoke/fixtures/legacy -- the dirs a bare smoke.mjs reads)
       python tests/wasm_smoke/make_fixtures.py OUT_DIR
       (current-format fixtures only, into OUT_DIR)
       python tests/wasm_smoke/make_fixtures.py --legacy [OUT_DIR]
       (legacy fixtures only; default OUT_DIR: tests/wasm_smoke/fixtures/legacy)
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

# crawler.config.settings builds a global Settings() at import time and
# requires DATABASE_URL; nothing here connects to it (same as conftest.py).
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import duckdb  # noqa: E402

from crawler.storage.parquet_store import ARTICLE_COLUMNS, ParquetStore  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
TOPIC_COLUMNS = ("topics", "topics_source")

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
TOPIC_SETS = [["ai"], ["quantum"], ["robotics"], ["ai", "robotics"], []]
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
        # Offset per block of 5 so topics don't move in lockstep with the
        # university / theme rotations (both i % 5).
        topics = TOPIC_SETS[(i + i // 5) % len(TOPIC_SETS)]
        ai = "ai" in topics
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
            topics=list(topics),
            topics_source="analysis",
        )
        if i < 10:  # editorial picks
            row.update(
                editorial_pick_rank=i + 1,
                editorial_note=f"Why story {i} matters",
                editorial_impact_category=CATEGORIES[i % len(CATEGORIES)],
                editorial_picked_at=datetime.combine(today, datetime.min.time()).isoformat(),
            )
        if i == 58:  # an unanalyzed backlog row: unlabelled, not AI yet
            row.update(
                last_analyzed=None,
                pending_content="Full text awaiting analysis",
                is_ai_related=False,
                ai_confidence_score=None,
                topics=None,
                topics_source=None,
            )
        rows.append(row)
    return rows


def write_current(out_dir: Path) -> None:
    missing = [c for c in TOPIC_COLUMNS if c not in ARTICLE_COLUMNS]
    if missing:
        sys.exit(f"ParquetStore.ARTICLE_COLUMNS lacks {missing}; the fixture would not be current")
    out_dir.mkdir(parents=True, exist_ok=True)
    store = ParquetStore(out_dir)
    store._write_rows(build_rows(date.today()))
    rows = store.export_themes_daily()
    con = duckdb.connect()
    try:
        probe = con.execute(f"SELECT * FROM read_parquet('{store.themes_daily_path}') LIMIT 0")
        cols = [d[0] for d in probe.description]
    finally:
        con.close()
    if cols != ["date", "topic", "theme", "n"]:
        sys.exit(f"export_themes_daily wrote columns {cols}, expected [date, topic, theme, n]")
    print(f"Wrote {store.articles_path} and {store.themes_daily_path} ({rows} theme-day rows)")


def write_legacy(out_dir: Path) -> None:
    """Pre-topics snapshot: same rows minus the topic columns, AI-only themes_daily."""
    out_dir.mkdir(parents=True, exist_ok=True)
    articles = out_dir / "articles.parquet"
    themes_daily = out_dir / "themes_daily.parquet"
    with tempfile.TemporaryDirectory() as tmp:
        write_current(Path(tmp))
        current = Path(tmp) / "articles.parquet"
        con = duckdb.connect()
        try:
            con.execute(
                f"COPY (SELECT * EXCLUDE ({', '.join(TOPIC_COLUMNS)}) FROM read_parquet('{current}')) "
                f"TO '{articles}' (FORMAT 'parquet', COMPRESSION 'zstd')"
            )
            # The export_themes_daily query as it was before topics existed.
            con.execute(
                f"""
                COPY (
                    SELECT CAST(published_date AS DATE) AS date, theme, COUNT(*)::INT AS n
                    FROM (
                        SELECT published_date, UNNEST(themes) AS theme
                        FROM read_parquet('{articles}')
                        WHERE is_ai_related
                          AND published_date IS NOT NULL
                          AND themes IS NOT NULL
                          AND len(themes) > 0
                    )
                    GROUP BY 1, 2
                    ORDER BY 1, 2
                ) TO '{themes_daily}' (FORMAT 'parquet', COMPRESSION 'zstd')
                """
            )
            ncols = len(con.execute(f"SELECT * FROM read_parquet('{articles}') LIMIT 0").description)
        finally:
            con.close()
    print(f"Wrote legacy {articles} ({ncols} columns) and {themes_daily}")


def main() -> None:
    args = sys.argv[1:]
    legacy = "--legacy" in args
    args = [a for a in args if a != "--legacy"]
    if not args and not legacy:
        # Bare invocation: write both default dirs, which is what a bare
        # `node smoke.mjs` / `npm run smoke` reads.
        write_current(FIXTURES / "current")
        write_legacy(FIXTURES / "legacy")
        return
    out_dir = Path(args[0]) if args else FIXTURES / ("legacy" if legacy else "current")
    (write_legacy if legacy else write_current)(out_dir)


if __name__ == "__main__":
    main()
