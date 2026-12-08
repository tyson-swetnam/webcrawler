"""
Top-level coverage topics (AI, quantum, robotics).

An article's ``topics`` is a multi-label list drawn from ``TOPIC_IDS``:

- ``None``  — not labelled yet (unanalyzed);
- ``[]``    — labelled and out of scope;
- non-empty — in scope.

Topics live in ``article_metadata['topics']`` (no ORM column) alongside
``article_metadata['topics_source']``. ``set_topics`` is the single writer
and keeps ``is_ai_related == ('ai' in topics)`` so historical rows and the
AI-only queries stay correct.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Topics that make an article in scope on their own, beyond is_ai_related.
NON_AI_TOPICS = ("quantum", "robotics")


def _load_topics_config() -> Dict[str, Any]:
    """Load the topic vocabulary from crawler/config/topics.json."""
    path = Path(__file__).parent.parent / "config" / "topics.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning(f"Could not load topics.json ({e}); falling back to AI-only")
        return {
            "version": 0,
            "topics": [
                {
                    "id": "ai",
                    "label": "Artificial Intelligence",
                    "badge": "AI",
                    "description": "Artificial intelligence and machine learning.",
                    "fallback_theme": "general_ai",
                }
            ],
        }


TOPICS_CONFIG = _load_topics_config()
TOPICS: List[Dict[str, Any]] = list(TOPICS_CONFIG.get("topics", []))
TOPIC_IDS: List[str] = [t["id"] for t in TOPICS]
TOPICS_BY_ID: Dict[str, Dict[str, Any]] = {t["id"]: t for t in TOPICS}


def topics_prompt_block() -> str:
    """Render the topic definitions as a compact block for model prompts."""
    return "\n".join(f"- {t['id']} ({t['label']}): {t['description']}" for t in TOPICS)


TOPICS_PROMPT_BLOCK = topics_prompt_block()


def validate_topics(raw: Any) -> Optional[List[str]]:
    """Return validated topic ids, deduplicated in first-seen order.

    Accepts a list/tuple of ids or a comma/space separated string. Tokens are
    lowercased and anything outside the vocabulary is dropped. ``None`` stays
    ``None`` (unlabelled) — it is never coerced to ``[]`` (out of scope).
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip().strip("[]").strip()
        tokens = re.split(r"[,\s]+", cleaned) if cleaned else []
    else:
        tokens = list(raw)

    seen: List[str] = []
    for token in tokens:
        if token is None:
            continue
        tid = str(token).strip().strip("\"'").lower()
        if tid and tid in TOPICS_BY_ID and tid not in seen:
            seen.append(tid)
    return seen


def set_topics(article, topics: Any, source: str) -> List[str]:
    """Write ``topics`` + ``topics_source`` onto an article; the only writer.

    Reassigns ``article.article_metadata`` as a NEW dict: the JSONB column is
    not mutable-tracked, so in-place edits would never be flushed. Also sets
    ``article.is_ai_related = 'ai' in topics`` to keep the invariant.

    Returns the validated topic list that was stored.
    """
    validated = validate_topics(topics)
    if validated is None:
        raise ValueError(
            "set_topics requires a list of topics (use [] for out of scope)"
        )
    current = article.article_metadata
    base = dict(current) if isinstance(current, dict) else {}
    base["topics"] = list(validated)
    base["topics_source"] = source
    article.article_metadata = base
    article.is_ai_related = "ai" in validated
    return validated


def article_topics(article) -> Optional[List[str]]:
    """The article's stored topics list, or None when unlabelled."""
    metadata = article.article_metadata
    if not isinstance(metadata, dict):
        return None
    topics = metadata.get("topics")
    return list(topics) if isinstance(topics, list) else None


def is_in_scope(article) -> bool:
    """Python twin of ``crawler.db.filters.in_scope()`` for ORM object lists."""
    if article.last_analyzed is None:
        return False
    if article.is_ai_related:
        return True
    topics = article_topics(article) or []
    return any(t in topics for t in NON_AI_TOPICS)
