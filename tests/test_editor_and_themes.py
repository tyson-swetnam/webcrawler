"""Tests for editorial pick validation and theme helpers."""

import asyncio

import crawler.ai.editor as editor_mod
from crawler.ai.claude_cli import ClaudeQuotaExhausted
from crawler.ai.editor import EditorialCurator
from crawler.ai.themes import THEME_IDS, validate_themes


def test_validate_picks_filters_unknown_ids_and_reranks():
    curator = EditorialCurator()
    output = {
        "picks": [
            {"rank": 2, "article_id": 20, "editorial_note": "b", "impact_category": "Major Funding"},
            {"rank": 1, "article_id": 10, "editorial_note": "a", "impact_category": "Policy Impact"},
            {"rank": 3, "article_id": 999, "editorial_note": "ghost", "impact_category": "Major Funding"},
            {"rank": 4, "article_id": 10, "editorial_note": "dup", "impact_category": "Major Funding"},
        ]
    }
    picks = curator._validate_picks(output, valid_ids={10, 20, 30}, max_picks=10)
    assert [p["article_id"] for p in picks] == [10, 20]
    assert [p["rank"] for p in picks] == [1, 2]


def test_validate_picks_caps_and_defaults_category():
    curator = EditorialCurator()
    output = {
        "picks": [
            {"rank": i, "article_id": i, "editorial_note": "", "impact_category": "Bogus Category"}
            for i in range(1, 6)
        ]
    }
    picks = curator._validate_picks(output, valid_ids=set(range(1, 6)), max_picks=3)
    assert len(picks) == 3
    assert all(p["impact_category"] == "Scientific Breakthrough" for p in picks)


def test_validate_themes_accepts_list_and_string():
    known = next(iter(THEME_IDS))
    assert validate_themes([known, "nonsense"]) == [known]
    assert validate_themes(f"{known}, nonsense") == [known]
    assert validate_themes(None) == []
    assert validate_themes([]) == []


def test_validate_themes_caps_at_five():
    ids = list(THEME_IDS)[:7]
    assert len(validate_themes(ids)) <= 5


def test_validate_themes_dedupes_and_lowercases():
    assert validate_themes(["NLP_LLMS", "nlp_llms", " 'general_ai' "]) == ["nlp_llms", "general_ai"]


def test_validate_themes_with_topics_is_log_only():
    # Off-topic themes are logged, not dropped (for now)
    assert validate_themes(["robotics", "nlp_llms"], ["ai"]) == ["robotics", "nlp_llms"]
    assert validate_themes(["quantum_sensing"], ["robotics"]) == ["quantum_sensing"]


def _candidates(n):
    return [
        {"article_id": i, "title": f"T{i}", "consensus_summary": "s",
         "article_metadata": {"impact_scores": {"scientific": 5, "financial": 5, "partnership": 5}}}
        for i in range(1, n + 1)
    ]


def test_curate_top_news_labels_calls_as_editorial(monkeypatch):
    seen = {}

    async def fake_run(prompt, schema, **kwargs):
        seen.update(kwargs)
        return {"picks": [{"rank": 1, "article_id": 2, "editorial_note": "n",
                           "impact_category": "Major Funding"}]}

    monkeypatch.setattr(editor_mod, "run_structured_prompt", fake_run)
    picks = asyncio.run(EditorialCurator().curate_top_news(_candidates(4)))
    assert seen.get("call_type") == "editorial"
    assert [p["article_id"] for p in picks] == [2]


def test_curate_top_news_quota_returns_empty(monkeypatch):
    async def fake_run(prompt, schema, **kwargs):
        raise ClaudeQuotaExhausted("window exhausted")

    monkeypatch.setattr(editor_mod, "run_structured_prompt", fake_run)
    assert asyncio.run(EditorialCurator().curate_top_news(_candidates(4))) == []


def test_pipeline_curate_top_news_never_raises_and_persists(monkeypatch):
    import crawler.__main__ as main_mod

    async def boom(self, candidates, max_picks=10):
        raise FileNotFoundError("claude")

    monkeypatch.setattr(EditorialCurator, "curate_top_news", boom)
    assert asyncio.run(main_mod._curate_top_news("pre-analysis", _candidates(4))) == []

    picks = [{"rank": 1, "article_id": 1, "editorial_note": "n", "impact_category": "Major Funding"}]
    saved = []

    async def ok(self, candidates, max_picks=10):
        return picks

    monkeypatch.setattr(EditorialCurator, "curate_top_news", ok)
    monkeypatch.setattr(main_mod, "_save_top_news_snapshot", lambda p, c: saved.append((p, c)))
    assert asyncio.run(main_mod._curate_top_news("pre-analysis", _candidates(4))) == picks
    assert saved and saved[0][0] == picks
