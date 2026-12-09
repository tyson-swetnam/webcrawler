"""Topic vocabulary, the set_topics writer, and the in_scope SQL/Python predicates."""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm.attributes import set_committed_value

from crawler.ai import topics as topics_mod
from crawler.ai.topics import (
    TOPIC_IDS,
    TOPICS_BY_ID,
    TOPICS_PROMPT_BLOCK,
    is_in_scope,
    set_topics,
    validate_topics,
)
from crawler.db.filters import has_topic, in_scope
from crawler.db.models import Article


def _compile(clause, literal=True):
    kwargs = {"literal_binds": True} if literal else {}
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs=kwargs))


# ─────────────────────────────── vocabulary ───────────────────────────────


def test_topics_json_shape():
    path = Path(topics_mod.__file__).parent.parent / "config" / "topics.json"
    data = json.loads(path.read_text())
    assert [t["id"] for t in data["topics"]] == ["ai", "quantum", "robotics"]
    for t in data["topics"]:
        assert {"id", "label", "badge", "description", "fallback_theme"} <= set(t)
    assert TOPIC_IDS == ["ai", "quantum", "robotics"]
    assert TOPICS_BY_ID["quantum"]["label"] == "Quantum Technology"
    assert TOPICS_BY_ID["robotics"]["badge"] == "Robotics"
    assert TOPICS_BY_ID["ai"]["fallback_theme"] == "general_ai"
    assert TOPICS_BY_ID["quantum"]["fallback_theme"] == "general_quantum"
    assert TOPICS_BY_ID["robotics"]["fallback_theme"] == "robotics"


def test_prompt_block_carries_exclusions():
    for tid in TOPIC_IDS:
        assert f"- {tid} (" in TOPICS_PROMPT_BLOCK
    assert "quantum dots" in TOPICS_PROMPT_BLOCK
    assert "cameras" in TOPICS_PROMPT_BLOCK
    assert "condensed-matter" in TOPICS_PROMPT_BLOCK
    assert "non-robotic prosthetics" in TOPICS_PROMPT_BLOCK
    assert "joint infections" in TOPICS_PROMPT_BLOCK
    assert "passing mention" in TOPICS_PROMPT_BLOCK


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ([], []),
        ("", []),
        (["AI", "Quantum"], ["ai", "quantum"]),
        (["robotics", "ai", "robotics"], ["robotics", "ai"]),
        (["ai", "biology", None, " Quantum "], ["ai", "quantum"]),
        ("quantum, robotics ai", ["quantum", "robotics", "ai"]),
        ('["ai", "robotics"]', ["ai", "robotics"]),
        (("robotics",), ["robotics"]),
        (["nonsense"], []),
    ],
)
def test_validate_topics(raw, expected):
    assert validate_topics(raw) == expected


# ─────────────────────────────── set_topics ───────────────────────────────


def _persistent_like_article(metadata):
    """A transient Article whose metadata looks loaded (committed), not dirty."""
    art = Article(article_id=1, url_id=1, title="t", content_hash="h")
    set_committed_value(art, "article_metadata", metadata)
    set_committed_value(art, "is_ai_related", False)
    return art


def test_set_topics_reassigns_new_dict_and_keeps_other_keys():
    original = {"themes": ["robotics"], "impact_scores": {"scientific": 7}}
    art = _persistent_like_article(original)
    assert not inspect(art).attrs.article_metadata.history.has_changes()

    stored = set_topics(art, ["Robotics", "ai", "bogus"], "analysis")

    assert stored == ["robotics", "ai"]
    assert art.article_metadata is not original  # reassigned, not mutated
    assert original == {"themes": ["robotics"], "impact_scores": {"scientific": 7}}
    assert art.article_metadata == {
        "themes": ["robotics"],
        "impact_scores": {"scientific": 7},
        "topics": ["robotics", "ai"],
        "topics_source": "analysis",
    }
    # The JSONB column isn't mutable-tracked: only reassignment is flushed.
    assert inspect(art).attrs.article_metadata.history.has_changes()
    assert art.is_ai_related is True


@pytest.mark.parametrize(
    "topics,ai",
    [(["ai"], True), ([], False), (["quantum"], False), (["quantum", "ai"], True)],
)
def test_set_topics_keeps_is_ai_related_invariant(topics, ai):
    art = SimpleNamespace(article_metadata=None, is_ai_related=not ai)
    set_topics(art, topics, "relabel_test")
    assert art.is_ai_related is ai
    assert art.is_ai_related == ("ai" in art.article_metadata["topics"])
    assert art.article_metadata["topics_source"] == "relabel_test"


def test_set_topics_rejects_none():
    art = SimpleNamespace(article_metadata={}, is_ai_related=False)
    with pytest.raises(ValueError):
        set_topics(art, None, "analysis")


def test_store_batch_writes_topics_without_clobbering_themes():
    import crawler.__main__ as main_mod

    db = MagicMock()
    ai_art = _persistent_like_article({"discovered_via": "rss"})
    other_art = _persistent_like_article(None)

    def analysis(is_ai):
        return {
            "claude": {
                "summary": "s",
                "key_points": ["k"],
                "themes": ["robotics"],
                "impact_scores": {"scientific": 6, "financial": 2, "partnership": 3},
            },
            "consensus": {"summary": "s", "is_ai_related": is_ai, "confidence": 0.9, "relevance_score": 7},
        }

    stored = main_mod._store_batch(db, [ai_art, other_art], [analysis(True), analysis(False)])

    assert stored == 2
    assert ai_art.article_metadata == {
        "discovered_via": "rss",
        "themes": ["robotics"],
        "impact_scores": {"scientific": 6, "financial": 2, "partnership": 3},
        "topics": ["ai"],
        "topics_source": "analysis",
    }
    assert ai_art.is_ai_related is True
    assert other_art.article_metadata["topics"] == []
    assert other_art.article_metadata["themes"] == ["robotics"]
    assert other_art.is_ai_related is False
    assert inspect(ai_art).attrs.article_metadata.history.has_changes()


# ─────────────────────────────── predicates ───────────────────────────────


def test_in_scope_compiles_for_postgresql():
    sql = _compile(in_scope())
    assert "articles.last_analyzed IS NOT NULL" in sql
    assert "articles.is_ai_related IS true" in sql
    assert "?|" in sql  # JSONB has_any
    assert "ARRAY['quantum', 'robotics']" in sql
    # PG14+ renders JSONB subscripting (metadata['topics']); older servers
    # get the -> operator. Either way the topics key must be addressed.
    assert "articles.article_metadata['topics']" in sql or "articles.article_metadata -> 'topics'" in sql
    pg13 = postgresql.dialect()
    pg13._supports_jsonb_subscripting = False
    legacy_sql = str(in_scope().compile(dialect=pg13, compile_kwargs={"literal_binds": True}))
    assert "articles.article_metadata -> 'topics'" in legacy_sql and "?|" in legacy_sql
    assert " AND " in sql and " OR " in sql


def test_has_topic_compiles_for_postgresql():
    ai_sql = _compile(has_topic("ai"))
    assert "articles.last_analyzed IS NOT NULL" in ai_sql
    assert "articles.is_ai_related IS true" in ai_sql
    q_sql = _compile(has_topic("quantum"), literal=False)
    assert "articles.last_analyzed IS NOT NULL" in q_sql
    assert "@>" in q_sql


def _art(analyzed=True, ai=False, metadata=None):
    return SimpleNamespace(
        last_analyzed=datetime.now(timezone.utc) if analyzed else None,
        is_ai_related=ai,
        article_metadata=metadata,
    )


@pytest.mark.parametrize(
    "art,expected",
    [
        (_art(ai=True), True),
        (_art(ai=True, analyzed=False), False),
        (_art(metadata={"topics": ["quantum"]}), True),
        (_art(metadata={"topics": ["robotics", "ai"]}), True),
        (_art(analyzed=False, metadata={"topics": ["quantum"]}), False),
        (_art(metadata={"topics": []}), False),
        (_art(metadata=None), False),
        (_art(metadata={"topics": "quantum"}), False),  # non-list is unlabelled
    ],
)
def test_is_in_scope(art, expected):
    assert is_in_scope(art) is expected
