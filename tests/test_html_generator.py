"""Tests for topic (field) rendering in crawler.utils.html_generator.

No database: article dicts are built directly and fed to the renderers, and
``_fetch_articles_for_date`` gets a stub session. Every generator writes into
``tmp_path`` so the repo's docs/ is never touched.
"""

import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from crawler.utils.html_generator import (
    ARTICLE_BLOCK_RE,
    THEME_LABELS,
    HTMLReportGenerator,
    fields_and_frontier,
    normalize_fields,
)

DAY = datetime(2026, 12, 1, 9, 0, 0)


def _article(aid, title, fields, themes=(), university="Stanford University", **extra):
    a = {
        "article_id": aid,
        "url": f"https://news.example.edu/{aid}",
        "title": title,
        "university": university,
        "timestamp": DAY,
        "published_date": DAY,
        "summary": f"Summary of {title} with enough words to index.",
        "topics": ["First key point", "Second key point"],  # KEY POINTS
        "category": None,
        "article_metadata": {"themes": list(themes), "topics": list(fields)},
        "fields": list(fields),
        "themes": list(themes),
        "frontier": "frontier_ai" in themes,
    }
    a.update(extra)
    return a


@pytest.fixture
def gen(tmp_path):
    return HTMLReportGenerator(
        output_dir=str(tmp_path / "out"), github_pages_dir=str(tmp_path / "docs")
    )


def _rows(html):
    return re.findall(r'<div class="article-row[^"]*"[^>]*>', html)


# ── Field bar ────────────────────────────────────────────────────────────


def test_field_bar_hidden_with_one_field(gen):
    arts = [_article(1, "LLM result", ["ai"], ["nlp_llms"]),
            _article(2, "Vision result", ["ai"], ["computer_vision"])]
    html = gen._render_main_page(arts, DAY, is_archive_page=True)

    assert 'class="field-bar"' not in html
    assert '<button class="field-btn' not in html
    # Rows still carry the topic attribute, but AI-only pages show no AI badge
    assert all('data-field="ai"' in r for r in _rows(html))
    assert 'class="field-badge field-badge-ai"' not in html


def test_field_bar_shown_with_two_fields(gen):
    arts = [_article(1, "LLM result", ["ai"]),
            _article(2, "Qubit result", ["quantum"], ["quantum_computing"]),
            _article(3, "Robot learning", ["ai", "robotics"], ["embodied_ai"])]
    html = gen._render_main_page(arts, DAY, is_archive_page=True)

    assert 'class="field-bar"' in html
    bar = re.search(r'<div class="field-bar".*?</div>', html, re.DOTALL).group(0)
    for f, n in (("all", 3), ("ai", 2), ("quantum", 1), ("robotics", 1)):
        btn = re.search(rf'<button[^>]*data-field-filter="{f}"[^>]*>.*?</button>', bar).group(0)
        assert f"({n})" in btn
    # Bar sits above the institution tabs
    assert html.index('class="field-bar"') < html.index('class="tab-bar"')


def test_field_bar_disables_empty_field(gen):
    arts = [_article(1, "LLM", ["ai"]), _article(2, "Qubit", ["quantum"])]
    html = gen._render_main_page(arts, DAY, is_archive_page=True)
    robo = re.search(r'<button[^>]*data-field-filter="robotics"[^>]*>', html).group(0)
    assert "disabled" in robo


# ── Rows and badges ──────────────────────────────────────────────────────


def test_rows_carry_data_field_and_badges(gen):
    arts = [_article(1, "LLM", ["ai"]),
            _article(2, "Qubit", ["quantum"]),
            _article(3, "Robot learning", ["robotics", "ai"])]
    html = gen._render_main_page(arts, DAY, is_archive_page=True)
    rows = {re.search(r'data-title="([^"]*)"', r).group(1): r for r in _rows(html)}

    assert 'data-field="ai"' in rows["LLM"]
    assert 'data-field="quantum"' in rows["Qubit"]
    # Canonical TOPIC_IDS order regardless of stored order
    assert 'data-field="ai robotics"' in rows["Robot learning"]

    assert '<span class="field-badge field-badge-quantum">Quantum</span>' in html
    assert '<span class="field-badge field-badge-robotics">Robotics</span>' in html
    # Mixed page → AI badge rendered (CSS hides it under 640px)
    assert '<span class="field-badge field-badge-ai">AI</span>' in html
    # Every row has a badges span so the grid columns line up
    assert html.count('<span class="field-badges">') == 3


def test_frontier_badge_and_attribute(gen):
    arts = [_article(1, "AGI scaling", ["ai"], ["frontier_ai", "ai_safety"]),
            _article(2, "Plain LLM", ["ai"], ["nlp_llms"])]
    html = gen._render_main_page(arts, DAY, is_archive_page=True)
    rows = {re.search(r'data-title="([^"]*)"', r).group(1): r for r in _rows(html)}

    assert 'data-frontier="1"' in rows["AGI scaling"]
    assert "data-frontier" not in rows["Plain LLM"]
    assert html.count('class="frontier-badge"') == 1


def test_badges_stay_outside_article_detail(gen):
    """Contract: no nested <div> inside .article-detail — the stub regex
    stops at the first </div></div>. Every row must be captured whole."""
    arts = [_article(i, f"Story {i}", f, t) for i, (f, t) in enumerate([
        (["ai"], ["frontier_ai"]), (["quantum"], []), (["ai", "robotics"], ["embodied_ai"]),
    ], start=1)]
    html = gen._render_main_page(arts, DAY, is_archive_page=True)

    blocks = list(ARTICLE_BLOCK_RE.finditer(html))
    assert len(blocks) == len(arts)
    for m in blocks:
        detail = m.group(5)
        assert "Read full article" in detail  # not truncated
        assert "field-badge" not in detail and "frontier-badge" not in detail
        # Children of the detail panel are flat (no div inside a div)
        assert not re.search(r'<div[^>]*>[^<]*(?:<(?!/div)[^>]*>[^<]*)*<div', detail)


# ── Search stubs ─────────────────────────────────────────────────────────


def _stubs(gen, tmp_path, page_html, date="2026-12-01"):
    archive = Path(gen.github_pages_dir) / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / f"{date}.html").write_text(page_html, encoding="utf-8")
    staging = tmp_path / "stubs"
    count, top = gen.generate_search_stubs(str(staging))
    by_title = {}
    for f in staging.glob("*.html"):
        text = f.read_text(encoding="utf-8")
        title = re.search(r'<h1 data-pagefind-meta="title">([^<]*)</h1>', text).group(1)
        by_title[title] = text
    return count, top, by_title


def _facet(stub, name):
    return re.findall(rf'<span data-pagefind-filter="{name}">([^<]*)</span>', stub)


def test_search_stubs_topic_and_theme_facets(gen, tmp_path):
    arts = [_article(1, "Qubit", ["quantum"], ["quantum_computing"]),
            _article(2, "Robot learning", ["ai", "robotics"], ["embodied_ai", "robotics"])]
    html = gen._render_main_page(arts, DAY, is_archive_page=True)
    count, top, stubs = _stubs(gen, tmp_path, html)

    assert count == 2
    assert _facet(stubs["Qubit"], "topic") == ["Quantum"]
    assert _facet(stubs["Qubit"], "theme") == ["Quantum Computing Hardware & Error Correction".replace("&", "&amp;")]
    assert _facet(stubs["Robot learning"], "topic") == ["AI", "Robotics"]
    assert len(_facet(stubs["Robot learning"], "theme")) == 2
    # Popular pills are theme labels, never topic labels
    assert {name for name, _ in top} >= {"Embodied AI & Robot Learning"}
    assert "Summary of Qubit" in stubs["Qubit"]


def test_search_stubs_legacy_page_defaults_to_ai(gen, tmp_path):
    arts = [_article(1, "Old LLM story", ["ai"], ["nlp_llms"]),
            _article(2, "Old vision story", ["ai"], [])]
    html = gen._render_main_page(arts, DAY, is_archive_page=True)
    legacy = re.sub(r' data-field="[^"]*"', "", html)
    legacy = re.sub(r'<span class="field-badges">.*?</span>(?=<span class="univ-label">)', "", legacy)
    assert "data-field=" not in legacy

    count, _, stubs = _stubs(gen, tmp_path, legacy)
    assert count == 2
    for stub in stubs.values():
        assert _facet(stub, "topic") == ["AI"]
    assert _facet(stubs["Old LLM story"], "theme") == ["NLP & LLMs".replace("&", "&amp;")]
    assert _facet(stubs["Old vision story"], "theme") == []


# ── Top News snapshot ────────────────────────────────────────────────────


def test_snapshot_without_fields_defaults_to_ai(gen):
    snapshot = {"generated_at": "2026-11-30T08:00:00", "picks": [
        {"rank": 1, "article_id": 9, "title": "Old pick", "url": "https://x.edu/9",
         "university": "MIT", "editorial_note": "Matters.", "impact_category": "Major Funding"},
    ]}
    html, n = gen._render_top_news_from_snapshot(snapshot)
    assert n == 1
    assert 'class="top-article" data-field="ai"' in html
    assert "data-frontier" not in html and "frontier-badge" not in html


def test_snapshot_with_fields_renders_badges(gen):
    snapshot = {"picks": [
        {"title": "Qubit pick", "url": "u", "university": "MIT", "fields": ["quantum"], "frontier": False},
        {"title": "AGI pick", "url": "v", "university": "MIT", "fields": ["ai"], "frontier": True},
    ]}
    html, n = gen._render_top_news_from_snapshot(snapshot, show_ai_badge=False)
    assert n == 2
    assert 'data-field="quantum"' in html and "field-badge-quantum" in html
    assert 'data-frontier="1"' in html and "frontier-badge" in html
    assert "field-badge-ai" not in html


def test_save_snapshot_writes_fields_and_frontier(gen):
    picks = [{"rank": 1, "article_id": 1, "editorial_note": "n", "impact_category": "Policy Impact"},
             {"rank": 2, "article_id": 2, "editorial_note": "n", "impact_category": "Major Funding"},
             {"rank": 3, "article_id": 3, "editorial_note": "n", "impact_category": "Major Funding"}]
    articles_by_id = {
        # explicit keys (render dicts)
        1: {"title": "A", "url": "a", "university": "MIT", "published_date": DAY,
            "fields": ["robotics", "ai"], "frontier": False},
        # derived from article_metadata (editor candidates)
        2: {"title": "B", "url": "b", "university_name": "MIT", "published_date": "2026-12-01",
            "article_metadata": {"topics": ["quantum"], "themes": ["frontier_ai"]}},
        # legacy shape from __main__ (no topic info at all)
        3: {"title": "C", "url": "c", "university": "MIT", "published_date": "2026-12-01"},
    }
    path = gen.save_top_news_snapshot(picks, articles_by_id)
    data = json.loads(Path(path).read_text())
    by_title = {p["title"]: p for p in data["picks"]}
    assert by_title["A"]["fields"] == ["ai", "robotics"] and by_title["A"]["frontier"] is False
    assert by_title["B"]["fields"] == ["quantum"] and by_title["B"]["frontier"] is True
    assert by_title["C"]["fields"] == ["ai"] and by_title["C"]["frontier"] is False


def test_in_memory_picks_carry_fields(tmp_path):
    arts = [_article(1, "LLM", ["ai"]), _article(2, "Qubit", ["quantum"], ["frontier_ai"])]
    gen = HTMLReportGenerator(
        output_dir=str(tmp_path / "out"), github_pages_dir=str(tmp_path / "docs"),
        editorial_picks=[{"article_id": 2, "rank": 1, "editorial_note": "Big.",
                          "impact_category": "Scientific Breakthrough"}],
    )
    html = gen._render_main_page(arts, DAY, is_archive_page=False)
    pick = re.search(r'<div class="top-article"[^>]*>', html).group(0)
    assert 'data-field="quantum"' in pick and 'data-frontier="1"' in pick
    assert 'data-tab="top"' in html


# ── Helpers / fetch ──────────────────────────────────────────────────────


def test_normalize_and_derive_helpers():
    assert normalize_fields(["robotics", "bogus", "ai"]) == ["ai", "robotics"]
    assert normalize_fields(None, True) == ["ai"]
    assert normalize_fields([], False) == []
    assert fields_and_frontier({}) == (["ai"], False)
    assert fields_and_frontier({"fields": ["quantum"], "frontier": True}) == (["quantum"], True)


class _StubSession:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, stmt):
        return SimpleNamespace(all=lambda: self._rows)


def _orm_row(aid, is_ai, metadata):
    article = SimpleNamespace(
        article_id=aid, url=SimpleNamespace(url=f"https://x.edu/{aid}"), title=f"T{aid}",
        university_name="MIT", first_scraped=DAY, published_date=DAY,
        article_metadata=metadata, is_ai_related=is_ai, last_analyzed=DAY,
    )
    analysis = SimpleNamespace(consensus_summary="S", claude_key_points=["kp"], openai_category=None)
    return (article, analysis)


def test_fetch_articles_adds_fields_themes_frontier(gen):
    session = _StubSession([
        _orm_row(1, True, {"themes": ["nlp_llms"]}),                       # pre-topics AI row
        _orm_row(2, False, {"topics": ["quantum"], "themes": ["quantum_sensing"]}),
        _orm_row(3, True, {"topics": ["ai"], "themes": ["frontier_ai"]}),
        _orm_row(4, True, None),
        _orm_row(5, True, {"topics": ["robotics"]}),                     # column wins for AI
        _orm_row(6, False, {"topics": ["ai", "quantum"]}),
    ])
    out = {a["article_id"]: a for a in gen._fetch_articles_for_date(session, DAY)}

    assert out[1]["fields"] == ["ai"] and out[1]["frontier"] is False
    assert out[2]["fields"] == ["quantum"] and out[2]["themes"] == ["quantum_sensing"]
    assert out[3]["frontier"] is True
    assert out[4]["fields"] == ["ai"] and out[4]["themes"] == []
    assert out[5]["fields"] == ["ai", "robotics"]
    assert out[6]["fields"] == ["quantum"]
    # 'topics' still means key points
    assert out[1]["topics"] == ["kp"]


def test_how_it_works_describes_topics(gen):
    html = gen._render_how_it_works_page()
    assert f"{len(THEME_LABELS)}-theme taxonomy" in html
    assert "{len(" not in html
    assert "Quantum:" in html and "Robotics:" in html and "FRONTIER" in html
    assert "AI University News" in html  # site name unchanged (PR6 renames)


# ── JavaScript syntax ────────────────────────────────────────────────────


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_page_scripts_parse(gen, tmp_path):
    pages = {
        "mixed": gen._render_main_page(
            [_article(i, f"S{i}", ["ai"] if i % 3 else ["quantum"]) for i in range(1, 40)],
            DAY, is_archive_page=True),
        "ai_only": gen._render_main_page([_article(1, "S", ["ai"])], DAY, is_archive_page=True),
        "archive_index": gen._render_archive_page([(DAY.date(), 3)], popular_topics=[("NLP & LLMs", 4)]),
    }
    for name, html in pages.items():
        scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
        assert scripts, name
        js = tmp_path / f"{name}.js"
        js.write_text("\n".join(scripts), encoding="utf-8")
        result = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_popular_pills_keep_long_taxonomy_labels(gen):
    long_label = THEME_LABELS["quantum_computing"]
    assert len(long_label) > 40
    junk = "x" * 45
    html = gen._render_archive_page(
        [(DAY.date(), 3)],
        popular_topics=[(long_label, 9), (THEME_LABELS["quantum_algorithms"], 5), (junk, 3), ("NLP & LLMs", 2)],
    )
    assert "Quantum Computing Hardware &amp; Error Correction" in html
    assert "Quantum Algorithms, Software &amp; Simulation" in html
    assert "NLP &amp; LLMs" in html
    assert junk not in html
