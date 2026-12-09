"""
Shared theme taxonomy helpers.

The taxonomy is closed-vocabulary — the model must pick from these ids,
so the dashboard's theme charts stay comparable across runs.

Since themes.json v2 every theme lists the coverage topics it belongs to
(``ai`` / ``quantum`` / ``robotics``, see ``crawler.ai.topics``). Themes that
list all three topics are cross-topic (policy, funding, partnerships, ...).
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from crawler.ai.topics import TOPIC_IDS, TOPICS_BY_ID

logger = logging.getLogger(__name__)

# The frontier/superintelligence focus theme: always kept first so the
# 5-theme cap can never drop it.
FRONTIER_THEME = "frontier_ai"


def _load_theme_taxonomy() -> Dict[str, Any]:
    """Load the fixed theme taxonomy from crawler/config/themes.json."""
    path = Path(__file__).parent.parent / "config" / "themes.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning(f"Could not load themes.json ({e}); falling back to empty taxonomy")
        return {"version": 0, "themes": []}


THEME_TAXONOMY = _load_theme_taxonomy()
_THEMES: List[Dict[str, Any]] = list(THEME_TAXONOMY.get("themes", []))

# Set of valid ids (membership checks); THEME_ID_LIST keeps file order.
THEME_IDS = {t["id"] for t in _THEMES}
THEME_ID_LIST: List[str] = [t["id"] for t in _THEMES]

# id -> topic ids the theme belongs to. Themes without a "topics" key (a v1
# file) are treated as AI-only, which is what every v1 theme was.
THEME_TOPICS: Dict[str, List[str]] = {
    t["id"]: list(t.get("topics") or ["ai"]) for t in _THEMES
}

# id -> human label (e.g. "biomedical_ai" -> "Biomedical AI").
THEME_LABELS: Dict[str, str] = {t["id"]: (t.get("label") or t["id"]) for t in _THEMES}

# topic id -> the topic's catch-all theme (general_ai / general_quantum / robotics).
TOPIC_FALLBACK_THEME: Dict[str, str] = {
    tid: TOPICS_BY_ID[tid]["fallback_theme"]
    for tid in TOPIC_IDS
    if TOPICS_BY_ID[tid].get("fallback_theme")
}

# Prompt groups, in display order.
_GROUP_TITLES = (
    ("ai", "AI"),
    ("quantum", "Quantum"),
    ("robotics", "Robotics"),
    ("cross", "Cross-topic (any topic)"),
)


def is_cross_topic(theme_id: str) -> bool:
    """True for themes that belong to every coverage topic."""
    topics = THEME_TOPICS.get(theme_id) or []
    return bool(TOPIC_IDS) and all(t in topics for t in TOPIC_IDS)


def _prompt_group(theme_id: str) -> str:
    """Which prompt group a theme is listed under.

    Cross-topic themes (all topics) go under Cross-topic; otherwise the
    theme's last non-AI topic, else AI. That files ai+robotics themes
    (embodied_ai, autonomous_vehicles) under Robotics, matching the rule
    that using a robotics theme implies the robotics topic.
    """
    if is_cross_topic(theme_id):
        return "cross"
    non_ai = [t for t in THEME_TOPICS.get(theme_id, []) if t != "ai"]
    return non_ai[-1] if non_ai else "ai"


def build_themes_prompt_block() -> str:
    """Render the taxonomy as a compact block for the model prompt, grouped
    as AI / Quantum / Robotics / Cross-topic."""
    if not _THEMES:
        return ""
    groups: Dict[str, List[str]] = {key: [] for key, _ in _GROUP_TITLES}
    for t in _THEMES:
        tid = t["id"]
        key = _prompt_group(tid)
        topics = THEME_TOPICS.get(tid, [])
        tag = ""
        if key != "cross" and len(topics) > 1:
            tag = f" [topics: {'+'.join(topics)}]"
        groups.setdefault(key, []).append(f"- {tid}{tag}: {t.get('description', '')}")

    sections = []
    for key, title in _GROUP_TITLES:
        lines = groups.get(key) or []
        if lines:
            sections.append(f"{title}:\n" + "\n".join(lines))
    return "\n\n".join(sections)


THEMES_PROMPT_BLOCK = build_themes_prompt_block()


def validate_themes(raw: Any, topics: Optional[Sequence[str]] = None) -> List[str]:
    """Return validated, deduplicated theme ids (max 5).

    Accepts a list of ids or a comma/space separated string. Drops tokens
    not in the taxonomy so charts only ever see valid ids. ``frontier_ai`` is
    moved to the front before the cap so it is never dropped.

    When ``topics`` (the article's topic ids) is given, themes whose topics
    don't overlap the article's are only LOGGED, not dropped — the AI
    ``robotics`` series would otherwise break while the model learns that a
    robotics theme implies the robotics topic. Clearing themes for
    out-of-scope (``topics == []``) articles is the caller's job.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        cleaned = raw.strip().strip("[]").strip()
        tokens = re.split(r"[,\s]+", cleaned) if cleaned else []
    else:
        try:
            tokens = list(raw)
        except TypeError:
            return []

    seen: List[str] = []
    for token in tokens:
        if token is None:
            continue
        tid = str(token).strip().strip("\"'").lower()
        if tid and tid in THEME_IDS and tid not in seen:
            seen.append(tid)

    if FRONTIER_THEME in seen:
        seen.remove(FRONTIER_THEME)
        seen.insert(0, FRONTIER_THEME)
    seen = seen[:5]

    if topics is not None:
        topic_set = set(topics)
        off_topic = [
            tid for tid in seen
            if not topic_set.intersection(THEME_TOPICS.get(tid, []))
        ]
        if off_topic:
            logger.info(
                f"Off-topic themes kept (log-only): {off_topic} "
                f"for topics {sorted(topic_set)}"
            )
    return seen
