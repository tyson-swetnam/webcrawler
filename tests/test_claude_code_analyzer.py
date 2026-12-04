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
        "is_ai_related": True,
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
