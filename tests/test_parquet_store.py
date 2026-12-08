"""ParquetStore: export query shape and set-based editorial stamping."""

import hashlib

import duckdb
from sqlalchemy.dialects import postgresql

from crawler.storage.parquet_store import ARTICLE_COLUMNS, ParquetStore


def _write_snapshot(store: ParquetStore, ids, picks=None):
    """Write a minimal snapshot with the full canonical column set."""
    picks = picks or {}
    con = duckdb.connect()
    try:
        rows = []
        for aid in ids:
            rank, note, cat, at = picks.get(aid, (None, None, None, None))
            rows.append(
                f"({aid}, 'https://x.edu/{aid}', {'NULL' if rank is None else rank}, "
                f"{'NULL' if note is None else repr(note)}, "
                f"{'NULL' if cat is None else repr(cat)}, "
                f"{'NULL' if at is None else repr(at)})"
            )
        con.execute(
            "CREATE TABLE seed (article_id BIGINT, url VARCHAR, editorial_pick_rank INTEGER, "
            "editorial_note VARCHAR, editorial_impact_category VARCHAR, editorial_picked_at VARCHAR)"
        )
        con.execute("INSERT INTO seed VALUES " + ", ".join(rows))
        explicit = {
            "article_id", "url", "editorial_pick_rank", "editorial_note",
            "editorial_impact_category", "editorial_picked_at",
        }
        cols = ", ".join(
            c if c in explicit else f"NULL AS {c}" for c in ARTICLE_COLUMNS
        )
        con.execute(
            f"COPY (SELECT {cols} FROM seed ORDER BY article_id) "
            f"TO '{store.articles_path}' (FORMAT 'parquet')"
        )
    finally:
        con.close()


def _picks_in(store: ParquetStore):
    con = duckdb.connect()
    try:
        return con.execute(
            f"SELECT article_id, editorial_pick_rank, editorial_note, "
            f"editorial_impact_category, editorial_picked_at "
            f"FROM read_parquet('{store.articles_path}') "
            f"WHERE editorial_pick_rank IS NOT NULL ORDER BY article_id"
        ).fetchall()
    finally:
        con.close()


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_export_statement_uses_window_not_correlated_subquery():
    sql = str(
        ParquetStore._export_statement().compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "row_number() OVER (PARTITION BY ai_analyses.article_id" in sql
    assert "NULLS LAST" in sql
    # The old plan's killer: LIMIT inside a per-row correlated IN subquery.
    assert "LIMIT" not in sql.upper()
    assert sql.rstrip().endswith("ORDER BY articles.article_id")


def test_save_editorial_picks_stamps_and_clears_stale(tmp_path):
    store = ParquetStore(tmp_path)
    _write_snapshot(store, [1, 2, 3], picks={3: (1, "old", "Major Funding", "2026-01-01T00:00:00+00:00")})

    n = store.save_editorial_picks(
        [{"article_id": 1, "rank": 1, "editorial_note": "a", "impact_category": "Policy Impact"},
         {"article_id": 2, "rank": 2, "editorial_note": "b"},
         {"article_id": 99, "rank": 3, "editorial_note": "missing row"}]
    )

    assert n == 2
    got = _picks_in(store)
    assert [(r[0], r[1], r[2], r[3]) for r in got] == [
        (1, 1, "a", "Policy Impact"),
        (2, 2, "b", "Scientific Breakthrough"),  # default category
    ]  # article 3's stale pick was cleared
    # Schema and column order preserved.
    con = duckdb.connect()
    cols = [d[0] for d in con.execute(f"SELECT * FROM read_parquet('{store.articles_path}') LIMIT 0").description]
    con.close()
    assert cols == ARTICLE_COLUMNS


def test_save_editorial_picks_is_byte_stable_when_picks_unchanged(tmp_path):
    store = ParquetStore(tmp_path)
    _write_snapshot(store, [1, 2, 3])
    picks = [{"article_id": 2, "rank": 1, "editorial_note": "x", "impact_category": "Major Funding"}]

    store.save_editorial_picks(picks)
    first = _sha(store.articles_path)
    first_picked_at = _picks_in(store)[0][4]

    store.save_editorial_picks(picks)
    assert _sha(store.articles_path) == first
    assert _picks_in(store)[0][4] == first_picked_at


def test_save_editorial_picks_restamps_when_pick_changes(tmp_path):
    store = ParquetStore(tmp_path)
    _write_snapshot(store, [1, 2], picks={2: (1, "x", "Major Funding", "2026-01-01T00:00:00+00:00")})

    store.save_editorial_picks([{"article_id": 2, "rank": 1, "editorial_note": "new note", "impact_category": "Major Funding"}])

    (row,) = _picks_in(store)
    assert row[2] == "new note"
    assert row[4] != "2026-01-01T00:00:00+00:00"


def test_save_editorial_picks_empty_clears_all(tmp_path):
    store = ParquetStore(tmp_path)
    _write_snapshot(store, [1, 2], picks={1: (1, "x", "Major Funding", "2026-01-01T00:00:00+00:00")})

    assert store.save_editorial_picks([]) == 0
    assert _picks_in(store) == []


def test_real_content_hash_drops_hydration_placeholder():
    from types import SimpleNamespace

    from crawler.storage.parquet_store import _real_content_hash

    url_row = SimpleNamespace(url="https://x.edu/a")
    placeholder = hashlib.sha256(b"Title").hexdigest()
    assert _real_content_hash(SimpleNamespace(content_hash=placeholder, title="Title"), url_row) is None
    url_placeholder = hashlib.sha256(b"https://x.edu/a").hexdigest()
    assert _real_content_hash(SimpleNamespace(content_hash=url_placeholder, title=None), url_row) is None
    real = hashlib.sha256(b"full article text").hexdigest()
    assert _real_content_hash(SimpleNamespace(content_hash=real, title="Title"), url_row) == real
    assert _real_content_hash(SimpleNamespace(content_hash=None, title="Title"), url_row) is None


# ─────────────────────────── topics columns (PR1) ───────────────────────────

from datetime import date, datetime  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

import pytest  # noqa: E402

from crawler.db.models import Article  # noqa: E402

_ANALYZED = datetime(2026, 12, 1, 12, 0, 0)


def _pg_row(aid, *, ai, analyzed=True, metadata=None, themes=None, pub=date(2026, 11, 30)):
    """One (article, url, analysis) tuple as the export statement yields it."""
    md = dict(metadata or {})
    if themes is not None:
        md["themes"] = themes
    article = SimpleNamespace(
        article_id=aid,
        title=f"Title {aid}",
        author="",
        university_name="U",
        published_date=pub,
        first_scraped=datetime(2026, 11, 30, 8, 0, 0),
        last_analyzed=_ANALYZED if analyzed else None,
        is_ai_related=ai,
        ai_confidence_score=0.9,
        word_count=100,
        language="en",
        content="body",
        content_hash=None,
        summary=None,
        article_metadata=md or None,
    )
    url_row = SimpleNamespace(url=f"https://x.edu/{aid}", url_hash=f"h{aid}", hostname="x.edu")
    analysis = SimpleNamespace(
        consensus_summary="sum", claude_summary="sum", claude_key_points=["k"],
        openai_category=None, relevance_score=5,
    )
    return article, url_row, analysis


def _export(store, pg_rows):
    session = MagicMock()
    session.execute.return_value.all.return_value = pg_rows
    return store.export_from_postgres(session)


def _read(store, cols="article_id, is_ai_related, topics, topics_source"):
    con = duckdb.connect()
    try:
        return con.execute(
            f"SELECT {cols} FROM read_parquet('{store.articles_path}') ORDER BY article_id"
        ).fetchall()
    finally:
        con.close()


def _hydrate(store):
    """Run hydrate_postgres against a mock session; return the Article objects."""
    session = MagicMock()
    session.query.return_value.limit.return_value.first.return_value = None
    store.hydrate_postgres(session)
    saved = [obj for call in session.bulk_save_objects.call_args_list for obj in call.args[0]]
    return {a.article_id: a for a in saved if isinstance(a, Article)}


def test_topics_columns_are_trailing_and_typed(tmp_path):
    assert ARTICLE_COLUMNS[-2:] == ["topics", "topics_source"]
    store = ParquetStore(tmp_path)
    _export(store, [_pg_row(1, ai=True)])
    con = duckdb.connect()
    desc = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{store.articles_path}')").fetchall()
    con.close()
    assert [d[0] for d in desc] == ARTICLE_COLUMNS
    types = {d[0]: d[1] for d in desc}
    assert types["topics"] == "VARCHAR[]"
    assert types["topics_source"] == "VARCHAR"


def test_export_topics_derivation_and_invariant(tmp_path):
    store = ParquetStore(tmp_path)
    _export(store, [
        _pg_row(1, ai=True),                                     # derived ['ai']
        _pg_row(2, ai=False),                                    # derived []
        _pg_row(3, ai=False, analyzed=False),                    # unlabelled -> NULL
        _pg_row(4, ai=False, metadata={"topics": ["quantum"], "topics_source": "relabel_x"}),
        _pg_row(5, ai=True, metadata={"topics": ["robotics"]}),  # is_ai_related wins: prepend ai
        _pg_row(6, ai=False, metadata={"topics": ["ai", "quantum"]}),  # drop ai
        _pg_row(7, ai=False, metadata={"topics": []}),           # [] kept, not re-derived
        _pg_row(8, ai=False, analyzed=False, metadata={"topics": ["quantum"]}),  # list kept even unanalyzed
        _pg_row(9, ai=True, metadata={"topics": ["ai", "bogus", "ai"]}),  # validated
    ])
    assert _read(store) == [
        (1, True, ["ai"], None),
        (2, False, [], None),
        (3, False, None, None),
        (4, False, ["quantum"], "relabel_x"),
        (5, True, ["ai", "robotics"], None),
        (6, False, ["quantum"], None),
        (7, False, [], None),
        (8, False, ["quantum"], None),
        (9, True, ["ai"], None),
    ]
    for _, ai, topics, _src in _read(store):
        if topics is not None:
            assert ai == ("ai" in topics)


def test_topics_round_trip_through_hydrate(tmp_path):
    store = ParquetStore(tmp_path)
    _export(store, [
        _pg_row(1, ai=True, metadata={"topics": ["ai", "robotics"], "topics_source": "analysis"},
                themes=["robotics"]),
        _pg_row(2, ai=False, metadata={"topics": [], "topics_source": "analysis"}),
        _pg_row(3, ai=False, analyzed=False),
    ])
    first = _read(store)

    arts = _hydrate(store)
    assert arts[1].article_metadata["topics"] == ["ai", "robotics"]
    assert arts[1].article_metadata["topics_source"] == "analysis"
    assert arts[1].article_metadata["themes"] == ["robotics"]
    assert arts[2].article_metadata["topics"] == []  # [] survives, not dropped
    assert "topics" not in arts[3].article_metadata  # NULL stays unlabelled
    assert "topics_source" not in arts[3].article_metadata

    # Re-export the hydrated objects: byte-for-byte identical topic columns.
    url_rows = {aid: SimpleNamespace(url=f"https://x.edu/{aid}", url_hash=f"h{aid}", hostname="x.edu")
                for aid in arts}
    analysis = SimpleNamespace(consensus_summary="sum", claude_summary="sum", claude_key_points=["k"],
                               openai_category=None, relevance_score=5)
    _export(store, [(arts[aid], url_rows[aid], analysis) for aid in sorted(arts)])
    assert _read(store) == first


def _write_legacy(store, src_store):
    """Copy a current snapshot minus the topics columns (pre-PR1 file)."""
    con = duckdb.connect()
    try:
        con.execute(
            f"COPY (SELECT * EXCLUDE (topics, topics_source) FROM read_parquet('{src_store.articles_path}')) "
            f"TO '{store.articles_path}' (FORMAT 'parquet')"
        )
    finally:
        con.close()


def test_hydrate_legacy_snapshot_uses_topics_shim(tmp_path):
    current = ParquetStore(tmp_path / "current")
    _export(current, [_pg_row(1, ai=True), _pg_row(2, ai=False), _pg_row(3, ai=False, analyzed=False)])
    legacy = ParquetStore(tmp_path / "legacy")
    _write_legacy(legacy, current)

    arts = _hydrate(legacy)
    assert arts[1].article_metadata["topics"] == ["ai"]
    assert arts[2].article_metadata["topics"] == []
    assert "topics" not in arts[3].article_metadata
    assert all("topics_source" not in a.article_metadata for a in arts.values())


def _themes_daily(store):
    con = duckdb.connect()
    try:
        return con.execute(
            f"SELECT CAST(date AS VARCHAR), topic, theme, n FROM read_parquet('{store.themes_daily_path}') "
            "ORDER BY 1, 2, 3"
        ).fetchall()
    finally:
        con.close()


def _old_themes_daily(store):
    """The pre-PR1 AI-only aggregation, verbatim."""
    con = duckdb.connect()
    try:
        return con.execute(
            f"""
            SELECT CAST(CAST(published_date AS DATE) AS VARCHAR) AS date, theme, COUNT(*)::INT AS n
            FROM (
                SELECT published_date, UNNEST(themes) AS theme
                FROM read_parquet('{store.articles_path}')
                WHERE is_ai_related AND published_date IS NOT NULL
                  AND themes IS NOT NULL AND len(themes) > 0
            )
            GROUP BY 1, 2 ORDER BY 1, 2
            """
        ).fetchall()
    finally:
        con.close()


def _mixed_rows():
    d1, d2 = date(2026, 11, 29), date(2026, 11, 30)
    return [
        _pg_row(1, ai=True, themes=["nlp_llms", "ai_policy"], pub=d1),
        _pg_row(2, ai=True, themes=["nlp_llms"], pub=d1),
        _pg_row(3, ai=True, metadata={"topics": ["ai", "robotics"]}, themes=["robotics"], pub=d2),
        _pg_row(4, ai=False, metadata={"topics": ["quantum"]}, themes=["hpc_systems"], pub=d2),
        _pg_row(5, ai=False, themes=["nlp_llms"], pub=d2),                 # out of scope
        _pg_row(6, ai=False, analyzed=False, metadata={"topics": ["quantum"]},
                themes=["hpc_systems"], pub=d2),                           # unanalyzed: excluded
        _pg_row(7, ai=True, themes=[], pub=d2),                            # no themes
        _pg_row(8, ai=True, themes=["nlp_llms"], pub=None),                # no date
    ]


def test_themes_daily_topic_rows_and_all_rows(tmp_path):
    store = ParquetStore(tmp_path)
    _export(store, _mixed_rows())
    n = store.export_themes_daily()

    got = _themes_daily(store)
    assert n == len(got)
    assert got == [
        ("2026-11-29", "ai", "ai_policy", 1),
        ("2026-11-29", "ai", "nlp_llms", 2),
        ("2026-11-29", "all", "ai_policy", 1),
        ("2026-11-29", "all", "nlp_llms", 2),
        ("2026-11-30", "ai", "robotics", 1),
        ("2026-11-30", "all", "hpc_systems", 1),
        ("2026-11-30", "all", "robotics", 1),  # multi-topic article counted once
        ("2026-11-30", "quantum", "hpc_systems", 1),
        ("2026-11-30", "robotics", "robotics", 1),
    ]
    con = duckdb.connect()
    desc = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{store.themes_daily_path}')").fetchall()
    con.close()
    assert [(d[0], d[1]) for d in desc] == [
        ("date", "DATE"), ("topic", "VARCHAR"), ("theme", "VARCHAR"), ("n", "INTEGER"),
    ]
    # topic='ai' reproduces the pre-PR1 file exactly.
    assert [(d, th, c) for d, t, th, c in got if t == "ai"] == _old_themes_daily(store)


@pytest.mark.parametrize("legacy", [False, True])
def test_themes_daily_ai_parity_with_old_logic(tmp_path, legacy):
    current = ParquetStore(tmp_path / "current")
    rows = [r for r in _mixed_rows() if not (r[0].article_metadata or {}).get("topics")]
    _export(current, rows)
    store = current
    if legacy:
        store = ParquetStore(tmp_path / "legacy")
        _write_legacy(store, current)

    store.export_themes_daily()
    got = _themes_daily(store)
    ai = [(d, th, c) for d, t, th, c in got if t == "ai"]
    assert ai == _old_themes_daily(store)
    # With AI-only labels, 'all' equals 'ai'.
    assert [(d, th, c) for d, t, th, c in got if t == "all"] == ai
    assert {t for _, t, _, _ in got} == {"ai", "all"}
