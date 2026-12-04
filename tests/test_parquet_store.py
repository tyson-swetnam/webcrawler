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
