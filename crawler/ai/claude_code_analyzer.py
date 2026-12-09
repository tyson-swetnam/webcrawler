"""
Claude-only article analyzer backed by the user's Claude Max subscription.

Replaces the old MultiAIAnalyzer (Claude Sonnet + Claude Haiku + OpenAI,
3 paid API calls per article). This analyzer batches many articles into a
single Claude Code CLI headless invocation with a strict JSON schema, so a
run of N articles costs ceil(N / ai_articles_per_prompt) subscription
messages instead of 3N API calls.

Result dicts keep the exact shape the storage loops in crawler/__main__.py
already unpack, so the ai_analyses table and downstream HTML/parquet
exports are unchanged (openai_*/gemini_* columns simply stay NULL).

The model labels each article with multi-label coverage ``topics`` (ai /
quantum / robotics, ``[]`` = out of scope); the consensus dict carries
``topics`` plus ``is_ai_related``, which is derived as ``'ai' in topics``.
"""

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from crawler.ai.claude_cli import (
    ClaudeCLIError,
    ClaudeQuotaExhausted,
    preflight,
    run_structured_prompt,
)
from crawler.ai.themes import THEMES_PROMPT_BLOCK, validate_themes
from crawler.ai.topics import TOPIC_IDS, TOPICS_PROMPT_BLOCK, validate_topics
from crawler.config.settings import settings

logger = logging.getLogger(__name__)


ANALYSIS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["results"],
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "article_id",
                    "topics",
                    "confidence",
                    "summary",
                    "relevance_score",
                ],
                "properties": {
                    "article_id": {"type": "integer"},
                    # Multi-label coverage topics; [] = out of scope.
                    # is_ai_related is derived ('ai' in topics), not asked.
                    # No uniqueItems: structured-output support is uncertain,
                    # and validate_topics dedupes anyway.
                    "topics": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(TOPIC_IDS)},
                        "maxItems": 3,
                    },
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "summary": {"type": "string"},
                    "key_points": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 5,
                    },
                    "relevance_score": {"type": "number", "minimum": 1, "maximum": 10},
                    "themes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 5,
                    },
                    "impact_scores": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "scientific": {"type": "number"},
                            "financial": {"type": "number"},
                            "partnership": {"type": "number"},
                        },
                    },
                },
            },
        }
    },
}


class ClaudeCodeAnalyzer:
    """Batch article analysis via Claude Code CLI (subscription auth)."""

    def __init__(self):
        ok, message = preflight()
        if not ok:
            raise RuntimeError(f"Claude Code analyzer unavailable: {message}")
        self.messages_used = 0
        self._quota_exhausted = False
        logger.info(
            "Initialized ClaudeCodeAnalyzer "
            f"(model={settings.claude_code_model}, "
            f"articles/prompt={settings.ai_articles_per_prompt}, "
            f"message budget={settings.ai_message_budget})"
        )

    async def batch_analyze(
        self, articles: List[Dict[str, Any]], max_concurrent: int = 2
    ) -> List[Optional[Dict[str, Any]]]:
        """Analyze articles in chunked prompts.

        Returns a list aligned with the input: one result dict per article,
        or None for articles that could not be analyzed (chunk failure or
        quota exhaustion). Callers must leave last_analyzed NULL for None
        entries so the next run picks them up again.
        """
        if not articles:
            return []

        chunk_size = settings.ai_articles_per_prompt
        chunks = [articles[i:i + chunk_size] for i in range(0, len(articles), chunk_size)]
        semaphore = asyncio.Semaphore(max(1, min(max_concurrent, 2)))

        async def analyze_chunk(chunk: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
            async with semaphore:
                if self._quota_exhausted:
                    return {}
                if self.messages_used >= settings.ai_message_budget:
                    logger.warning(
                        f"AI message budget ({settings.ai_message_budget}) reached; "
                        f"skipping remaining chunks (resumable next run)"
                    )
                    return {}
                start = datetime.utcnow()
                try:
                    output = await run_structured_prompt(
                        self._build_prompt(chunk),
                        ANALYSIS_SCHEMA,
                        call_type="analysis",
                        on_attempt=self._count_message,
                    )
                except ClaudeQuotaExhausted as e:
                    self._quota_exhausted = True
                    logger.warning(f"{e} — remaining articles stay unanalyzed until next run")
                    return {}
                except ClaudeCLIError as e:
                    logger.error(f"Chunk of {len(chunk)} articles failed: {e}")
                    return {}
                elapsed_ms = int((datetime.utcnow() - start).total_seconds() * 1000)
                return self._reconcile(chunk, output, elapsed_ms)

        chunk_results = await asyncio.gather(*(analyze_chunk(c) for c in chunks))

        by_id: Dict[int, Dict[str, Any]] = {}
        for result_map in chunk_results:
            by_id.update(result_map)

        results = [by_id.get(a.get("article_id")) for a in articles]
        analyzed = sum(1 for r in results if r)
        logger.info(
            f"ClaudeCodeAnalyzer: {analyzed}/{len(articles)} articles analyzed "
            f"in {self.messages_used} subscription message(s)"
        )
        return results

    def _count_message(self) -> None:
        """Count one CLI invocation (retries included) against the budget."""
        self.messages_used += 1

    def _build_prompt(self, chunk: List[Dict[str, Any]]) -> str:
        blocks = []
        for article in chunk:
            content = (article.get("content") or "")[: settings.ai_max_content_chars]
            blocks.append(
                f"ARTICLE_ID: {article.get('article_id')}\n"
                f"TITLE: {article.get('title', 'Untitled')}\n"
                f"URL: {article.get('url', '')}\n"
                f"CONTENT: {content}"
            )
        articles_block = "\n\n---\n\n".join(blocks)

        return f"""You are an analyst for a university research-news aggregator covering AI, quantum technology and robotics. Analyze EVERY article below and return one result per article via the structured output schema. Do not use any tools; answer from the provided text only.

Topics (multi-label: list every topic the article is substantively about, most central first; use [] if none applies, which means the article is out of scope):
{TOPICS_PROMPT_BLOCK}
Examples: a learned (machine-learning) robot controller -> ["robotics","ai"]; machine-learning-designed qubits -> ["quantum","ai"].

For each article provide:
- article_id: echoed exactly from the input
- topics: as defined above
- confidence: 0.0-1.0, your confidence in the topics judgment
- summary: a concise 2-3 sentence summary of the main findings
- key_points: 3-5 key points or innovations (omit if topics is [])
- relevance_score: 1-10, how significant this is as news within its topic(s) (10 = major breakthrough)
- themes: 1-5 ids from the fixed taxonomy below, chosen from the groups for the article's topics or Cross-topic (best matches only; use a topic's general theme only if nothing else fits; empty if topics is [])
- impact_scores: each 1-10 — scientific (significance of the innovation), financial (billions=9-10, hundreds of millions=7-8, tens of millions=5-6, smaller/none=1-4), partnership (significance of academia/government/industry partnerships)

Theme rules:
- Tag frontier_ai for AGI/ASI and superintelligence, capabilities and scaling of frontier models, alignment and control of advanced AI, catastrophic or existential risk, and governance of frontier AI. Do NOT tag it for routine applications of LLMs. For alignment of advanced AI tag both frontier_ai and ai_safety.
- Using a robotics theme implies the robotics topic, and using a quantum theme implies the quantum topic: include that topic in topics.

Theme taxonomy (use these exact ids):
{THEMES_PROMPT_BLOCK}

Articles ({len(chunk)} total — return exactly one result for each ARTICLE_ID):

{articles_block}"""

    def _reconcile(
        self,
        chunk: List[Dict[str, Any]],
        output: Any,
        elapsed_ms: int,
    ) -> Dict[int, Dict[str, Any]]:
        """Match model results back to input articles by article_id."""
        raw_results = output.get("results", []) if isinstance(output, dict) else output
        expected_ids = {a.get("article_id") for a in chunk}

        reconciled: Dict[int, Dict[str, Any]] = {}
        per_article_ms = max(1, elapsed_ms // max(1, len(chunk)))

        for item in raw_results or []:
            if not isinstance(item, dict):
                continue
            article_id = item.get("article_id")
            if article_id not in expected_ids or article_id in reconciled:
                continue

            topics = validate_topics(item.get("topics")) or []
            in_scope = bool(topics)
            is_ai_related = "ai" in topics
            # Out-of-scope rows keep summary + impact scores as before but
            # drop key points and themes (nothing on the site shows them).
            themes = validate_themes(item.get("themes"), topics) if in_scope else []
            key_points = (
                [str(p) for p in (item.get("key_points") or [])][:5] if in_scope else []
            )
            raw_scores = item.get("impact_scores") or {}
            impact_scores = {
                "scientific": _score(raw_scores.get("scientific"), 1.0),
                "financial": _score(raw_scores.get("financial"), 1.0),
                "partnership": _score(raw_scores.get("partnership"), 1.0),
            }
            relevance_score = _score(item.get("relevance_score"), 5.0)
            summary = (item.get("summary") or "").strip()
            claude_payload = {
                "summary": summary,
                "key_points": key_points,
                "relevance_score": relevance_score,
                "topics": list(topics),
                "is_ai_related": is_ai_related,
                "themes": themes,
                "impact_scores": impact_scores,
                "model": settings.claude_code_model,
            }
            reconciled[article_id] = {
                "article_id": article_id,
                "claude": claude_payload,
                "openai": None,
                "haiku": None,
                "consensus": {
                    "summary": summary,
                    "topics": list(topics),
                    "is_ai_related": is_ai_related,
                    "confidence": max(0.0, min(1.0, _score(item.get("confidence"), 0.5))),
                    "relevance_score": relevance_score,
                    "providers_count": 1,
                },
                "processing_time_ms": per_article_ms,
            }

        missing = expected_ids - set(reconciled)
        if missing:
            logger.warning(
                f"Model response missing {len(missing)} article(s) "
                f"({sorted(missing)[:5]}...) — they stay unanalyzed for next run"
            )
        return reconciled


def _score(value: Any, default: float) -> float:
    """Coerce a model-provided number to float; None/garbage -> default."""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
