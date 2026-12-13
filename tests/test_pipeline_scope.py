"""Pipeline call sites switched from is_ai_related to topic scope (PR2+3).

Covers crawler/__main__.py (archive healing, editorial candidates, the
new-relevant-articles count, _store_batch topics, the Top News snapshot,
notifications), the local exporter's topics column, the AI-only theme
backfill, and the dashboard's theme labels. No Postgres or Claude CLI.
"""

import asyncio
import csv
import json
import re
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

import crawler.__main__ as main_mod
from crawler.ai.topics import is_in_scope

REPO = Path(__file__).parent.parent


def _compile(clause):
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _assert_in_scope_sql(sql):
    """The filter is the shared in_scope() clause, not is_ai_related alone."""
    assert "articles.last_analyzed IS NOT NULL" in sql
    assert "articles.is_ai_related IS true" in sql
    assert "?|" in sql and "ARRAY['quantum', 'robotics']" in sql
    assert "is_ai_related = true" not in sql


class _CaptureQuery:
    """Records filter clauses; returns canned rows for .all()/.count()/.first()."""

    def __init__(self, rows=None, first=None, count=0):
        self.filters = []
        self._rows = rows or []
        self._first = first
        self._count = count

    def filter(self, *args, **kwargs):
        self.filters.extend(args)
        return self

    def distinct(self):
        return self

    def order_by(self, *args):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._first

    def count(self):
        return self._count


def _article(article_id=1, *, topics=None, is_ai=False, themes=None, analyzed=True, title="t"):
    metadata = {}
    if themes is not None:
        metadata["themes"] = themes
    if topics is not None:
        metadata["topics"] = topics
    return SimpleNamespace(
        article_id=article_id,
        title=title,
        url=SimpleNamespace(url=f"https://example.edu/{article_id}"),
        university_name="Example University",
        published_date=date(2026, 12, 7),
        article_metadata=metadata or None,
        is_ai_related=is_ai,
        last_analyzed=datetime.now(timezone.utc) if analyzed else None,
        summary=None,
        author=None,
        word_count=100,
        ai_confidence_score=0.9,
    )


# ───────────────────────────── archive healing ─────────────────────────────


def test_heal_archive_pages_filters_with_in_scope(tmp_path):
    (tmp_path / "archive").mkdir()
    query = _CaptureQuery(rows=[])
    db = SimpleNamespace(query=lambda *a: query)
    gen = SimpleNamespace(github_pages_dir=tmp_path, output_dir=tmp_path)

    assert main_mod._heal_archive_pages(gen, db) == 0
    _assert_in_scope_sql(_compile(query.filters[0]))


# ─────────────────────────── editorial candidates ──────────────────────────


def test_editorial_candidates_use_in_scope_and_carry_topics_themes():
    quantum = _article(1, topics=["quantum"], themes=["quantum_computing"])
    legacy_ai = _article(2, is_ai=True, themes=["frontier_ai", "ai_safety"])  # no stored topics
    both = _article(3, topics=["robotics", "ai"], is_ai=True)

    article_q = _CaptureQuery(rows=[quantum, legacy_ai, both])
    analysis_q = _CaptureQuery(first=SimpleNamespace(consensus_summary="summary"))

    def query(model):
        return article_q if model is main_mod.Article else analysis_q

    cands = main_mod._editorial_candidates(SimpleNamespace(query=query))

    _assert_in_scope_sql(_compile(article_q.filters[0]))
    by_id = {c["article_id"]: c for c in cands}
    assert by_id[1]["topics"] == ["quantum"]
    assert by_id[1]["themes"] == ["quantum_computing"]
    assert by_id[2]["topics"] == ["ai"]  # legacy row: is_ai_related decides
    assert by_id[2]["themes"] == ["frontier_ai", "ai_safety"]
    assert by_id[3]["topics"] == ["ai", "robotics"]  # TOPIC_IDS order
    assert by_id[3]["themes"] == []
    # Existing keys the editor reads are untouched.
    for c in cands:
        assert {"article_id", "title", "url", "university_name", "published_date",
                "consensus_summary", "article_metadata"} <= set(c)


def test_editor_ignores_new_candidate_keys():
    from crawler.ai.editor import EditorialCurator

    cands = [
        {
            "article_id": i,
            "title": f"t{i}",
            "university_name": "U",
            "published_date": "2026-12-07",
            "consensus_summary": "s",
            "article_metadata": {"impact_scores": {"scientific": 5, "financial": 5, "partnership": 5}},
            "topics": ["quantum"],
            "themes": ["quantum_computing"],
        }
        for i in range(4)
    ]
    selected = EditorialCurator()._select_candidates(cands)
    assert [c["article_id"] for c in selected] and len(selected) == 4


def test_count_new_relevant_articles_uses_in_scope(monkeypatch):
    query = _CaptureQuery(count=3)

    class _Manager:
        @contextmanager
        def session_scope(self):
            yield SimpleNamespace(query=lambda *a: query)

    monkeypatch.setattr(main_mod, "get_db_manager", lambda: _Manager())
    since = datetime(2026, 12, 8, tzinfo=timezone.utc)

    assert main_mod._count_new_relevant_articles(since) == 3
    _assert_in_scope_sql(_compile(query.filters[0]))
    assert not hasattr(main_mod, "_count_new_ai_articles")


def test_refresh_top_news_keyword_is_relevant_articles():
    async def curate(phase):
        return [{"article_id": 9}]

    picks, source = asyncio.run(main_mod._refresh_top_news(
        [], new_relevant_articles=1, quota_hit=False, curate=curate
    ))
    assert source == "post_analysis" and picks == [{"article_id": 9}]


# ─────────────────────────────── _store_batch ──────────────────────────────


def _analysis(topics, is_ai=None, themes=("quantum_computing",)):
    consensus = {"summary": "s", "confidence": 0.8, "relevance_score": 6}
    if topics is not None:
        consensus["topics"] = topics
    if is_ai is not None:
        consensus["is_ai_related"] = is_ai
    return {
        "claude": {"summary": "s", "key_points": ["k"], "themes": list(themes),
                   "impact_scores": {"scientific": 7, "financial": 2, "partnership": 3}},
        "consensus": consensus,
    }


@pytest.mark.parametrize(
    "topics,is_ai,expected_topics,expected_ai",
    [
        (["quantum"], False, ["quantum"], False),
        (["quantum", "ai"], True, ["quantum", "ai"], True),
        ([], False, [], False),
        # Analyzer topics win over a stale boolean: is_ai_related is derived.
        (["robotics"], True, ["robotics"], False),
        # Defensive: no topics list -> derived from the legacy boolean.
        (None, True, ["ai"], True),
        (None, False, [], False),
    ],
)
def test_store_batch_writes_analyzer_topics(topics, is_ai, expected_topics, expected_ai):
    art = _article(1, analyzed=False, is_ai=not expected_ai)
    art.article_metadata = {"discovered_via": "rss"}

    stored = main_mod._store_batch(MagicMock(), [art], [_analysis(topics, is_ai)])

    assert stored == 1
    assert art.article_metadata["topics"] == expected_topics
    assert art.article_metadata["topics_source"] == "analysis"
    assert art.article_metadata["themes"] == ["quantum_computing"]
    assert art.article_metadata["discovered_via"] == "rss"
    assert art.is_ai_related is expected_ai
    assert art.is_ai_related == ("ai" in art.article_metadata["topics"])
    assert art.last_analyzed is not None
    assert is_in_scope(art) is bool(expected_topics)


def test_store_batch_skips_none_entries():
    art = _article(1, analyzed=False)
    assert main_mod._store_batch(MagicMock(), [art], [None]) == 0
    assert art.last_analyzed is None


# ───────────────────────────── Top News snapshot ───────────────────────────


def test_save_top_news_snapshot_passes_fields_and_frontier(monkeypatch):
    seen = {}

    class _Gen:
        def __init__(self, **kwargs):
            pass

        def save_top_news_snapshot(self, picks, articles_by_id):
            seen["articles_by_id"] = articles_by_id
            return None

    monkeypatch.setattr(main_mod, "HTMLReportGenerator", _Gen)
    candidates = [
        {"article_id": 1, "title": "a", "topics": ["ai"], "themes": ["frontier_ai", "ai_safety"]},
        {"article_id": 2, "title": "b", "topics": ["quantum", "robotics"], "themes": []},
        {"article_id": 3, "title": "c"},  # legacy candidate without the new keys
    ]
    main_mod._save_top_news_snapshot([{"article_id": 1, "rank": 1}], candidates)

    by_id = seen["articles_by_id"]
    assert by_id[1]["fields"] == ["ai"] and by_id[1]["frontier"] is True
    assert by_id[2]["fields"] == ["quantum", "robotics"] and by_id[2]["frontier"] is False
    assert by_id[3]["fields"] == ["ai"] and by_id[3]["frontier"] is False
    assert by_id[1]["title"] == "a" and "university" in by_id[1]


# ─────────────────────────────── notifications ─────────────────────────────


def test_send_notifications_keeps_in_scope_and_adds_topics(monkeypatch):
    exported = {}

    class _Exporter:
        def export_all(self, articles, analyses, date):
            exported["articles"] = articles
            return {}

    class _NoHTML:
        def __init__(self, **kwargs):
            raise RuntimeError("html generation not under test")

    monkeypatch.setattr(main_mod, "LocalExporter", _Exporter)
    monkeypatch.setattr(main_mod, "HTMLReportGenerator", _NoHTML)
    monkeypatch.setattr(main_mod.settings, "save_results_to_file", True)
    monkeypatch.setattr(main_mod.settings, "enable_slack_notifications", False)
    monkeypatch.setattr(main_mod.settings, "enable_email_notifications", False)

    articles = [
        _article(1, topics=["quantum"], title="qubits"),
        _article(2, is_ai=True, title="legacy ai"),
        _article(3, topics=[], title="out of scope"),
        _article(4, topics=["robotics"], analyzed=False, title="unanalyzed"),
    ]
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None

    asyncio.run(main_mod.send_notifications(articles, [], db))

    rows = {a["title"]: a for a in exported["articles"]}
    assert set(rows) == {"qubits", "legacy ai"}
    assert rows["qubits"]["topics"] == ["quantum"]
    assert rows["qubits"]["is_ai_related"] is False
    assert rows["legacy ai"]["topics"] == ["ai"]


# ─────────────────────────────── local exporter ────────────────────────────


def test_local_exporter_csv_topics_column_and_in_scope_stats(tmp_path):
    from crawler.utils.local_exporter import LocalExporter

    articles = [
        {"title": "q", "university_name": "U", "is_ai_related": False, "topics": ["quantum"]},
        {"title": "a", "university_name": "U", "is_ai_related": True, "topics": ["ai", "robotics"]},
        {"title": "x", "university_name": "V", "is_ai_related": False, "topics": []},
        {"title": "legacy", "university_name": "V", "is_ai_related": True},
    ]
    exporter = LocalExporter(output_dir=str(tmp_path))

    path = exporter.export_csv(articles, "2026-12-08")
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert "topics" in rows[0]
    assert [r["topics"] for r in rows] == ["quantum", "ai,robotics", "", ""]
    assert articles[1]["topics"] == ["ai", "robotics"]  # caller's dicts not mutated

    json_path = exporter.export_json(articles, [], "2026-12-08")
    data = json.loads(Path(json_path).read_text())
    assert data["articles"][1]["topics"] == ["ai", "robotics"]

    stats = exporter._generate_statistics(articles)
    assert "In-Scope Articles (AI, quantum, robotics): 3" in stats
    assert "AI-Related Articles: 2" in stats
    assert "  - quantum: 1" in stats and "  - robotics: 1" in stats


# ─────────────────────────────── theme backfill ────────────────────────────


def test_backfill_themes_stays_ai_only(monkeypatch):
    from crawler.db.models import Article
    from crawler.scripts import backfill_themes as bf

    sql = _compile(bf._build_query(Session(), retag_all=True).statement)
    assert "articles.is_ai_related = true" in sql
    assert "?|" not in sql

    seen = {}

    def fake_validate(raw, topics=None):
        seen["topics"] = topics
        return list(raw)

    async def fake_run(prompt, schema, **kwargs):
        return {"results": [{"article_id": 5, "themes": ["nlp_llms"]}]}

    monkeypatch.setattr(bf, "validate_themes", fake_validate)
    monkeypatch.setattr(bf, "run_structured_prompt", fake_run)
    art = Article(article_id=5, title="t", content="c")
    assert asyncio.run(bf._tag_batch([art])) == {5: ["nlp_llms"]}
    assert seen["topics"] == ["ai"]


# ───────────────────────────── dashboard labels ────────────────────────────


def test_analytics_theme_labels_match_taxonomy():
    html = (REPO / "docs" / "analytics.html").read_text(encoding="utf-8")
    block = re.search(r"const THEME_LABELS = \{(.*?)\};", html, re.S).group(1)
    labels = dict(re.findall(r'^\s*(\w+):\s*"([^"]*)",?\s*$', block, re.M))

    taxonomy = json.loads((REPO / "crawler" / "config" / "themes.json").read_text())
    expected = {t["id"]: t.get("label") for t in taxonomy["themes"]}
    assert len(labels) == 36
    assert set(labels) == set(expected)
    assert labels["robotics"] == "Robotics (general)"
    assert labels["ai_policy"] == "Policy & Governance"
    assert labels["frontier_ai"] == "Frontier AI & Superintelligence"
    for tid, label in expected.items():
        if label:
            assert labels[tid] == label, tid
