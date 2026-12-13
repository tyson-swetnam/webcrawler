"""Tests for the subscription-backed batch analyzer."""

import asyncio

import pytest

import crawler.ai.claude_code_analyzer as cca
from crawler.ai.claude_cli import ClaudeCLIError, ClaudeQuotaExhausted


def _articles(n):
    return [
        {"article_id": i, "title": f"Article {i}", "content": "AI " * 50, "url": f"https://u.edu/{i}"}
        for i in range(1, n + 1)
    ]


def _result(article_id, **overrides):
    base = {
        "article_id": article_id,
        "topics": ["ai"],
        "confidence": 0.9,
        "summary": f"Summary {article_id}",
        "key_points": ["a", "b"],
        "relevance_score": 7,
        "themes": [],
        "impact_scores": {"scientific": 5, "financial": 2, "partnership": 3},
    }
    base.update(overrides)
    return base


@pytest.fixture
def analyzer(monkeypatch):
    monkeypatch.setattr(cca, "preflight", lambda: (True, "ok"))
    return cca.ClaudeCodeAnalyzer()


def test_batches_and_reconciles(analyzer, monkeypatch):
    calls = []

    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        if on_attempt:
            on_attempt()
        ids = [int(line.split(":")[1]) for line in prompt.splitlines() if line.startswith("ARTICLE_ID:")]
        calls.append(ids)
        return {"results": [_result(i) for i in ids]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    monkeypatch.setattr(cca.settings, "ai_articles_per_prompt", 10)

    articles = _articles(25)
    results = asyncio.run(analyzer.batch_analyze(articles))

    assert len(calls) == 3  # 10 + 10 + 5
    assert len(results) == 25
    assert all(r is not None for r in results)
    # Results aligned with the input order
    assert [r["article_id"] for r in results] == [a["article_id"] for a in articles]
    assert results[0]["consensus"]["summary"] == "Summary 1"
    assert results[0]["consensus"]["providers_count"] == 1
    assert results[0]["openai"] is None


def test_missing_ids_stay_unanalyzed(analyzer, monkeypatch):
    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        if on_attempt:
            on_attempt()
        ids = [int(line.split(":")[1]) for line in prompt.splitlines() if line.startswith("ARTICLE_ID:")]
        # Model "forgets" the last article of every chunk
        return {"results": [_result(i) for i in ids[:-1]]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    monkeypatch.setattr(cca.settings, "ai_articles_per_prompt", 5)

    results = asyncio.run(analyzer.batch_analyze(_articles(5)))
    assert results[:4] == results[:4]
    assert all(r is not None for r in results[:4])
    assert results[4] is None  # stays resumable


def test_quota_exhaustion_returns_partial(analyzer, monkeypatch):
    call_count = {"n": 0}

    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        if on_attempt:
            on_attempt()
        call_count["n"] += 1
        if call_count["n"] > 1:
            raise ClaudeQuotaExhausted("hit your session limit")
        ids = [int(line.split(":")[1]) for line in prompt.splitlines() if line.startswith("ARTICLE_ID:")]
        return {"results": [_result(i) for i in ids]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    monkeypatch.setattr(cca.settings, "ai_articles_per_prompt", 5)

    results = asyncio.run(analyzer.batch_analyze(_articles(15), max_concurrent=1))
    analyzed = [r for r in results if r is not None]
    assert len(analyzed) == 5
    assert analyzer._quota_exhausted is True


def test_chunk_failure_isolated(analyzer, monkeypatch):
    call_count = {"n": 0}

    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        if on_attempt:
            on_attempt()
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise ClaudeCLIError("boom")
        ids = [int(line.split(":")[1]) for line in prompt.splitlines() if line.startswith("ARTICLE_ID:")]
        return {"results": [_result(i) for i in ids]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    monkeypatch.setattr(cca.settings, "ai_articles_per_prompt", 5)

    results = asyncio.run(analyzer.batch_analyze(_articles(10), max_concurrent=1))
    assert [r is None for r in results[:5]] == [True] * 5
    assert all(r is not None for r in results[5:])


def test_message_budget_cap(analyzer, monkeypatch):
    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        if on_attempt:
            on_attempt()
        ids = [int(line.split(":")[1]) for line in prompt.splitlines() if line.startswith("ARTICLE_ID:")]
        return {"results": [_result(i) for i in ids]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    monkeypatch.setattr(cca.settings, "ai_articles_per_prompt", 5)
    monkeypatch.setattr(cca.settings, "ai_message_budget", 2)

    results = asyncio.run(analyzer.batch_analyze(_articles(20), max_concurrent=1))
    analyzed = [r for r in results if r is not None]
    assert len(analyzed) == 10  # 2 chunks of 5, budget stops the rest


def test_theme_validation_filters_unknown_ids(analyzer, monkeypatch):
    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        if on_attempt:
            on_attempt()
        return {"results": [_result(1, themes=["not_a_real_theme", "general_ai"])]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    results = asyncio.run(analyzer.batch_analyze(_articles(1)))
    themes = results[0]["claude"]["themes"]
    assert "not_a_real_theme" not in themes


def _run_one(analyzer, monkeypatch, **overrides):
    """Analyze a single article whose model result carries ``overrides``."""
    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        if on_attempt:
            on_attempt()
        return {"results": [_result(1, **overrides)]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    return asyncio.run(analyzer.batch_analyze(_articles(1)))[0]


@pytest.mark.parametrize(
    "topics,expected_topics,expected_ai",
    [
        (["ai"], ["ai"], True),
        (["quantum"], ["quantum"], False),
        (["robotics", "ai"], ["robotics", "ai"], True),
        (["quantum", "robotics"], ["quantum", "robotics"], False),
        (["AI", "ai", "bogus"], ["ai"], True),
    ],
)
def test_is_ai_related_is_derived_from_topics(analyzer, monkeypatch, topics, expected_topics, expected_ai):
    result = _run_one(analyzer, monkeypatch, topics=topics, is_ai_related=not expected_ai)
    consensus = result["consensus"]
    assert consensus["topics"] == expected_topics
    assert consensus["is_ai_related"] is expected_ai
    assert result["claude"]["topics"] == expected_topics
    assert result["claude"]["is_ai_related"] is expected_ai
    # Every pre-topics consensus key is still present
    assert {"summary", "is_ai_related", "confidence", "relevance_score", "providers_count"} <= set(consensus)


@pytest.mark.parametrize("topics", [[], None, "garbage", ["nonsense"]])
def test_out_of_scope_clears_key_points_and_themes(analyzer, monkeypatch, topics):
    result = _run_one(
        analyzer, monkeypatch,
        topics=topics, themes=["quantum_computing", "general_ai"], key_points=["x", "y"],
    )
    assert result["consensus"]["topics"] == []
    assert result["consensus"]["is_ai_related"] is False
    assert result["claude"]["themes"] == []
    assert result["claude"]["key_points"] == []
    # Summary and impact scores are kept as before
    assert result["consensus"]["summary"] == "Summary 1"
    assert result["claude"]["impact_scores"] == {"scientific": 5.0, "financial": 2.0, "partnership": 3.0}


def test_missing_topics_key_is_out_of_scope(analyzer, monkeypatch):
    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        item = _result(1)
        del item["topics"]
        return {"results": [item]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    result = asyncio.run(analyzer.batch_analyze(_articles(1)))[0]
    assert result["consensus"]["topics"] == []
    assert result["consensus"]["is_ai_related"] is False


def test_frontier_theme_survives_the_five_theme_cap(analyzer, monkeypatch):
    themes = ["nlp_llms", "generative_ai", "ai_ethics", "ai_policy", "ai_funding", "frontier_ai"]
    result = _run_one(analyzer, monkeypatch, themes=themes)
    assert result["claude"]["themes"][0] == "frontier_ai"
    assert len(result["claude"]["themes"]) == 5


def test_off_topic_theme_is_kept_and_logged(analyzer, monkeypatch, caplog):
    caplog.set_level("INFO", logger="crawler.ai.themes")
    result = _run_one(analyzer, monkeypatch, topics=["ai"], themes=["robotics", "nlp_llms"])
    assert result["claude"]["themes"] == ["robotics", "nlp_llms"]
    assert "Off-topic themes kept" in caplog.text


def test_null_scores_fall_back_to_defaults(analyzer, monkeypatch):
    result = _run_one(
        analyzer, monkeypatch,
        relevance_score=None, confidence=None,
        impact_scores={"scientific": None, "financial": 4},
    )
    assert result["consensus"]["relevance_score"] == 5.0
    assert result["consensus"]["confidence"] == 0.5
    assert result["claude"]["impact_scores"] == {"scientific": 1.0, "financial": 4.0, "partnership": 1.0}


def test_schema_asks_for_topics_not_is_ai_related():
    from crawler.ai.topics import TOPIC_IDS

    item = cca.ANALYSIS_SCHEMA["properties"]["results"]["items"]
    assert item["required"] == ["article_id", "topics", "confidence", "summary", "relevance_score"]
    assert "is_ai_related" not in item["properties"]
    topics = item["properties"]["topics"]
    assert topics["type"] == "array"
    assert topics["maxItems"] == 3
    assert topics["items"]["enum"] == list(TOPIC_IDS) == ["ai", "quantum", "robotics"]
    assert "uniqueItems" not in topics
    for optional in ("key_points", "themes", "impact_scores"):
        assert optional in item["properties"]


def test_prompt_covers_topics_examples_and_theme_rules(analyzer):
    prompt = analyzer._build_prompt(_articles(1))
    assert "university research-news aggregator covering AI, quantum technology and robotics" in prompt
    # Topic definitions with their exclusions
    for tid in ("ai", "quantum", "robotics"):
        assert f"- {tid} (" in prompt
    assert "quantum dots" in prompt
    assert "condensed-matter" in prompt
    assert "cameras" in prompt
    assert "non-robotic prosthetics" in prompt
    assert "joint infections" in prompt
    # Two worked examples
    assert '["robotics","ai"]' in prompt
    assert '["quantum","ai"]' in prompt
    assert "within its topic(s)" in prompt
    assert "frontier_ai" in prompt and "AGI/ASI" in prompt
    assert "routine applications of LLMs" in prompt
    assert "robotics theme implies the robotics topic" in prompt
    assert "out of scope" in prompt
    assert "is_ai_related" not in prompt
    # Grouped taxonomy
    for heading in ("AI:", "Quantum:", "Robotics:", "Cross-topic (any topic):"):
        assert f"\n{heading}\n" in prompt
    # No unformatted f-string placeholders left behind
    assert "{TOPICS_PROMPT_BLOCK}" not in prompt and "{THEMES_PROMPT_BLOCK}" not in prompt


def test_message_budget_cap_counts_every_attempt(analyzer, monkeypatch):
    """A retried chunk costs two messages, so the budget stops sooner."""
    calls = {"n": 0}

    async def fake_run(prompt, schema, on_attempt=None, **kwargs):
        assert kwargs.get("call_type") == "analysis"
        # Each logical call makes two CLI attempts (first one retried)
        on_attempt()
        on_attempt()
        calls["n"] += 1
        ids = [int(line.split(":")[1]) for line in prompt.splitlines() if line.startswith("ARTICLE_ID:")]
        return {"results": [_result(i) for i in ids]}

    monkeypatch.setattr(cca, "run_structured_prompt", fake_run)
    monkeypatch.setattr(cca.settings, "ai_articles_per_prompt", 5)
    monkeypatch.setattr(cca.settings, "ai_message_budget", 4)

    results = asyncio.run(analyzer.batch_analyze(_articles(20), max_concurrent=1))
    assert calls["n"] == 2
    assert analyzer.messages_used == 4
    assert len([r for r in results if r is not None]) == 10


def test_messages_used_counts_cli_retries(analyzer, monkeypatch):
    """The real run_structured_prompt retries once; both attempts count."""
    import crawler.ai.claude_cli as cli

    envelopes = [
        {"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 3},
        {"type": "result", "subtype": "success", "is_error": False,
         "structured_output": {"results": [_result(1)]}},
    ]

    async def fake_invoke(prompt, args, timeout, call_type="analysis"):
        return envelopes.pop(0)

    monkeypatch.setattr(cli, "_invoke", fake_invoke)
    monkeypatch.setattr(cca, "run_structured_prompt", cli.run_structured_prompt)

    results = asyncio.run(analyzer.batch_analyze(_articles(1)))
    assert results[0] is not None
    assert analyzer.messages_used == 2


# --- crawler.__main__ helpers: pending order + Top News resilience ---------


def test_pending_query_orders_freshest_first():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Query

    from crawler.__main__ import _pending_query

    class _Db:
        def query(self, *entities):
            return Query(entities)

    sql = str(
        _pending_query(_Db(), include_old_scrapes=True)
        .statement.compile(dialect=postgresql.dialect())
    )
    assert "ORDER BY articles.published_date DESC NULLS LAST, articles.first_scraped DESC" in sql


def _curate_returning(picks):
    calls = []

    async def curate(phase):
        calls.append(phase)
        return picks

    return curate, calls


FIRST = [{"rank": 1, "article_id": 1, "editorial_note": "a", "impact_category": "Major Funding"}]
SECOND = [{"rank": 1, "article_id": 2, "editorial_note": "b", "impact_category": "Policy Impact"}]


def test_refresh_top_news_recurates_when_new_ai_articles():
    from crawler.__main__ import _refresh_top_news

    curate, calls = _curate_returning(SECOND)
    picks, source = asyncio.run(_refresh_top_news(FIRST, 3, False, curate))
    assert calls == ["post-analysis"]
    assert picks == SECOND and source == "post_analysis"


def test_refresh_top_news_keeps_first_picks_when_second_fails():
    from crawler.__main__ import _refresh_top_news

    curate, calls = _curate_returning([])
    picks, source = asyncio.run(_refresh_top_news(FIRST, 3, False, curate))
    assert calls == ["post-analysis"]
    assert picks == FIRST and source == "pre_analysis"


def test_refresh_top_news_skips_without_new_articles_or_quota():
    from crawler.__main__ import _refresh_top_news

    curate, calls = _curate_returning(SECOND)
    assert asyncio.run(_refresh_top_news(FIRST, 0, False, curate)) == (FIRST, "pre_analysis")
    assert asyncio.run(_refresh_top_news(FIRST, 5, True, curate)) == (FIRST, "pre_analysis")
    assert asyncio.run(_refresh_top_news([], 0, False, curate)) == ([], "none")
    assert calls == []


def test_refresh_top_news_fills_in_when_first_pass_failed():
    from crawler.__main__ import _refresh_top_news

    curate, calls = _curate_returning(SECOND)
    picks, source = asyncio.run(_refresh_top_news([], 2, False, curate))
    assert picks == SECOND and source == "post_analysis"


def test_cancel_pending_reaps_unawaited_pre_curation_task():
    from crawler.__main__ import _cancel_pending

    async def scenario():
        started = asyncio.Event()
        cancelled = []

        async def slow_curation():
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        task = asyncio.create_task(slow_curation())
        await started.wait()
        await _cancel_pending(task)
        assert task.cancelled() and cancelled == [True]

        # No-ops: nothing scheduled, or already finished
        await _cancel_pending(None)
        done = asyncio.create_task(asyncio.sleep(0))
        await done
        await _cancel_pending(done)

    asyncio.run(scenario())
