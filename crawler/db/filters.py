"""
Shared SQL visibility predicates for topic coverage.

``in_scope()`` is the single definition of "show this article": analyzed,
and either AI (the indexed ``is_ai_related`` boolean) or tagged with a
non-AI topic in ``article_metadata['topics']`` (JSONB ``?|``).

Python twin for ORM object lists: ``crawler.ai.topics.is_in_scope``.
"""

from sqlalchemy import and_, or_
from sqlalchemy.dialects.postgresql import array

from crawler.ai.topics import NON_AI_TOPICS
from crawler.db.models import Article


def in_scope():
    """SQL clause: analyzed AND (is_ai_related OR topics ∩ {quantum, robotics})."""
    return and_(
        Article.last_analyzed.isnot(None),
        or_(
            Article.is_ai_related.is_(True),
            Article.article_metadata["topics"].has_any(array(list(NON_AI_TOPICS))),
        ),
    )


def has_topic(topic: str):
    """SQL clause: analyzed AND tagged with ``topic``.

    AI membership uses the ``is_ai_related`` column (kept equal to
    ``'ai' in topics``); other topics use JSONB containment (``@>``).
    """
    if topic == "ai":
        tagged = Article.is_ai_related.is_(True)
    else:
        tagged = Article.article_metadata["topics"].contains([topic])
    return and_(Article.last_analyzed.isnot(None), tagged)
