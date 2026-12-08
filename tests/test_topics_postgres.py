"""Postgres-backed topic storage tests (JSONB cannot run on SQLite).

Skipped unless TEST_POSTGRES_URL points at a live server (deliberately not
DATABASE_URL, which conftest.py fills with a dummy and a developer may point
at real data). CI sets it via the postgres service in tests.yml. Every test
runs inside a throwaway schema that is dropped afterwards, so nothing outside
it is touched.

Local run:
    docker run --rm -d -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:15
    TEST_POSTGRES_URL=postgresql://postgres:test@localhost:55432/postgres \
        venv/bin/python -m pytest tests/test_topics_postgres.py -q
"""

import os
import uuid
from datetime import date

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

PG_URL = os.environ.get("TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not PG_URL, reason="TEST_POSTGRES_URL not set (needs a live Postgres server)"
)

from crawler.ai.topics import article_topics, set_topics  # noqa: E402
from crawler.db.filters import has_topic, in_scope  # noqa: E402
from crawler.db.models import URL, Article, Base  # noqa: E402

IMPACT = {"scientific": 6, "financial": 2, "partnership": 3}


@pytest.fixture
def session():
    schema = f"topics_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(PG_URL)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(PG_URL, connect_args={"options": f"-csearch_path={schema}"})
    Base.metadata.create_all(engine)
    sess = sessionmaker(bind=engine)()
    try:
        yield sess
    finally:
        sess.close()
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _article(sess, n: int, metadata=None) -> Article:
    url = f"https://news.example.edu/{n}"
    u = URL(
        url=url,
        url_hash=f"{n:064d}",
        normalized_url=url,
        hostname="news.example.edu",
        status="crawled",
    )
    sess.add(u)
    sess.flush()
    art = Article(
        url_id=u.url_id,
        title=f"Article {n}",
        content="body",
        content_hash=f"{n:064x}",
        published_date=date(2026, 12, 1),
        article_metadata=metadata,
    )
    sess.add(art)
    sess.flush()
    return art


def _analysis(is_ai: bool) -> dict:
    return {
        "claude": {
            "summary": "s",
            "key_points": ["k"],
            "themes": ["robotics", "nlp_llms"],
            "impact_scores": IMPACT,
        },
        "consensus": {"summary": "s", "is_ai_related": is_ai, "confidence": 0.9, "relevance_score": 7},
    }


def test_store_batch_metadata_survives_commit_and_reread(session):
    import crawler.__main__ as main_mod

    ai_art = _article(session, 1, {"discovered_via": "rss"})
    other_art = _article(session, 2)
    session.commit()
    ai_id, other_id = ai_art.article_id, other_art.article_id

    stored = main_mod._store_batch(session, [ai_art, other_art], [_analysis(True), _analysis(False)])
    assert stored == 2
    session.commit()
    session.expire_all()

    ai_row = session.get(Article, ai_id)
    assert ai_row.article_metadata == {
        "discovered_via": "rss",
        "themes": ["robotics", "nlp_llms"],
        "impact_scores": IMPACT,
        "topics": ["ai"],
        "topics_source": "analysis",
    }
    assert ai_row.is_ai_related is True
    assert ai_row.last_analyzed is not None

    other_row = session.get(Article, other_id)
    assert other_row.article_metadata == {
        "themes": ["robotics", "nlp_llms"],
        "impact_scores": IMPACT,
        "topics": [],
        "topics_source": "analysis",
    }
    assert other_row.is_ai_related is False


def test_set_topics_on_loaded_row_survives_commit_and_reread(session):
    art = _article(session, 3, {"themes": ["quantum_ai"], "impact_scores": IMPACT})
    session.commit()
    art_id = art.article_id
    session.expire_all()

    loaded = session.get(Article, art_id)  # persistent, committed state
    set_topics(loaded, ["quantum", "ai"], "relabel_test")
    session.commit()
    session.expire_all()

    row = session.get(Article, art_id)
    assert row.article_metadata == {
        "themes": ["quantum_ai"],
        "impact_scores": IMPACT,
        "topics": ["quantum", "ai"],
        "topics_source": "relabel_test",
    }
    assert article_topics(row) == ["quantum", "ai"]
    assert row.is_ai_related is True


def test_in_place_mutation_is_not_persisted_control(session):
    """Control: proves the tests above can fail. JSONB isn't mutable-tracked,
    so an in-place edit is silently dropped; set_topics must reassign."""
    art = _article(session, 4, {"themes": ["robotics"]})
    session.commit()
    art_id = art.article_id
    session.expire_all()

    loaded = session.get(Article, art_id)
    loaded.article_metadata["topics"] = ["robotics"]
    session.commit()
    session.expire_all()

    assert "topics" not in session.get(Article, art_id).article_metadata


def test_visibility_predicates_on_real_jsonb(session):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    rows = {
        "ai": (["ai"], now),
        "quantum": (["quantum"], now),
        "robotics_ai": (["robotics", "ai"], now),
        "out": ([], now),
        "unanalyzed": (None, None),
    }
    ids = {}
    for n, (name, (topics, analyzed)) in enumerate(rows.items(), start=10):
        art = _article(session, n)
        if topics is not None:
            set_topics(art, topics, "analysis")
        art.last_analyzed = analyzed
        ids[art.article_id] = name
    session.commit()

    def names(clause):
        return {ids[a.article_id] for a in session.query(Article).filter(clause)}

    assert names(in_scope()) == {"ai", "quantum", "robotics_ai"}
    assert names(has_topic("ai")) == {"ai", "robotics_ai"}
    assert names(has_topic("quantum")) == {"quantum"}
    assert names(has_topic("robotics")) == {"robotics_ai"}
