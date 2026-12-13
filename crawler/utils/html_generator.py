"""
HTML Report Generator - Creates Drudge Report-style static HTML pages
"""
import calendar
import hashlib
import html as html_mod
import json
import os
import re
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Dict, Optional
from sqlalchemy import select, func, and_
from sqlalchemy.orm import Session

from crawler.db.models import Article, AIAnalysis
from crawler.db.filters import in_scope
from crawler.db.session import get_db
from crawler.ai.themes import THEME_TAXONOMY
from crawler.ai.topics import TOPIC_IDS, TOPICS_BY_ID, article_topics, validate_topics
from crawler.utils.university_classifier import UniversityClassifier

# id -> human label for the closed theme taxonomy (e.g. "biomedical_ai"
# -> "Biomedical AI"). Used for search facets and the archive topic cloud.
THEME_LABELS = {
    t["id"]: (t.get("label") or t["id"])
    for t in THEME_TAXONOMY.get("themes", [])
}

# Matches article-row + article-detail pairs in generated pages (old and new
# formats) for the Pagefind search stubs. It stops at the first
# "</div></div>", so never nest a <div> inside an .article-detail child.
ARTICLE_BLOCK_RE = re.compile(
    r'<div class="article-row[^"]*"[^>]*data-category="([^"]*)"[^>]*>'
    r'.*?<a class="headline-link" href="([^"]*)"[^>]*>([^<]*)</a>'
    r'.*?<span class="univ-label">([^<]*)</span>'
    r'.*?<div class="article-detail[^"]*"[^>]*>(.*?)</div>\s*</div>',
    re.DOTALL
)

# Theme id that marks frontier-AI / superintelligence coverage.
FRONTIER_THEME = "frontier_ai"


def field_badge_label(field_id: str) -> str:
    """Short display label for a topic ("AI", "Quantum", "Robotics")."""
    topic = TOPICS_BY_ID.get(field_id) or {}
    return topic.get("badge") or topic.get("label") or field_id


def normalize_fields(topics, is_ai_related: bool = False) -> List[str]:
    """Topic ids in canonical TOPIC_IDS order, unknown ids dropped.

    Rows labelled before topics existed (no stored list) fall back to
    ``['ai']`` when they are AI-related — older pages only ever showed AI.
    """
    validated = validate_topics(topics) or []
    fields = [t for t in TOPIC_IDS if t in validated]
    if not fields and is_ai_related:
        fields = ["ai"]
    return fields


def fields_and_frontier(article: Dict) -> tuple:
    """(fields, frontier) for a render/snapshot dict.

    Prefers explicit ``fields``/``frontier`` keys; otherwise derives them
    from ``article_metadata`` (``topics``, ``themes``); otherwise defaults
    to ``(['ai'], False)`` — every pre-topics article was AI-only.
    """
    metadata = article.get("article_metadata")
    metadata = metadata if isinstance(metadata, dict) else {}

    if article.get("fields") is not None:
        fields = normalize_fields(article.get("fields"))
    elif isinstance(metadata.get("topics"), list):
        fields = normalize_fields(
            metadata.get("topics"), bool(article.get("is_ai_related", True))
        )
    else:
        fields = []
    if not fields:
        fields = ["ai"]

    if article.get("frontier") is not None:
        frontier = bool(article.get("frontier"))
    else:
        themes = metadata.get("themes")
        frontier = isinstance(themes, list) and FRONTIER_THEME in themes
    return fields, frontier


class HTMLReportGenerator:
    """Generates Drudge Report-style HTML pages for crawl results"""

    _NAME_OVERRIDES = {
        # Hostnames that slip through as display names
        "stories.tamu.edu": "Texas A&M University",
        "tamu.edu": "Texas A&M University",
        "usf.edu": "University of South Florida",
        "nist.gov": "NIST",
        # Blog/publication names
        "The Brink": "Boston University",
        # CamelCase concatenations
        "Universityofri": "University of Rhode Island",
        "FloridaAtlantic": "Florida Atlantic University",
        "UMassLowell": "UMass Lowell",
        # Post-cleanup matches (after suffix stripping)
        "Notre Dame": "University of Notre Dame",
    }

    def __init__(self, output_dir: str = "html_output", github_pages_dir: str = None, editorial_picks=None):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Optional separate output for GitHub Pages
        self.github_pages_dir = Path(github_pages_dir) if github_pages_dir else None
        if self.github_pages_dir:
            self.github_pages_dir.mkdir(parents=True, exist_ok=True)

        self.editorial_picks = editorial_picks or []
        self.classifier = UniversityClassifier()
        self._source_count = self._count_sources()
        self._fallback_snapshot = None  # lazy-loaded persisted top-news snapshot

    def _count_sources(self) -> int:
        """Count total monitored sources from config files"""
        config_dir = Path(__file__).parent.parent / 'config'
        count = 0
        for filename, key in [
            ('peer_institutions.json', 'universities'),
            ('r1_universities.json', 'universities'),
            ('major_facilities.json', 'facilities'),
            ('national_laboratories.json', 'facilities'),
            ('global_institutions.json', 'universities'),
        ]:
            try:
                with open(config_dir / filename, 'r') as f:
                    data = json.load(f)
                    count += len(data.get(key, []))
            except Exception:
                pass
        return count

    @staticmethod
    def strip_markdown(text: str) -> str:
        """Strip markdown formatting and structured data from text, returning clean plain text"""
        if not text:
            return ""

        # Remove code blocks (triple backticks) - everything between ```
        text = re.sub(r'```[a-zA-Z]*\n?.*?```', '', text, flags=re.DOTALL)
        text = re.sub(r'```', '', text)

        # Handle structured list formatting like [**Key**: Description, **Key2**: Description]
        # Extract title (before the bracket) and first description only
        match = re.match(r'^([^\[]+)\s*\[', text)
        if match:
            # Keep just the title text before the structured list
            text = match.group(1).strip()
        else:
            # If no structured list, process normally
            # Remove square brackets but keep content
            text = re.sub(r'[\[\]]', '', text)

        # Remove markdown links [text](url) -> text
        text = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', text)

        # Remove bold **text** or __text__ -> text
        text = re.sub(r'\*\*([^\*]+)\*\*', r'\1', text)
        text = re.sub(r'__([^_]+)__', r'\1', text)

        # Remove italics *text* or _text_ -> text
        text = re.sub(r'\*([^\*]+)\*', r'\1', text)
        text = re.sub(r'_([^_]+)_', r'\1', text)

        # Remove inline code `text` -> text
        text = re.sub(r'`([^`]+)`', r'\1', text)

        # Remove headers ### text -> text
        text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)

        # Remove horizontal rules
        text = re.sub(r'^[-*_]{3,}$', '', text, flags=re.MULTILINE)

        # Remove HTML tags
        text = re.sub(r'<[^>]+>', '', text)

        # Clean up extra whitespace
        text = re.sub(r'\s+', ' ', text)

        return text.strip()

    @staticmethod
    def clean_university_name(name: str) -> str:
        """Clean raw university names for display.

        Handles hostnames, CamelCase concatenations, blog names, and noisy suffixes.
        """
        if not name:
            return "Unknown"

        # Check explicit overrides first
        if name in HTMLReportGenerator._NAME_OVERRIDES:
            return HTMLReportGenerator._NAME_OVERRIDES[name]

        # Strip pipe-delimited suffixes: "University of Central Florida News | UCF Today" -> "University of Central Florida News"
        if ' | ' in name:
            name = name.split(' | ')[0].strip()

        # Strip common suffixes
        for suffix in [' News', ' Today', ' Newsroom', ' Stories']:
            if name.endswith(suffix):
                name = name[:-len(suffix)].strip()

        # Check overrides again after cleanup
        if name in HTMLReportGenerator._NAME_OVERRIDES:
            return HTMLReportGenerator._NAME_OVERRIDES[name]

        # Handle bare hostnames (contain dots with a TLD)
        if re.match(r'^[\w.-]+\.(edu|gov|org|com)$', name):
            clean = re.sub(r'\.(edu|gov|org|com)$', '', name)
            parts = clean.split('.')
            readable = parts[-1] if parts else clean
            return readable.replace('-', ' ').replace('_', ' ').title()

        # Fix CamelCase concatenation: "FloridaAtlantic" -> "Florida Atlantic"
        if re.search(r'[a-z][A-Z]', name):
            name = re.sub(r'([a-z])([A-Z])', r'\1 \2', name)

        return name.strip() or "Unknown"

    # ── Favicon ────────────────────────────────────────────────────────────

    @staticmethod
    def _get_favicon_link() -> str:
        return "<link rel=\"icon\" href=\"data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>&#x1F393;</text></svg>\">"

    # ── CSS Helpers ────────────────────────────────────────────────────────
    # These return plain strings (not f-strings) to avoid brace escaping.

    @staticmethod
    def _get_base_css() -> str:
        """CSS custom properties, reset, header, nav, footer, focus states"""
        return """
        :root {
            --color-bg: #ffffff;
            --color-surface: #f8f9fa;
            --color-surface-alt: #f1f3f5;
            --color-surface-hover: #e9ecef;
            --color-border: #dee2e6;
            --color-text: #212529;
            --color-text-secondary: #495057;
            --color-text-muted: #868e96;
            --color-text-faint: #adb5bd;
            --color-link: #1a1a2e;
            --color-link-visited: #3d3d5c;
            --color-focus: #4dabf7;
            --color-highlight-bg: #f8f9fa;

            --color-peer: #7c3aed;
            --color-r1: #2563eb;
            --color-hpc: #d97706;
            --color-lab: #059669;
            --color-global: #dc2626;

            --radius-sm: 4px;
            --radius-md: 6px;
            --transition-fast: 150ms ease;

            --space-xs: 4px;
            --space-sm: 8px;
            --space-md: 16px;
            --space-lg: 24px;
            --space-xl: 32px;
        }

        * { margin: 0; padding: 0; box-sizing: border-box; }

        body {
            font-family: 'DM Sans', system-ui, -apple-system, sans-serif;
            background-color: var(--color-bg);
            color: var(--color-text);
            max-width: 1200px;
            margin: 0 auto;
            padding: 0 var(--space-lg);
            line-height: 1.5;
            font-size: 14px;
        }

        :focus-visible {
            outline: 2px solid var(--color-focus);
            outline-offset: 2px;
        }
        a:focus:not(:focus-visible) { outline: none; }

        /* ── Compact Header ── */
        .header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 12px 0;
            border-bottom: 1px solid var(--color-border);
            margin-bottom: var(--space-md);
            min-height: 48px;
        }
        .header h1 {
            font-size: 16px;
            font-weight: 700;
            letter-spacing: 0.08em;
            text-transform: uppercase;
            color: var(--color-text);
            white-space: nowrap;
        }
        .header-right {
            display: flex;
            align-items: center;
            gap: var(--space-md);
            font-size: 13px;
            color: var(--color-text-muted);
        }
        .header-meta {
            white-space: nowrap;
        }
        .header-nav a {
            color: var(--color-text-muted);
            text-decoration: none;
            font-size: 13px;
            font-weight: 500;
            transition: color var(--transition-fast);
        }
        .header-nav a:hover { color: var(--color-text); }
        .header-nav a.active {
            color: var(--color-text);
            font-weight: 600;
        }

        /* ── Footer ── */
        .footer {
            text-align: center;
            margin-top: var(--space-xl);
            padding: var(--space-md) 0;
            border-top: 1px solid var(--color-border);
            font-size: 12px;
            color: var(--color-text-muted);
        }
        .footer a {
            color: var(--color-text-muted);
            text-decoration: none;
            transition: color var(--transition-fast);
        }
        .footer a:hover { color: var(--color-text); }

        .no-results {
            text-align: center;
            font-size: 15px;
            color: var(--color-text-muted);
            margin: 60px 0;
        }

        @media (max-width: 600px) {
            body { padding: 0 var(--space-md); }
            .header { flex-direction: column; gap: var(--space-sm); align-items: flex-start; }
            .header-right { flex-wrap: wrap; }
        }
        """

    @staticmethod
    def _get_main_page_css() -> str:
        """Tab bar, article rows, expand panels, show-more, responsive"""
        return """
        /* ── Search Bar ── */
        .search-bar {
            position: relative;
            max-width: 400px;
            margin-bottom: var(--space-md);
        }
        .search-bar input {
            width: 100%;
            padding: 8px 32px 8px 12px;
            font-family: 'DM Sans', system-ui, sans-serif;
            font-size: 13px;
            border: 1px solid var(--color-border);
            border-radius: var(--radius-md);
            background: var(--color-bg);
            color: var(--color-text);
            outline: none;
            box-sizing: border-box;
            transition: border-color var(--transition-fast);
        }
        .search-bar input:focus {
            border-color: var(--color-text-muted);
        }
        .search-bar input::placeholder {
            color: var(--color-text-faint);
        }
        .clear-search-btn {
            position: absolute;
            right: 6px;
            top: 50%;
            transform: translateY(-50%);
            border: none;
            background: none;
            font-size: 18px;
            color: var(--color-text-muted);
            cursor: pointer;
            padding: 2px 6px;
            line-height: 1;
        }
        .clear-search-btn:hover {
            color: var(--color-text);
        }
        .search-no-results {
            padding: var(--space-md);
            text-align: center;
            color: var(--color-text-muted);
            font-size: 13px;
            display: none;
        }

        /* ── Stats Line ── */
        .stats-line {
            font-size: 13px;
            color: var(--color-text-muted);
            margin-bottom: var(--space-md);
            display: flex;
            align-items: center;
            gap: var(--space-sm);
            flex-wrap: wrap;
        }
        .stats-line .cat-dot {
            display: inline-block;
            width: 6px;
            height: 6px;
            border-radius: 50%;
            margin-right: 2px;
            vertical-align: middle;
        }
        .dot-peer { background: var(--color-peer); }
        .dot-r1 { background: var(--color-r1); }
        .dot-hpc { background: var(--color-hpc); }
        .dot-lab { background: var(--color-lab); }
        .dot-global { background: var(--color-global); }

        /* ── Field Bar (AI / Quantum / Robotics) ── */
        .field-bar {
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
            margin-bottom: var(--space-sm);
        }
        .field-btn {
            padding: 4px 12px;
            border: 1px solid var(--color-border);
            border-radius: 999px;
            background: var(--color-bg);
            font-family: 'DM Sans', system-ui, sans-serif;
            font-size: 12px;
            font-weight: 600;
            color: var(--color-text-secondary);
            cursor: pointer;
            white-space: nowrap;
            transition: background-color var(--transition-fast), color var(--transition-fast);
        }
        .field-btn:hover { background: var(--color-surface); }
        .field-btn.active {
            background: var(--color-text);
            border-color: var(--color-text);
            color: var(--color-bg);
        }
        .field-btn.active .field-count { color: inherit; opacity: 0.75; }
        .field-btn:disabled { opacity: 0.4; cursor: default; }
        .field-count {
            font-weight: 400;
            color: var(--color-text-faint);
            margin-left: 3px;
        }

        /* ── Topic badges ── */
        .field-badges {
            display: inline-flex;
            gap: 4px;
            align-items: center;
            white-space: nowrap;
        }
        .field-badge, .frontier-badge {
            display: inline-block;
            padding: 1px 6px;
            border-radius: var(--radius-sm);
            font-size: 10px;
            font-weight: 600;
            line-height: 1.5;
            white-space: nowrap;
        }
        .field-badge-ai { color: #334155; background: #f1f5f9; }
        .field-badge-quantum { color: #155e75; background: #cffafe; }
        .field-badge-robotics { color: #9f1239; background: #ffe4e6; }
        .frontier-badge {
            color: #ffffff;
            background: #111827;
            text-transform: uppercase;
            letter-spacing: 0.05em;
        }

        /* ── Tab Bar ── */
        .tab-bar {
            display: flex;
            gap: 0;
            border-bottom: 1px solid var(--color-border);
            margin-bottom: 0;
            overflow-x: auto;
            -webkit-overflow-scrolling: touch;
        }
        .tab-btn {
            padding: 10px var(--space-md);
            border: none;
            background: none;
            font-family: 'DM Sans', system-ui, sans-serif;
            font-size: 13px;
            font-weight: 600;
            color: var(--color-text-muted);
            cursor: pointer;
            white-space: nowrap;
            border-bottom: 2px solid transparent;
            transition: color var(--transition-fast), border-color var(--transition-fast);
        }
        .tab-btn:hover { color: var(--color-text-secondary); }
        .tab-btn.active {
            color: var(--color-text);
            border-bottom-color: var(--color-text);
        }
        .tab-btn.tab-empty {
            opacity: 0.4;
            cursor: default;
        }
        .tab-count {
            font-weight: 400;
            font-size: 12px;
            color: var(--color-text-faint);
            margin-left: 3px;
        }

        /* ── Article List ── */
        .article-list {
            margin: 0;
        }

        /* ── University Group Subheader ── */
        .univ-group-header {
            font-size: 11px;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: var(--color-text-muted);
            padding: var(--space-sm) 0 var(--space-xs) 0;
            margin-top: var(--space-sm);
            border-bottom: 1px solid var(--color-surface-alt);
        }
        .univ-group-header:first-child { margin-top: 0; }

        /* ── Article Row ── */
        .article-row {
            display: grid;
            grid-template-columns: 8px 1fr auto auto auto 20px;
            align-items: center;
            gap: var(--space-sm);
            padding: 10px var(--space-sm);
            border-bottom: 1px solid var(--color-surface-alt);
            cursor: pointer;
            transition: background-color var(--transition-fast);
            min-height: 40px;
        }
        .article-row:hover { background-color: var(--color-surface); }
        .article-row .cat-dot {
            display: inline-block;
            width: 6px;
            height: 6px;
            border-radius: 50%;
        }
        .article-row .headline-link {
            font-size: 14px;
            font-weight: 500;
            color: var(--color-link);
            text-decoration: none;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }
        .article-row .headline-link:hover { text-decoration: underline; text-underline-offset: 2px; }
        .article-row .headline-link:visited { color: var(--color-link-visited); }
        .article-row .univ-label {
            font-size: 12px;
            color: var(--color-text-muted);
            white-space: nowrap;
        }
        .article-row .date-label {
            font-size: 12px;
            color: var(--color-text-faint);
            white-space: nowrap;
        }
        .article-row .chevron {
            display: flex;
            align-items: center;
            justify-content: center;
            width: 20px;
            font-size: 10px;
            color: var(--color-text-faint);
            transition: transform 0.2s ease;
        }
        .article-row.expanded .chevron { transform: rotate(90deg); }

        /* ── Article Detail (expand panel) ── */
        .article-detail {
            display: none;
            padding: var(--space-sm) var(--space-md) var(--space-md) 22px;
            border-bottom: 1px solid var(--color-surface-alt);
            background: var(--color-surface);
        }
        .article-detail.open { display: block; }
        .article-detail .summary {
            font-size: 13px;
            color: var(--color-text-secondary);
            line-height: 1.6;
            margin-bottom: var(--space-sm);
        }
        .article-detail .detail-meta {
            font-size: 12px;
            color: var(--color-text-muted);
            margin-bottom: var(--space-sm);
        }
        .article-detail .topics { margin-bottom: var(--space-sm); }
        .topic-pill {
            display: inline-block;
            background: var(--color-surface-alt);
            border-radius: var(--radius-sm);
            padding: 2px 8px;
            margin: 2px 3px 2px 0;
            font-size: 11px;
            color: var(--color-text-secondary);
        }
        .article-detail .detail-link a {
            font-size: 12px;
            color: var(--color-link);
            text-decoration: none;
            font-weight: 500;
        }
        .article-detail .detail-link a:hover { text-decoration: underline; }

        /* ── Show More ── */
        .show-more-btn {
            display: block;
            width: 100%;
            padding: 10px;
            margin-top: var(--space-xs);
            background: var(--color-surface);
            border: 1px solid var(--color-border);
            border-radius: var(--radius-sm);
            cursor: pointer;
            font-family: 'DM Sans', system-ui, sans-serif;
            font-size: 13px;
            font-weight: 500;
            color: var(--color-text-secondary);
            text-align: center;
            transition: background-color var(--transition-fast);
        }
        .show-more-btn:hover { background: var(--color-surface-hover); }

        /* ── Responsive ── */
        @media (max-width: 768px) {
            .article-row {
                grid-template-columns: 6px 1fr auto 20px;
                gap: var(--space-xs);
                padding: var(--space-sm) var(--space-xs);
            }
            .article-row .univ-label,
            .article-row .date-label { display: none; }
            .article-row .headline-link {
                white-space: normal;
                font-size: 13px;
            }
            .tab-bar { gap: 0; }
            .tab-btn { padding: 8px 10px; font-size: 12px; }
            .field-btn { padding: 4px 10px; }
        }
        @media (max-width: 640px) {
            /* AI is the majority topic: drop its badge on small screens */
            .field-badge-ai { display: none; }
        }
        @media (max-width: 480px) {
            .stats-line { font-size: 12px; }
        }

        /* ── Top News Section ── */
        .top-news-section { display: none; }
        .top-news-section.active { display: block; }
        .top-article {
            padding: var(--space-md) var(--space-sm);
            border-bottom: 1px solid var(--color-border);
        }
        .top-article-header {
            display: flex;
            align-items: flex-start;
            gap: var(--space-sm);
        }
        .top-rank {
            display: flex;
            align-items: center;
            justify-content: center;
            min-width: 26px;
            height: 26px;
            border-radius: 50%;
            background: var(--color-text);
            color: var(--color-bg);
            font-size: 13px;
            font-weight: 700;
            flex-shrink: 0;
        }
        .top-article-info { flex: 1; min-width: 0; }
        .top-headline {
            font-size: 16px;
            font-weight: 600;
            color: var(--color-link);
            text-decoration: none;
            display: block;
            margin-bottom: 4px;
        }
        .top-headline:hover { text-decoration: underline; text-underline-offset: 2px; }
        .top-headline:visited { color: var(--color-link-visited); }
        .top-article-meta {
            display: flex;
            align-items: center;
            gap: var(--space-sm);
            flex-wrap: wrap;
        }
        .top-univ {
            font-size: 12px;
            color: var(--color-text-muted);
        }
        .editorial-note {
            font-style: italic;
            color: var(--color-text-secondary);
            font-size: 13px;
            line-height: 1.5;
            padding-left: 38px;
            margin-top: 4px;
        }
        .impact-badge {
            display: inline-block;
            padding: 2px 8px;
            border-radius: var(--radius-sm);
            font-size: 11px;
            font-weight: 600;
            white-space: nowrap;
        }
        .impact-badge.scientific { background: #dbeafe; color: #1e40af; }
        .impact-badge.financial { background: #fef3c7; color: #92400e; }
        .impact-badge.partnership { background: #d1fae5; color: #065f46; }
        .impact-badge.policy { background: #ede9fe; color: #5b21b6; }

        @media (max-width: 768px) {
            .top-headline { font-size: 14px; }
            .editorial-note { padding-left: 0; margin-top: var(--space-sm); }
            .top-rank { min-width: 22px; height: 22px; font-size: 12px; }
        }
        """

    @staticmethod
    def _get_archive_page_css() -> str:
        """Monthly groupings, bar chart rows, responsive"""
        return """
        .archive-month {
            margin-bottom: var(--space-xl);
        }
        .month-heading {
            font-size: 15px;
            font-weight: 600;
            padding-bottom: var(--space-sm);
            margin-bottom: var(--space-sm);
            border-bottom: 1px solid var(--color-border);
            color: var(--color-text);
        }
        .archive-row {
            display: grid;
            grid-template-columns: 140px 1fr 60px;
            align-items: center;
            gap: var(--space-md);
            padding: var(--space-sm) var(--space-md);
            text-decoration: none;
            color: var(--color-text);
            border-radius: var(--radius-sm);
            transition: background-color var(--transition-fast);
        }
        .archive-row:hover {
            background-color: var(--color-surface);
        }
        .archive-date {
            font-weight: 500;
            font-size: 14px;
            color: var(--color-link);
        }
        .archive-row:hover .archive-date {
            text-decoration: underline;
            text-underline-offset: 2px;
        }
        .archive-bar-container {
            height: 4px;
            background: var(--color-surface-alt);
            border-radius: 2px;
            overflow: hidden;
        }
        .archive-bar {
            display: block;
            height: 100%;
            background: var(--color-text-muted);
            border-radius: 2px;
            min-width: 0;
        }
        .archive-count {
            text-align: right;
            font-size: 14px;
            font-weight: 600;
            color: var(--color-text-secondary);
        }
        .archive-row-empty {
            opacity: 0.4;
        }
        .archive-row-empty .archive-date {
            color: var(--color-text-muted);
        }
        @media (max-width: 600px) {
            .archive-row {
                grid-template-columns: 100px 1fr 40px;
                padding: var(--space-sm);
            }
            .archive-date { font-size: 12px; }
        }
        """

    @staticmethod
    def _get_how_it_works_css() -> str:
        """Content typography, highlight box, details/summary, source lists"""
        return """
        .content {
            max-width: 900px;
            margin: 0 auto;
            padding: 20px 0;
        }
        .content h2 {
            font-size: 22px;
            font-weight: 600;
            color: var(--color-text);
            margin: 30px 0 15px 0;
            padding-bottom: 8px;
            border-bottom: 1px solid var(--color-border);
        }
        .content h3 {
            font-size: 17px;
            font-weight: 600;
            color: var(--color-text-secondary);
            margin: 20px 0 10px 0;
        }
        .content p {
            margin-bottom: 15px;
            font-size: 15px;
            line-height: 1.7;
            color: var(--color-text-secondary);
        }
        .content ul, .content ol {
            margin: 15px 0 15px 30px;
        }
        .content li {
            margin-bottom: 10px;
            font-size: 15px;
            line-height: 1.7;
            color: var(--color-text-secondary);
        }
        code {
            background-color: var(--color-surface);
            padding: 2px 6px;
            border-radius: var(--radius-sm);
            font-family: 'DM Mono', 'Courier New', monospace;
            font-size: 13px;
        }
        .highlight-box {
            background-color: var(--color-highlight-bg);
            border-left: 3px solid var(--color-text-muted);
            padding: 20px;
            margin: 20px 0;
            border-radius: 0 var(--radius-md) var(--radius-md) 0;
        }
        .sources-section { margin: 20px 0; }
        details {
            margin: 15px 0;
            padding: 15px;
            background-color: var(--color-surface);
            border: 1px solid var(--color-border);
            border-radius: var(--radius-md);
        }
        summary {
            cursor: pointer;
            font-size: 15px;
            font-weight: 500;
            padding: 10px;
            background-color: var(--color-surface);
            border-radius: var(--radius-sm);
            user-select: none;
            transition: background-color var(--transition-fast);
        }
        summary:hover { background-color: var(--color-surface-hover); }
        .source-list {
            margin: 15px 0 0 20px;
            list-style-type: disc;
            column-count: 3;
            column-gap: 20px;
        }
        .source-list li {
            margin-bottom: 8px;
            break-inside: avoid;
        }
        .source-list a {
            color: var(--color-link);
            text-decoration: none;
        }
        .source-list a:hover {
            text-decoration: underline;
        }
        @media (max-width: 1200px) {
            .source-list { column-count: 2; }
        }
        @media (max-width: 768px) {
            .source-list { column-count: 1; }
        }
        """

    # ── HTML Component Helpers ─────────────────────────────────────────────

    def _render_header(self, title: str, meta_text: str = None,
                       active_page: str = None, is_archive: bool = False) -> str:
        """Compact single-row header with title left, meta + nav right"""
        if is_archive:
            urls = {
                "today": "../index.html",
                "archive": "index.html",
                "analytics": "../analytics.html",
                "how_it_works": "../how_it_works.html",
            }
        else:
            urls = {
                "today": "index.html",
                "archive": "archive/index.html",
                "analytics": "analytics.html",
                "how_it_works": "how_it_works.html",
            }

        def cls(page):
            return ' class="active"' if page == active_page else ''

        meta_html = f'<span class="header-meta">{meta_text}</span>' if meta_text else ''

        return f'''    <div class="header">
        <h1>{title}</h1>
        <div class="header-right">
            {meta_html}
            <span class="header-nav">
                <a href="{urls['today']}"{cls('today')}>Today</a>
                &middot;
                <a href="{urls['archive']}"{cls('archive')}>Archive</a>
                &middot;
                <a href="{urls['analytics']}"{cls('analytics')}>Analytics</a>
                &middot;
                <a href="{urls['how_it_works']}"{cls('how_it_works')}>How It Works</a>
            </span>
        </div>
    </div>'''

    def _render_footer(self, is_archive: bool = False, timestamp: str = None) -> str:
        if is_archive:
            urls = {
                "today": "../index.html",
                "archive": "index.html",
                "analytics": "../analytics.html",
                "how_it_works": "../how_it_works.html",
            }
        else:
            urls = {
                "today": "index.html",
                "archive": "archive/index.html",
                "analytics": "analytics.html",
                "how_it_works": "how_it_works.html",
            }

        ts = timestamp or datetime.now().strftime('%I:%M %p')

        return f'''
    <div class="footer">
        <a href="{urls['today']}">Today</a> &middot;
        <a href="{urls['archive']}">Archive</a> &middot;
        <a href="{urls['analytics']}">Analytics</a> &middot;
        <a href="{urls['how_it_works']}">How It Works</a> &middot;
        <a href="https://github.com/tyson-swetnam/webcrawler" target="_blank">GitHub</a>
        &nbsp;|&nbsp; {self._source_count} sources &middot; Updated {ts}
    </div>'''

    # ── Public Generation Methods ──────────────────────────────────────────

    def generate_daily_report(self, date: Optional[datetime] = None) -> str:
        """Generate HTML report for a specific date (default: today)"""
        if date is None:
            date = datetime.now()

        with get_db() as session:
            articles = self._fetch_articles_for_date(session, date)

        # Write to index.html for current day
        if date.date() == datetime.now().date():
            # Main page (root level) - use relative paths without ../
            html = self._render_main_page(articles, date, is_archive_page=False)
            output_file = self.output_dir / "index.html"
            output_file.write_text(html, encoding='utf-8')

            # ALSO save dated archive file for today (in archive/ dir)
            html_archive = self._render_main_page(articles, date, is_archive_page=True)
            archive_dir = self.output_dir / "archive"
            archive_dir.mkdir(exist_ok=True)
            archive_file = archive_dir / f"{date.strftime('%Y-%m-%d')}.html"
            archive_file.write_text(html_archive, encoding='utf-8')
        else:
            # Archive files by date (in archive/ dir)
            html = self._render_main_page(articles, date, is_archive_page=True)
            archive_dir = self.output_dir / "archive"
            archive_dir.mkdir(exist_ok=True)
            output_file = archive_dir / f"{date.strftime('%Y-%m-%d')}.html"
            output_file.write_text(html, encoding='utf-8')

        # Also write to GitHub Pages directory if configured
        if self.github_pages_dir:
            if date.date() == datetime.now().date():
                # Main page for GitHub Pages
                html_main = self._render_main_page(articles, date, is_archive_page=False)
                gh_output_file = self.github_pages_dir / "index.html"
                gh_output_file.write_text(html_main, encoding='utf-8')

                # Archive file for today
                html_archive = self._render_main_page(articles, date, is_archive_page=True)
                gh_archive_dir = self.github_pages_dir / "archive"
                gh_archive_dir.mkdir(exist_ok=True)
                gh_archive_file = gh_archive_dir / f"{date.strftime('%Y-%m-%d')}.html"
                gh_archive_file.write_text(html_archive, encoding='utf-8')
            else:
                # Archive file for past date
                html = self._render_main_page(articles, date, is_archive_page=True)
                gh_archive_dir = self.github_pages_dir / "archive"
                gh_archive_dir.mkdir(exist_ok=True)
                gh_output_file = gh_archive_dir / f"{date.strftime('%Y-%m-%d')}.html"
                gh_output_file.write_text(html, encoding='utf-8')

        return str(output_file)

    def generate_archive_index(self, popular_topics: list = None) -> str:
        """Generate archive index page listing all available dates

        This method scans existing archive HTML files rather than querying the database,
        ensuring all generated archives appear in the index regardless of whether they
        contain AI-related articles.
        """
        # Collect archive files from both output directories
        archive_files = {}

        for base_dir in [self.output_dir, self.github_pages_dir]:
            if base_dir is None:
                continue
            archive_dir = base_dir / "archive"
            if not archive_dir.exists():
                continue
            for html_file in archive_dir.glob("20*.html"):
                date_str = html_file.stem  # e.g., "2025-11-08"
                if date_str in archive_files:
                    continue
                content = html_file.read_text(encoding='utf-8')
                # Try new format first (data attribute)
                match = re.search(r'data-total-articles="(\d+)"', content)
                if not match:
                    # Try old format (text pattern)
                    match = re.search(r'<strong>Total Articles:</strong>\s*(\d+)', content)
                if match:
                    count = int(match.group(1))
                else:
                    # Fallback: count article divs
                    count = len(re.findall(r'<div class="article">', content))

                try:
                    date_obj = datetime.strptime(date_str, '%Y-%m-%d').date()
                    archive_files[date_str] = (date_obj, count)
                except ValueError:
                    pass  # Skip invalid date formats

        # Sort by date descending
        dates = sorted(archive_files.values(), key=lambda x: x[0], reverse=True)

        html = self._render_archive_page(dates, popular_topics=popular_topics or [])

        archive_dir = self.output_dir / "archive"
        archive_dir.mkdir(exist_ok=True)
        output_file = archive_dir / "index.html"
        output_file.write_text(html, encoding='utf-8')

        # Also write to GitHub Pages directory if configured
        if self.github_pages_dir:
            gh_archive_dir = self.github_pages_dir / "archive"
            gh_archive_dir.mkdir(exist_ok=True)
            gh_output_file = gh_archive_dir / "index.html"
            gh_output_file.write_text(html, encoding='utf-8')

        return str(output_file)

    def generate_search_stubs(self, staging_dir: str) -> tuple:
        """Generate lightweight per-article HTML stubs for Pagefind indexing.

        Returns (stub_count, top_20_themes) where top_20_themes is a list of
        (theme_label, count) tuples sorted by frequency (the archive index's
        popular-topic pills).

        Facets: ``topic`` = AI / Quantum / Robotics (from the row's
        ``data-field``), ``theme`` = closed-taxonomy theme labels,
        plus ``category``, ``university`` and ``date``.
        """
        staging = Path(staging_dir)
        staging.mkdir(parents=True, exist_ok=True)

        # Scan archive HTML files from github_pages_dir (primary) or output_dir
        archive_dir = None
        for base_dir in [self.github_pages_dir, self.output_dir]:
            if base_dir and (base_dir / "archive").exists():
                archive_dir = base_dir / "archive"
                break
        if not archive_dir:
            return (0, [])

        stub_count = 0
        topic_counts = {}

        article_block_re = ARTICLE_BLOCK_RE
        summary_re = re.compile(r'<div class="summary">([^<]*(?:<[^/][^<]*)*?)</div>')
        themes_attr_re = re.compile(r'data-themes="([^"]*)"')
        # \s prefix so data-field-filter (field-bar buttons) never matches.
        field_attr_re = re.compile(r'\sdata-field="([^"]*)"')

        for html_file in sorted(archive_dir.glob("20*.html")):
            date_str = html_file.stem  # e.g. "2026-03-07"
            content = html_file.read_text(encoding='utf-8')

            for m in article_block_re.finditer(content):
                cat = html_mod.unescape(m.group(1))
                url = html_mod.unescape(m.group(2))
                title = html_mod.unescape(m.group(3))
                university = html_mod.unescape(m.group(4))
                detail_html = m.group(5)

                # Extract summary from detail panel
                summary = ''
                sm = summary_re.search(detail_html)
                if sm:
                    # Strip any nested tags from summary
                    summary = re.sub(r'<[^>]+>', '', sm.group(1)).strip()
                    if len(summary) > 200:
                        summary = summary[:200].rsplit(' ', 1)[0] + '...'

                # Theme facet = theme labels from the row's data-themes
                # attribute (closed taxonomy). Older pages carried only
                # key-point pills — sentence fragments that made a useless,
                # unbounded facet — so rows without data-themes simply get
                # no theme filter.
                themes = []
                ta = themes_attr_re.search(m.group(0))
                if ta and ta.group(1):
                    themes = [
                        html_mod.unescape(t)
                        for t in ta.group(1).split('|') if t.strip()
                    ]

                # Topic facet = AI / Quantum / Robotics from data-field.
                # Pages rendered before topics existed only ever listed
                # AI-related rows, so a missing attribute means AI.
                fa = field_attr_re.search(m.group(0))
                if fa is None:
                    fields = ['ai']
                else:
                    fields = normalize_fields(html_mod.unescape(fa.group(1)).split()) or ['ai']

                # Track theme frequency (popular-topic pills)
                for t in themes:
                    topic_counts[t] = topic_counts.get(t, 0) + 1

                # Generate stable filename from URL
                url_hash = hashlib.sha256(url.encode()).hexdigest()[:12]
                stub_file = staging / f"{url_hash}.html"

                # Build topic + theme filter spans
                topic_spans = ''.join(
                    f'  <span data-pagefind-filter="topic">{html_mod.escape(field_badge_label(f))}</span>\n'
                    for f in fields
                ) + ''.join(
                    f'  <span data-pagefind-filter="theme">{html_mod.escape(t)}</span>\n'
                    for t in themes
                )

                stub_html = (
                    f'<html><head><meta charset="UTF-8"></head><body>\n'
                    f'<article data-pagefind-body>\n'
                    f'  <h1 data-pagefind-meta="title">{html_mod.escape(title)}</h1>\n'
                    f'  <p>{html_mod.escape(summary)}</p>\n'
                    f'  <span data-pagefind-filter="category">{html_mod.escape(cat)}</span>\n'
                    f'  <span data-pagefind-filter="university">{html_mod.escape(university)}</span>\n'
                    f'{topic_spans}'
                    f'  <time data-pagefind-sort="date" data-pagefind-filter="date:{date_str}">{date_str}</time>\n'
                    # url[href] captures the anchor's href attribute; a bare
                    # "url" meta captures the element TEXT (the title), which
                    # made every search result link to /archive/<title>.
                    f'  <a data-pagefind-meta="url[href]" href="{html_mod.escape(url)}">{html_mod.escape(title)}</a>\n'
                    f'</article>\n'
                    f'</body></html>\n'
                )
                stub_file.write_text(stub_html, encoding='utf-8')
                stub_count += 1

        # Return top 20 topics by frequency
        top_topics = sorted(topic_counts.items(), key=lambda x: x[1], reverse=True)[:20]
        return (stub_count, top_topics)

    def generate_how_it_works(self) -> str:
        """Generate 'How It Works' documentation page"""
        html = self._render_how_it_works_page()

        output_file = self.output_dir / "how_it_works.html"
        output_file.write_text(html, encoding='utf-8')

        # Also write to GitHub Pages directory if configured
        if self.github_pages_dir:
            gh_output_file = self.github_pages_dir / "how_it_works.html"
            gh_output_file.write_text(html, encoding='utf-8')

        return str(output_file)

    # ── Private Methods ────────────────────────────────────────────────────

    def _fetch_articles_for_date(self, session: Session, date: datetime) -> List[Dict]:
        """Fetch in-scope (AI / quantum / robotics) articles published in the last 5 days"""
        end_date = date.replace(hour=23, minute=59, second=59, microsecond=999999)
        start_date = end_date - timedelta(days=5)

        stmt = (
            select(Article, AIAnalysis)
            .outerjoin(AIAnalysis, Article.article_id == AIAnalysis.article_id)
            .where(
                and_(
                    in_scope(),
                    Article.published_date >= start_date,
                    Article.published_date <= end_date
                )
            )
            .order_by(Article.published_date.desc())
        )

        results = session.execute(stmt).all()

        # Deduplicate by URL — keep the most recently scraped version
        seen_urls = {}
        for article, ai_analysis in results:
            url = article.url.url if article.url else ''
            if url in seen_urls:
                existing = seen_urls[url]
                if article.first_scraped > existing[0].first_scraped:
                    seen_urls[url] = (article, ai_analysis)
            else:
                seen_urls[url] = (article, ai_analysis)

        articles = []
        for url, (article, ai_analysis) in seen_urls.items():
            metadata = article.article_metadata if isinstance(article.article_metadata, dict) else {}
            themes = metadata.get('themes') if isinstance(metadata.get('themes'), list) else []
            # The indexed is_ai_related column decides AI membership (several
            # writers set it directly); other topics come from metadata.
            stored = [t for t in (article_topics(article) or []) if t != 'ai']
            fields = normalize_fields(
                stored + (['ai'] if article.is_ai_related else [])
            )
            articles.append({
                'article_id': article.article_id,
                'url': url,
                'title': article.title or 'Untitled',
                'university': article.university_name,
                'timestamp': article.first_scraped,
                'published_date': article.published_date,
                'summary': ai_analysis.consensus_summary if ai_analysis else None,
                # NOTE: 'topics' holds KEY POINTS (pills); topic ids are 'fields'.
                'topics': ai_analysis.claude_key_points if ai_analysis else [],
                'category': ai_analysis.openai_category if ai_analysis else None,
                'article_metadata': article.article_metadata,
                'fields': fields,
                'themes': list(themes),
                'frontier': FRONTIER_THEME in themes,
            })

        # Re-sort by published_date descending (dict iteration lost ordering)
        articles.sort(key=lambda a: a['published_date'] or datetime.min, reverse=True)

        return articles

    @staticmethod
    def _get_google_fonts_link() -> str:
        return ('<link rel="preconnect" href="https://fonts.googleapis.com">'
                '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
                '<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">')

    def save_top_news_snapshot(self, picks: List[Dict], articles_by_id: Dict[int, Dict]) -> Optional[Path]:
        """Persist editorial picks + minimal article data so the Top News tab
        survives empty crawls, API failures, and ephemeral-DB runs.

        Writes to <github_pages_dir>/data/top_news.json (and the local output_dir
        equivalent). The schema is intentionally flat to simplify a future
        migration to Parquet/DuckDB.

        Each record carries ``fields`` (topic ids) and ``frontier`` (bool),
        taken from the article dict's own ``fields``/``frontier`` keys or
        derived from its ``article_metadata`` (``topics``/``themes``);
        readers default missing values to ``['ai']`` / ``False``.
        """
        if not picks:
            return None

        records = []
        for pick in picks:
            aid = pick.get('article_id')
            article = articles_by_id.get(aid) if aid is not None else None
            if not article:
                continue
            pub = article.get('published_date')
            if hasattr(pub, 'isoformat'):
                pub = pub.isoformat()
            fields, frontier = fields_and_frontier(article)
            records.append({
                'rank': pick.get('rank'),
                'article_id': aid,
                'editorial_note': pick.get('editorial_note', ''),
                'impact_category': pick.get('impact_category', 'Scientific Breakthrough'),
                'title': article.get('title', ''),
                'url': article.get('url', ''),
                'university': article.get('university') or article.get('university_name') or '',
                'published_date': pub or '',
                'fields': fields,
                'frontier': frontier,
            })

        if not records:
            return None

        payload = {
            'generated_at': datetime.now().isoformat(timespec='seconds'),
            'picks': records,
        }

        snapshot_path = None
        for base in [self.github_pages_dir, self.output_dir]:
            if not base:
                continue
            data_dir = base / 'data'
            data_dir.mkdir(parents=True, exist_ok=True)
            target = data_dir / 'top_news.json'
            target.write_text(json.dumps(payload, indent=2), encoding='utf-8')
            if snapshot_path is None:
                snapshot_path = target

        return snapshot_path

    @staticmethod
    def _render_field_badges(fields: List[str], frontier: bool, show_ai: bool = True) -> str:
        """Topic badges (+ FRONTIER) for a row. The AI badge is only shown on
        pages that mix topics; on AI-only pages it would label every row."""
        parts = []
        if frontier:
            parts.append('<span class="frontier-badge" title="Frontier AI &amp; superintelligence">Frontier</span>')
        for f in fields:
            if f == 'ai' and not show_ai:
                continue
            parts.append(
                f'<span class="field-badge field-badge-{f}">{html_mod.escape(field_badge_label(f))}</span>'
            )
        return ''.join(parts)

    @staticmethod
    def _field_attrs(fields: List[str], frontier: bool) -> str:
        """data-field / data-frontier attributes for a row or pick."""
        attrs = f' data-field="{html_mod.escape(" ".join(fields), quote=True)}"'
        if frontier:
            attrs += ' data-frontier="1"'
        return attrs

    def _load_top_news_fallback(self) -> Optional[Dict]:
        """Load the most recent persisted snapshot. Returns the parsed payload
        or None if no snapshot exists or is unreadable.
        """
        if self._fallback_snapshot is not None:
            return self._fallback_snapshot or None

        for base in [self.github_pages_dir, self.output_dir]:
            if not base:
                continue
            candidate = base / 'data' / 'top_news.json'
            if candidate.exists():
                try:
                    self._fallback_snapshot = json.loads(candidate.read_text(encoding='utf-8'))
                    return self._fallback_snapshot
                except (OSError, ValueError):
                    continue

        self._fallback_snapshot = {}
        return None

    def _render_top_news_from_snapshot(self, snapshot: Dict, show_ai_badge: bool = True) -> tuple:
        """Render the Top News section from a persisted snapshot. Used when the
        current run has no editorial picks (e.g. curation failed or DB is empty).
        Snapshots written before topics existed lack ``fields``/``frontier``;
        those picks default to ``['ai']`` / not frontier.

        Returns (html_string, matched_count).
        """
        picks = snapshot.get('picks') or []
        if not picks:
            return '', 0

        category_class = {
            'Scientific Breakthrough': 'scientific',
            'Major Funding': 'financial',
            'Strategic Partnership': 'partnership',
            'Policy Impact': 'policy',
        }

        rows = []
        for idx, pick in enumerate(picks, start=1):
            title = pick.get('title') or 'Untitled'
            url = pick.get('url') or '#'
            university = self.clean_university_name(pick.get('university') or 'Unknown')
            note = pick.get('editorial_note', '')
            impact_cat = pick.get('impact_category', 'Scientific Breakthrough')
            badge_cls = category_class.get(impact_cat, 'scientific')
            fields = normalize_fields(pick.get('fields')) or ['ai']
            frontier = bool(pick.get('frontier', False))
            badges = self._render_field_badges(fields, frontier, show_ai_badge)

            rows.append(
                f'<div class="top-article"{self._field_attrs(fields, frontier)}>'
                f'<div class="top-article-header">'
                f'<span class="top-rank">{idx}</span>'
                f'<div class="top-article-info">'
                f'<a class="top-headline" href="{url}" target="_blank">{title}</a>'
                f'<div class="top-article-meta">'
                f'<span class="impact-badge {badge_cls}">{impact_cat}</span>'
                f'{badges}'
                f'<span class="top-univ">{university}</span>'
                f'</div>'
                f'</div>'
                f'</div>'
                f'<div class="editorial-note">{note}</div>'
                f'</div>'
            )

        html = (
            '<div id="top-news-section" class="top-news-section active">'
            + ''.join(rows)
            + '</div>'
        )
        return html, len(rows)

    def _render_top_news_section(self, articles: List[Dict], show_ai_badge: bool = True) -> tuple:
        """Render the Top News editorial picks section.

        Returns:
            Tuple of (html_string, matched_count). HTML is empty string if no picks match.
        """
        # Try in-memory picks first; if curation produced nothing this run,
        # fall back to the most recent persisted snapshot so the tab survives
        # empty crawls and curation API failures.
        if not self.editorial_picks:
            snapshot = self._load_top_news_fallback()
            if snapshot:
                return self._render_top_news_from_snapshot(snapshot, show_ai_badge)
            return '', 0

        # Build article_id -> article lookup
        article_map = {}
        for a in articles:
            aid = a.get('article_id')
            if aid is not None:
                article_map[aid] = a

        # Map impact categories to CSS classes
        category_class = {
            'Scientific Breakthrough': 'scientific',
            'Major Funding': 'financial',
            'Strategic Partnership': 'partnership',
            'Policy Impact': 'policy',
        }

        rows = []
        for pick in self.editorial_picks:
            article = article_map.get(pick.get('article_id'))
            if not article:
                continue

            rank = len(rows) + 1  # Sequential numbering based on matched picks
            note = pick.get('editorial_note', '')
            impact_cat = pick.get('impact_category', 'Scientific Breakthrough')
            badge_cls = category_class.get(impact_cat, 'scientific')
            display_name = self.clean_university_name(article.get('university') or 'Unknown')
            fields, frontier = fields_and_frontier(article)
            badges = self._render_field_badges(fields, frontier, show_ai_badge)

            rows.append(
                f'<div class="top-article"{self._field_attrs(fields, frontier)}>'
                f'<div class="top-article-header">'
                f'<span class="top-rank">{rank}</span>'
                f'<div class="top-article-info">'
                f'<a class="top-headline" href="{article["url"]}" target="_blank">{article["title"]}</a>'
                f'<div class="top-article-meta">'
                f'<span class="impact-badge {badge_cls}">{impact_cat}</span>'
                f'{badges}'
                f'<span class="top-univ">{display_name}</span>'
                f'</div>'
                f'</div>'
                f'</div>'
                f'<div class="editorial-note">{note}</div>'
                f'</div>'
            )

        if not rows:
            # Picks exist but none matched the current article set (e.g. older
            # picks against today's narrow result). Use the persisted snapshot
            # so the tab still renders.
            snapshot = self._load_top_news_fallback()
            if snapshot:
                return self._render_top_news_from_snapshot(snapshot, show_ai_badge)
            return '', 0

        html = (
            '<div id="top-news-section" class="top-news-section active">'
            + ''.join(rows)
            + '</div>'
        )
        return html, len(rows)

    def _render_main_page(self, articles: List[Dict], date: datetime, is_archive_page: bool = False) -> str:
        """Render main page with tabbed dense-list layout"""
        date_str = date.strftime('%A, %B %d, %Y')
        short_date = date.strftime('%b %d')
        active_page = None if is_archive_page else 'today'

        # Categorize articles
        category_key_map = {
            'peer': 'peer',
            'r1': 'r1',
            'hpc': 'hpc',
            'national_lab': 'lab',
            'global': 'global',
        }
        dot_class_map = {
            'peer': 'dot-peer',
            'r1': 'dot-r1',
            'hpc': 'dot-hpc',
            'lab': 'dot-lab',
            'global': 'dot-global',
        }

        # Annotate each article with its category and display name
        annotated = []
        for article in articles:
            univ = article['university'] or 'Unknown'
            raw_cat = self.classifier.classify(univ)
            cat = category_key_map.get(raw_cat, 'r1')
            display_name = self.clean_university_name(univ)
            annotated.append({**article, '_cat': cat, '_display_univ': display_name})

        # Count per category
        counts = {'peer': 0, 'r1': 0, 'hpc': 0, 'lab': 0, 'global': 0}
        for a in annotated:
            counts[a['_cat']] = counts.get(a['_cat'], 0) + 1
        total = len(annotated)

        # Stats line
        stats_html = (
            f'<div class="stats-line" data-total-articles="{total}">'
            f'{total} articles &middot; '
            f'<span class="cat-dot dot-peer"></span>&nbsp;Peer&nbsp;{counts["peer"]} &middot; '
            f'<span class="cat-dot dot-r1"></span>&nbsp;R1&nbsp;{counts["r1"]} &middot; '
            f'<span class="cat-dot dot-hpc"></span>&nbsp;HPC&nbsp;{counts["hpc"]} &middot; '
            f'<span class="cat-dot dot-lab"></span>&nbsp;Labs&nbsp;{counts["lab"]} &middot; '
            f'<span class="cat-dot dot-global"></span>&nbsp;Global&nbsp;{counts["global"]}'
            f'</div>'
        )

        # Per-topic counts. The field bar (and the AI badge) only appear when
        # at least two topics have rows, so AI-only pages look as before.
        field_counts = {f: 0 for f in TOPIC_IDS}
        for a in annotated:
            a_fields = a.get('fields')
            if a_fields is None:
                a_fields, _ = fields_and_frontier(a)
            for f in a_fields:
                if f in field_counts:
                    field_counts[f] += 1
        multi_field = sum(1 for n in field_counts.values() if n > 0) >= 2

        field_bar_html = ''
        if multi_field:
            field_buttons = [
                '<button class="field-btn active" data-field-filter="all" '
                'role="tab" aria-selected="true" onclick="switchField(\'all\')">'
                f'All<span class="field-count">({total})</span></button>'
            ]
            for f in TOPIC_IDS:
                n = field_counts[f]
                disabled = ' disabled' if n == 0 else ''
                field_buttons.append(
                    f'<button class="field-btn" data-field-filter="{f}" role="tab" '
                    f'aria-selected="false" onclick="switchField(\'{f}\')"{disabled}>'
                    f'{html_mod.escape(field_badge_label(f))}'
                    f'<span class="field-count">({n})</span></button>'
                )
            field_bar_html = (
                '<div class="field-bar" role="tablist" aria-label="Filter by topic">'
                + ''.join(field_buttons) + '</div>'
            )

        # Render Top News section first to get matched count
        top_news_html, top_count = (
            self._render_top_news_section(annotated, show_ai_badge=multi_field)
            if not is_archive_page else ('', 0)
        )

        # Tab bar
        tab_labels = []
        if top_count > 0:
            tab_labels.append(('top', 'Top News', top_count))
        tab_labels.extend([
            ('all', 'All', total),
            ('peer', 'Peer', counts['peer']),
            ('r1', 'R1', counts['r1']),
            ('hpc', 'HPC', counts['hpc']),
            ('lab', 'Labs', counts['lab']),
            ('global', 'Global', counts['global']),
        ])
        default_tab = 'top' if top_count > 0 else 'all'
        tab_buttons = []
        for tab_id, label, count in tab_labels:
            active_cls = ' active' if tab_id == default_tab else ''
            empty_cls = ' tab-empty' if count == 0 and tab_id not in ('all', 'top') else ''
            tab_buttons.append(
                f'<button class="tab-btn{active_cls}{empty_cls}" data-tab="{tab_id}" '
                f'onclick="switchTab(\'{tab_id}\')">{label}<span class="tab-count">({count})</span></button>'
            )
        tab_bar_html = '<div class="tab-bar">' + ''.join(tab_buttons) + '</div>'

        # Build article rows
        MAX_VISIBLE = 25
        article_rows = []
        row_index = 0

        # For category tabs: group by university within each category
        # We'll emit all articles in chronological order (already sorted) with data-category
        # For grouped views, JS handles university subheader visibility
        # Build a map of university -> articles per category for grouped view
        cat_univ_map = {}  # cat -> OrderedDict(univ -> [articles])
        for a in annotated:
            cat = a['_cat']
            univ = a['_display_univ']
            if cat not in cat_univ_map:
                cat_univ_map[cat] = OrderedDict()
            if univ not in cat_univ_map[cat]:
                cat_univ_map[cat][univ] = []
            cat_univ_map[cat][univ].append(a)

        def render_article_row(article, idx):
            cat = article['_cat']
            display_name = article['_display_univ']
            dot_cls = dot_class_map.get(cat, 'dot-r1')
            overflow_cls = ''

            # Short date for the row
            pub_short = ''
            if article.get('published_date'):
                if isinstance(article['published_date'], str):
                    pub_short = article['published_date']
                else:
                    pub_short = article['published_date'].strftime('%b %d')
            else:
                pub_short = article['timestamp'].strftime('%b %d')

            # Detail panel content
            plain_summary = ''
            summary_html = ''
            if article.get('summary'):
                plain_summary = self.strip_markdown(article['summary'])
                if len(plain_summary) > 300:
                    plain_summary = plain_summary[:300].rsplit(' ', 1)[0] + '...'
                summary_html = f'<div class="summary">{plain_summary}</div>'

            clean_topics = []
            topics_html = ''
            if article.get('topics') and isinstance(article['topics'], list):
                clean_topics = [self.strip_markdown(str(t)) for t in article['topics'][:4] if t]
                clean_topics = [t for t in clean_topics if t and len(t) < 50]
                if clean_topics:
                    pills = ''.join(f'<span class="topic-pill">{t}</span>' for t in clean_topics)
                    topics_html = f'<div class="topics">{pills}</div>'

            # Full dates for detail
            pub_date_long = ''
            if article.get('published_date'):
                if isinstance(article['published_date'], str):
                    pub_date_long = article['published_date']
                else:
                    pub_date_long = article['published_date'].strftime('%B %d, %Y')
            crawl_date_long = article['timestamp'].strftime('%B %d, %Y')
            meta_parts = []
            if pub_date_long:
                meta_parts.append(f'Published: {pub_date_long}')
            meta_parts.append(f'Crawled: {crawl_date_long}')
            detail_meta = ' &middot; '.join(meta_parts)

            # Data attributes for client-side search filtering
            data_title = html_mod.escape(article['title'], quote=True)
            data_univ = html_mod.escape(display_name, quote=True)
            data_summary = html_mod.escape(plain_summary[:200], quote=True)
            data_topics = html_mod.escape('|'.join(clean_topics), quote=True)

            # Theme labels (closed taxonomy) — carried as a data attribute so
            # the Pagefind search stubs can offer a small, meaningful topic
            # facet instead of frequency-ranked key-point fragments.
            theme_ids = article.get('themes')
            if theme_ids is None:
                theme_ids = (article.get('article_metadata') or {}).get('themes') or []
            theme_labels = [THEME_LABELS[t] for t in theme_ids if t in THEME_LABELS]
            data_themes = html_mod.escape('|'.join(theme_labels), quote=True)

            # Topic ids (AI / Quantum / Robotics) drive the field bar, the
            # badges and the Pagefind topic facet. Every row carries the
            # badges span (possibly empty) so the grid columns line up.
            if article.get('fields') is not None:
                fields = normalize_fields(article.get('fields'))
                frontier = bool(article.get('frontier', FRONTIER_THEME in theme_ids))
            else:
                fields, frontier = fields_and_frontier(article)
            badges_html = self._render_field_badges(fields, frontier, show_ai=multi_field)

            row_html = (
                f'<div class="article-row{overflow_cls}" data-category="{cat}" '
                f'data-title="{data_title}" data-university="{data_univ}" '
                f'data-summary="{data_summary}" data-topics="{data_topics}" '
                f'data-themes="{data_themes}"{self._field_attrs(fields, frontier)} '
                f'onclick="toggleDetail(this)">'
                f'<span class="cat-dot {dot_cls}"></span>'
                f'<a class="headline-link" href="{article["url"]}" target="_blank" onclick="event.stopPropagation()">{article["title"]}</a>'
                f'<span class="field-badges">{badges_html}</span>'
                f'<span class="univ-label">{display_name}</span>'
                f'<span class="date-label">{pub_short}</span>'
                f'<span class="chevron">&#9654;</span>'
                f'</div>'
                f'<div class="article-detail" data-category="{cat}">'
                f'{summary_html}'
                f'{topics_html}'
                f'<div class="detail-meta">{detail_meta}</div>'
                f'<div class="detail-link"><a href="{article["url"]}" target="_blank">Read full article &rarr;</a></div>'
                f'</div>'
            )
            return row_html

        # Render flat chronological list (for "All" tab — default view)
        for idx, article in enumerate(annotated):
            article_rows.append(render_article_row(article, idx))

        overflow_count = max(0, total - MAX_VISIBLE)
        show_more_html = ''
        if overflow_count > 0:
            show_more_html = (
                f'<button class="show-more-btn" onclick="toggleMore(this)" '
                f'data-expanded="false" data-show-text="Show {overflow_count} more" '
                f'data-hide-text="Show fewer">'
                f'Show {overflow_count} more</button>'
            )

        # Hide article list initially when Top News is the default tab
        list_hidden = ' style="display:none"' if default_tab == 'top' else ''
        list_html = f'<div class="article-list"{list_hidden}>' + ''.join(article_rows) + show_more_html + '</div>'

        search_bar_html = (
            '<div class="search-bar">'
            '<input type="text" id="article-search" placeholder="Filter articles..." '
            'autocomplete="off" aria-label="Filter articles on this page">'
            '<button id="clear-search" class="clear-search-btn" style="display:none" '
            'onclick="clearSearch()">&times;</button>'
            '</div>'
        )

        if not articles:
            # If today produced nothing but we have a persisted snapshot, render
            # the Top News tab on its own so the page is still useful.
            if not is_archive_page and top_news_html:
                snapshot = self._load_top_news_fallback() or {}
                snap_when = snapshot.get('generated_at', '')[:10]
                banner = (
                    '<p class="no-results" style="margin: 24px 0 8px 0; font-size: 14px;">'
                    f'No new articles crawled today &middot; showing recent Top News'
                    f'{" from " + snap_when if snap_when else ""}.'
                    '</p>'
                )
                fallback_tab_bar = (
                    '<div class="tab-bar">'
                    f'<button class="tab-btn active" data-tab="top" onclick="switchTab(\'top\')">'
                    f'Top News<span class="tab-count">({top_count})</span></button>'
                    '</div>'
                )
                articles_html = banner + fallback_tab_bar + top_news_html
            else:
                articles_html = '<p class="no-results">No AI, quantum or robotics articles found for this date.</p>'
        else:
            articles_html = stats_html + search_bar_html + field_bar_html + tab_bar_html + top_news_html + list_html

        base_css = self._get_base_css()
        main_css = self._get_main_page_css()
        meta_text = f'{total} articles &middot; {short_date}'
        header_html = self._render_header("AI University News", meta_text=meta_text, active_page=active_page, is_archive=is_archive_page)
        footer_html = self._render_footer(is_archive_page)
        favicon = self._get_favicon_link()
        fonts = self._get_google_fonts_link()

        # JavaScript — plain string (no f-string) to avoid brace escaping
        page_js = '''<script>
// One view state drives the topic (field) bar, the institution tabs, the
// inline filter box and the 25-row cap: {field, tab, q}.
var MAX_VISIBLE = 25;
var S = { field: 'all', tab: 'all', q: '' };

function _all(sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); }

function hasField(el, f) {
    if (f === 'all') return true;
    var v = ' ' + (el.getAttribute('data-field') || 'ai') + ' ';
    return v.indexOf(' ' + f + ' ') !== -1;
}
function fieldOk(el) { return hasField(el, S.field); }

// Top News picks for the selected topic; when none match, show every pick
// rather than an empty tab.
function topPicksShown() {
    var picks = _all('.top-article');
    var matched = picks.filter(fieldOk);
    return matched.length ? matched : picks;
}

function recount() {
    var c = { all: 0 };
    _all('.article-row').forEach(function(r) {
        if (!fieldOk(r)) return;
        c.all++;
        var k = r.getAttribute('data-category');
        c[k] = (c[k] || 0) + 1;
    });
    c.top = topPicksShown().length;
    _all('.tab-btn').forEach(function(b) {
        var t = b.getAttribute('data-tab');
        var n = c[t] || 0;
        var span = b.querySelector('.tab-count');
        if (span) span.textContent = '(' + n + ')';
        b.classList.toggle('tab-empty', n === 0 && t !== 'all' && t !== 'top');
    });
}

function syncDetail(row, state) {
    // state: 'shown' | 'capped' | 'hidden'
    var d = row.nextElementSibling;
    if (!d || !d.classList.contains('article-detail')) return;
    if (state === 'shown') {
        d.style.removeProperty('display');
    } else {
        d.classList.remove('open');
        row.classList.remove('expanded');
        if (state === 'hidden') d.style.display = 'none';
        else d.style.removeProperty('display');
    }
}

function haystack(r) {
    return ((r.getAttribute('data-title') || '') + ' ' +
            (r.getAttribute('data-university') || '') + ' ' +
            (r.getAttribute('data-summary') || '') + ' ' +
            (r.getAttribute('data-topics') || '')).toLowerCase();
}

function applyView() {
    _all('.tab-btn').forEach(function(b) {
        b.classList.toggle('active', b.getAttribute('data-tab') === S.tab);
    });
    _all('.field-btn').forEach(function(b) {
        var on = b.getAttribute('data-field-filter') === S.field;
        b.classList.toggle('active', on);
        b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    var clearBtn = document.getElementById('clear-search');
    if (clearBtn) clearBtn.style.display = S.q ? '' : 'none';

    var topSection = document.getElementById('top-news-section');
    var articleList = document.querySelector('.article-list');
    var btn = document.querySelector('.show-more-btn');

    // Top News tab (the inline filter always searches the article list)
    if (S.tab === 'top' && !S.q) {
        if (topSection) {
            topSection.classList.add('active');
            var shown = topPicksShown();
            _all('.top-article').forEach(function(p) {
                p.style.display = shown.indexOf(p) !== -1 ? '' : 'none';
            });
        }
        if (articleList) articleList.style.display = 'none';
        return;
    }
    if (topSection) topSection.classList.remove('active');
    if (articleList) articleList.style.removeProperty('display');

    var rows = _all('.article-row');
    var matches = rows.filter(function(r) {
        if (!fieldOk(r)) return false;
        if (S.q) return haystack(r).indexOf(S.q) !== -1;
        return S.tab === 'all' || r.getAttribute('data-category') === S.tab;
    });
    var capped = !S.q && matches.length > MAX_VISIBLE;
    var rank = 0;
    rows.forEach(function(r) {
        if (matches.indexOf(r) === -1) {
            r.style.display = 'none';
            r.classList.remove('tab-hidden');
            syncDetail(r, 'hidden');
            return;
        }
        if (capped && rank >= MAX_VISIBLE) {
            r.style.display = 'none';
            r.classList.add('tab-hidden');
            syncDetail(r, 'capped');
        } else {
            r.style.removeProperty('display');
            r.classList.remove('tab-hidden');
            syncDetail(r, 'shown');
        }
        rank++;
    });

    if (btn) {
        var overflow = matches.length - MAX_VISIBLE;
        if (capped && overflow > 0) {
            btn.style.display = '';
            btn.setAttribute('data-expanded', 'false');
            btn.setAttribute('data-show-text', 'Show ' + overflow + ' more');
            btn.setAttribute('data-hide-text', 'Show fewer');
            btn.textContent = 'Show ' + overflow + ' more';
        } else {
            btn.style.display = 'none';
        }
    }
}

function updateHash() {
    if (!window.history || !history.replaceState) return;
    try {
        var base = location.pathname + location.search;
        history.replaceState(null, '', S.field === 'all' ? base : base + '#field=' + S.field);
    } catch (e) {}
}

function switchField(f) {
    if (!document.querySelector('.field-btn[data-field-filter="' + f + '"]:not([disabled])')) f = 'all';
    S.field = f;
    recount();
    applyView();
    updateHash();
}
function switchTab(cat) {
    S.tab = cat;
    applyView();
}
function toggleDetail(row) {
    var detail = row.nextElementSibling;
    if (detail && detail.classList.contains('article-detail')) {
        detail.classList.toggle('open');
        row.classList.toggle('expanded');
    }
}
function toggleMore(btn) {
    var showing = btn.getAttribute('data-expanded') === 'true';
    _all('.article-row.tab-hidden').forEach(function(el) {
        if (showing) {
            el.style.display = 'none';
            syncDetail(el, 'capped');
        } else {
            el.style.removeProperty('display');
        }
    });
    btn.setAttribute('data-expanded', showing ? 'false' : 'true');
    btn.textContent = showing ? btn.getAttribute('data-show-text') : btn.getAttribute('data-hide-text');
}

// ── Client-side article search filter (within the selected topic) ──
function filterArticles(query) {
    S.q = (query || '').toLowerCase().trim();
    applyView();
}
function clearSearch() {
    var input = document.getElementById('article-search');
    if (input) { input.value = ''; input.focus(); }
    filterArticles('');
}

// Initial view: default tab from the server-rendered active button, topic
// from a shareable "#field=quantum" hash (ignored when that button is absent).
(function() {
    var activeBtn = document.querySelector('.tab-btn.active');
    if (activeBtn) S.tab = activeBtn.getAttribute('data-tab');
    var m = /(?:^#|&)field=([a-z_]+)/.exec(location.hash || '');
    var f = m ? m[1] : 'all';
    S.field = document.querySelector('.field-btn[data-field-filter="' + f + '"]:not([disabled])') ? f : 'all';
    recount();
    applyView();

    var input = document.getElementById('article-search');
    if (!input) return;
    var timer;
    input.addEventListener('input', function() {
        clearTimeout(timer);
        timer = setTimeout(function() { filterArticles(input.value); }, 150);
    });
})();
</script>'''

        return f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AI University News - {date_str}</title>
    {favicon}
    {fonts}
    <style>
    {base_css}
    {main_css}
    </style>
</head>
<body>
{header_html}

    {articles_html}

{footer_html}
{page_js}
</body>
</html>'''

    def _render_archive_page(self, dates: List, popular_topics: list = None) -> str:
        """Render archive index page with monthly groups and bar chart"""
        # Group by month
        monthly_groups = OrderedDict()
        max_count = max((count for _, count in dates if count > 0), default=1)

        for date_obj, count in dates:
            if isinstance(date_obj, str):
                date_obj = datetime.strptime(date_obj, '%Y-%m-%d').date()
            key = (date_obj.year, date_obj.month)
            if key not in monthly_groups:
                monthly_groups[key] = []
            monthly_groups[key].append((date_obj, count))

        groups_html = []
        if not dates:
            groups_html.append('<p class="no-results">No archived reports available</p>')
        else:
            for (year, month), entries in monthly_groups.items():
                month_name = calendar.month_name[month]
                heading = f"{month_name} {year}"

                rows = []
                for date_obj, count in entries:
                    filename = f"{date_obj.strftime('%Y-%m-%d')}.html"
                    short_date = date_obj.strftime('%a, %b %d')
                    bar_width = (count / max_count * 100) if count > 0 else 0
                    row_class = "archive-row" if count > 0 else "archive-row archive-row-empty"

                    rows.append(f'''
                <a href="{filename}" class="{row_class}">
                    <span class="archive-date">{short_date}</span>
                    <span class="archive-bar-container">
                        <span class="archive-bar" style="width: {bar_width:.1f}%"></span>
                    </span>
                    <span class="archive-count">{count}</span>
                </a>''')

                groups_html.append(f'''
            <div class="archive-month">
                <h2 class="month-heading">{heading}</h2>
                {''.join(rows)}
            </div>''')

        base_css = self._get_base_css()
        archive_css = self._get_archive_page_css()
        header_html = self._render_header("AI University News", meta_text="Archive", active_page='archive', is_archive=True)
        footer_html = self._render_footer(is_archive=True)
        favicon = self._get_favicon_link()
        fonts = self._get_google_fonts_link()

        # Build popular topics pills
        # Taxonomy labels always qualify (some quantum labels exceed 40
        # chars); anything outside the closed taxonomy is length-capped so
        # stale counts never render sentence-length text as a pill.
        known_labels = set(THEME_LABELS.values())
        topics_list = [
            (n, c) for n, c in (popular_topics or [])
            if n in known_labels or len(n) <= 40
        ]
        topic_pills = ''.join(
            f'<span class="topic-pill topic-pill-clickable" onclick="searchTheme(this)">{html_mod.escape(name)}</span>'
            for name, _count in topics_list
        )
        topics_section = ''
        if topic_pills:
            topics_section = f'<div class="popular-topics">{topic_pills}</div>'

        search_section = f'''
    <div class="search-section">
        <div id="search"></div>
        {topics_section}
    </div>'''

        # Pagefind CSS overrides
        pagefind_css = """
        /* ── Pagefind UI Overrides ── */
        :root {
            --pagefind-ui-scale: 0.9;
            --pagefind-ui-primary: var(--color-text);
            --pagefind-ui-text: var(--color-text-secondary);
            --pagefind-ui-background: var(--color-bg);
            --pagefind-ui-border: var(--color-border);
            --pagefind-ui-tag: var(--color-surface-alt);
            --pagefind-ui-border-width: 1px;
            --pagefind-ui-border-radius: 6px;
            --pagefind-ui-font: 'DM Sans', system-ui, sans-serif;
        }
        .search-section {
            margin-bottom: var(--space-xl);
        }
        .popular-topics {
            margin-top: var(--space-sm);
            display: flex;
            flex-wrap: wrap;
            gap: 4px;
        }
        /* Base pill style lives in the main-page CSS, which this page does
           not include — without it the topic cloud renders as a run-on
           text wall. */
        .topic-pill {
            display: inline-block;
            background: var(--color-surface-alt);
            border-radius: var(--radius-sm);
            padding: 2px 8px;
            margin: 2px 3px 2px 0;
            font-size: 11px;
            color: var(--color-text-secondary);
        }
        .topic-pill-clickable {
            cursor: pointer;
            transition: background-color var(--transition-fast);
        }
        .topic-pill-clickable:hover {
            background: var(--color-border);
        }
        """

        # Pagefind JS — plain string to avoid f-string brace issues
        pagefind_js = '''<script>
window.addEventListener('DOMContentLoaded', function() {
    if (typeof PagefindUI === 'undefined') return;
    // Facets: topic (AI / Quantum / Robotics), theme, category, university, date
    window.pfUI = new PagefindUI({
        element: "#search",
        showSubResults: false,
        showImages: false,
        pageSize: 15,
        excerptLength: 40,
        openFilters: ["topic", "category"],
        showEmptyFilters: false,
        translations: {
            placeholder: "Search AI, quantum & robotics news...",
            zero_results: "No articles found for [SEARCH_TERM]"
        },
        processResult: function(result) {
            if (result.meta && result.meta.url) {
                result.url = result.meta.url;
            }
            return result;
        }
    });
});
// Popular-theme pills run a full-text search for the theme label. (Pagefind
// UI 1.x does not search on filters alone, so the pills deliberately do not
// depend on the "theme" facet; that facet is offered in the filter panel.)
function searchTheme(pill) {
    var input = document.querySelector('.pagefind-ui--input');
    if (input) {
        input.value = pill.textContent;
        input.dispatchEvent(new Event('input', { bubbles: true }));
    } else if (window.pfUI && window.pfUI.triggerSearch) {
        window.pfUI.triggerSearch(pill.textContent);
    }
}
var searchTopic = searchTheme;  // pages cached with the old handler name
</script>'''

        return f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Archive - AI University News</title>
    {favicon}
    {fonts}
    <link href="../pagefind/pagefind-ui.css" rel="stylesheet">
    <style>
    {base_css}
    {archive_css}
    {pagefind_css}
    </style>
</head>
<body>
{header_html}

    {search_section}
    {''.join(groups_html)}

{footer_html}
<script src="../pagefind/pagefind-ui.js"></script>
{pagefind_js}
</body>
</html>'''

    def _render_how_it_works_page(self) -> str:
        """Render 'How It Works' documentation page"""
        # Load source lists
        config_dir = Path(__file__).parent.parent / 'config'

        def load_names_with_urls(filename, key, name_field='name'):
            """Load institution names and their primary news URLs."""
            try:
                with open(config_dir / filename, 'r') as f:
                    data = json.load(f)
                    results = []
                    for item in data.get(key, []):
                        name = item[name_field]
                        url = ''
                        news_sources = item.get('news_sources', [])
                        if news_sources:
                            url = news_sources[0].get('url', '')
                        results.append((name, url))
                    return results
            except Exception:
                return []

        peer_institutions = load_names_with_urls('peer_institutions.json', 'universities')
        r1_universities = load_names_with_urls('r1_universities.json', 'universities')
        hpc_centers = load_names_with_urls('major_facilities.json', 'facilities')
        national_labs = load_names_with_urls('national_laboratories.json', 'facilities')
        global_institutions = load_names_with_urls('global_institutions.json', 'universities')

        # Build source lists HTML
        def build_collapsible_list(title, items, section_id):
            if not items:
                return f'<p><em>No {title.lower()} available</em></p>'

            def make_li(name, url):
                if url:
                    return f'<li><a href="{url}" target="_blank" rel="noopener">{name}</a></li>'
                return f'<li>{name}</li>'

            items_html = ''.join([make_li(name, url) for name, url in sorted(items, key=lambda x: x[0])])
            return f'''
                <details>
                    <summary><strong>{title}</strong> ({len(items)} sources)</summary>
                    <ul class="source-list">
                        {items_html}
                    </ul>
                </details>
            '''

        total_sources = len(peer_institutions) + len(r1_universities) + len(hpc_centers) + len(national_labs) + len(global_institutions)

        sources_section = f'''
        <h2>Complete Source List</h2>
        <p>
            This crawler monitors {total_sources} sources across five categories:
        </p>

        <div class="sources-section">
            {build_collapsible_list("Peer Institutions", peer_institutions, "peer")}
            {build_collapsible_list("R1 Universities", r1_universities, "r1")}
            {build_collapsible_list("HPC & Research Centers", hpc_centers, "hpc")}
            {build_collapsible_list("National Laboratories", national_labs, "labs")}
            {build_collapsible_list("Global Institutions", global_institutions, "global")}
        </div>
        '''

        base_css = self._get_base_css()
        hiw_css = self._get_how_it_works_css()
        header_html = self._render_header("AI University News", meta_text="How It Works", active_page='how_it_works', is_archive=False)
        footer_html = self._render_footer(is_archive=False)
        favicon = self._get_favicon_link()
        fonts = self._get_google_fonts_link()

        return f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>How It Works - AI University News</title>
    {favicon}
    {fonts}
    <style>
    {base_css}
    {hiw_css}
    </style>
</head>
<body>
{header_html}

    <div class="content">
        <h2>Overview</h2>
        <p>
            AI University News is an automated web crawler that monitors press releases and news articles from
            universities, national laboratories, and research institutions worldwide, focusing on research and
            developments in artificial intelligence, quantum technology, and robotics &mdash; with a special eye on
            frontier AI and superintelligence. Every day it discovers new articles, has Claude analyze and
            curate them, and republishes this site — including the Top News picks, full-text search, and an
            analytics dashboard.
        </p>

        <div class="highlight-box">
            <strong>What makes this unique:</strong> Unlike general news aggregators, this crawler specifically
            targets university and laboratory press offices and applies Claude-powered analysis and editorial
            curation to identify truly significant AI, quantum, and robotics research, filtering out noise and delivering high-quality,
            relevant content.
        </div>

        <h2>How the Crawler Works</h2>

        <h3>Phase 1: Discovery &amp; Crawling</h3>
        <p>
            The crawler visits official news and press release pages from:
        </p>
        <ul>
            <li><strong>Peer Institutions:</strong> Top-tier research universities (MIT, Stanford, Carnegie Mellon, etc.)</li>
            <li><strong>R1 Universities:</strong> All Carnegie R1 research universities across the United States</li>
            <li><strong>HPC &amp; Research Centers:</strong> NSF supercomputing centers and DOE computing facilities (TACC, SDSC, NERSC, etc.)</li>
            <li><strong>National Laboratories:</strong> DOE labs, federal research labs, and FFRDCs (Argonne, DARPA, MITRE, etc.)</li>
            <li><strong>Global Institutions:</strong> Leading international universities and research organizations (Oxford, ETH Zurich, Tsinghua, etc.)</li>
        </ul>
        <p>
            Discovery combines three channels per source: the news front page, RSS/Atom feeds (filtered by
            publication freshness), and XML sitemaps (from explicit config, robots.txt, and /sitemap.xml,
            filtered by lastmod). New RSS feeds are also autodiscovered from page metadata and suggested for
            future runs. Articles without a discoverable publication date are excluded.
        </p>
        <p>
            Using the Scrapy framework, the system respectfully crawls these sites following robots.txt rules,
            implementing politeness delays between requests, and using proper identification.
        </p>

        <h3>Phase 2: Content Extraction</h3>
        <p>
            When new articles are discovered, the crawler uses Trafilatura (a state-of-the-art content
            extraction library) to extract clean article text and metadata, with htmldate and the discovery
            channel's own dates (RSS pubDate / sitemap lastmod) as publication-date fallbacks.
        </p>

        <h3>Phase 3: Deduplication</h3>
        <p>
            The system maintains a PostgreSQL database tracking every URL and content hash to ensure:
        </p>
        <ul>
            <li>No duplicate URLs are processed</li>
            <li>Updated articles are detected through content hash comparison</li>
            <li>Fast O(1) lookups using SHA-256 hashing</li>
        </ul>
        <p>
            The full article history also lives in a Parquet snapshot committed alongside the site, which
            re-seeds the (ephemeral) database at the start of each automated run — and doubles as the data
            source for the Analytics dashboard.
        </p>

        <h3>Phase 4: AI Analysis</h3>
        <p>
            New articles are analyzed by Claude in batches of ~15 per prompt through the Claude Code CLI.
            Coverage spans three topics, and each article is labelled with every one that applies (or none):
        </p>
        <ul>
            <li><strong>AI:</strong> artificial intelligence and machine learning research, applications, policy and infrastructure</li>
            <li><strong>Quantum:</strong> quantum information science and technology &mdash; computing, networking, cryptography (including post-quantum), sensing, and devices built for quantum technology</li>
            <li><strong>Robotics:</strong> robots and robotic systems, from manipulation and humanoids to medical, field and space robots and autonomous vehicles</li>
        </ul>
        <p>
            Claude returns structured JSON for every article: its topics (with a confidence score), a concise
            summary, key points, a 1&ndash;10 relevance score within its topic(s), up to five themes from a fixed
            {len(THEME_LABELS)}-theme taxonomy (from biomedical AI to quantum sensing to medical robotics), and
            1&ndash;10 impact scores along scientific, financial, and partnership dimensions. Articles outside
            all three topics are stored but not shown.
        </p>
        <p>
            A special focus is <strong>frontier AI and superintelligence</strong>: research on AGI/ASI, the
            capabilities and scaling of frontier models, alignment and control, catastrophic or existential
            risk, and frontier governance. These stories carry a <strong>FRONTIER</strong> badge.
        </p>

        <h3>Phase 5: Editorial Curation</h3>
        <p>
            After analysis, Claude acts as the daily news editor: the highest-impact articles from the past
            week are pooled, and up to ten are selected as Top News. Each pick gets a rank, a one-to-two
            sentence editorial note explaining why the story matters, and an impact category — Scientific
            Breakthrough, Major Funding, Strategic Partnership, or Policy Impact. These picks power the
            Top News tab on the front page.
        </p>

        <h3>Phase 6: Categorization &amp; Organization</h3>
        <p>
            Articles are automatically organized into five categories:
        </p>
        <ul>
            <li><strong>Peer Institutions:</strong> Elite research universities with the highest research output in these fields</li>
            <li><strong>R1 Institutions:</strong> All US Carnegie R1 research universities</li>
            <li><strong>HPC &amp; Research Centers:</strong> NSF supercomputing centers and DOE computing facilities</li>
            <li><strong>National Laboratories:</strong> DOE national labs, federal government research labs, and FFRDCs</li>
            <li><strong>Global Institutions:</strong> Leading international universities and research organizations</li>
        </ul>

        <h3>Phase 7: Publishing</h3>
        <p>
            The crawler automatically regenerates this website with:
        </p>
        <ul>
            <li><strong>Today's Page:</strong> Articles from the past 5 days in a tabbed list — Top News, All, and the five categories — with an AI / Quantum / Robotics topic filter, topic badges, inline filtering and expandable summaries</li>
            <li><strong>Archive:</strong> Historical daily reports by date, plus full-text search across every article (Pagefind, with topic/theme/category/university/date filters)</li>
            <li><strong>Analytics:</strong> A DuckDB-WASM dashboard that queries the Parquet snapshot directly in your browser — themes over time, impact categories, a university leaderboard, per-day volume, and a free-form SQL playground</li>
            <li><strong>Source Health:</strong> A rolling per-domain health report; sources that fail seven consecutive runs are auto-disabled and periodically re-probed</li>
        </ul>
        <p>
            Results can also be delivered via Slack webhooks and email notifications for real-time updates.
        </p>

        <h2>Technical Architecture</h2>

        <h3>Technology Stack</h3>
        <ul>
            <li><strong>Language:</strong> Python 3.11+</li>
            <li><strong>Crawling:</strong> Scrapy 2.11+ with custom spiders</li>
            <li><strong>Content Extraction:</strong> Trafilatura 2.0+ with htmldate</li>
            <li><strong>Database:</strong> PostgreSQL 15+ for metadata and tracking, with a DuckDB/Parquet snapshot as the durable history</li>
            <li><strong>AI Analysis &amp; Curation:</strong> Anthropic Claude via the Claude Code CLI (structured JSON output)</li>
            <li><strong>Search:</strong> Pagefind static full-text index</li>
            <li><strong>Analytics:</strong> DuckDB-WASM querying Parquet in the browser</li>
            <li><strong>Deployment:</strong> GitHub Actions with daily automated runs, published via GitHub Pages</li>
        </ul>

        <h3>Ethical Crawling</h3>
        <p>
            This crawler follows web crawling best practices:
        </p>
        <ul>
            <li>Always respects robots.txt directives</li>
            <li>Implements per-domain rate limiting (1 request/second default)</li>
            <li>Uses descriptive User-Agent with contact information</li>
            <li>Implements exponential backoff for failed requests</li>
            <li>Never attempts to bypass access controls or paywalls</li>
        </ul>

        <h2>Cost &amp; Efficiency</h2>
        <p>
            There are no per-token API bills: Claude analysis runs through the Claude Code CLI authenticated
            with a Claude Max subscription.
        </p>
        <ul>
            <li><strong>Batching:</strong> ~15 articles per prompt, so a full daily run costs a handful of subscription messages rather than hundreds of API calls</li>
            <li><strong>Budgeting:</strong> A per-run message budget caps subscription usage</li>
            <li><strong>Resumability:</strong> If the subscription window is exhausted mid-run, unanalyzed articles are simply picked up by the next day's run</li>
            <li><strong>Caching:</strong> Every analysis is stored, so articles are never reprocessed</li>
        </ul>

        <h2>Source Code</h2>
        <p>
            This is an open-source project. The complete source code, documentation, and deployment guides
            are available on GitHub. The production scheduler is a GitHub Actions workflow, but the system
            can also run on any Linux machine with Python 3.11+ and PostgreSQL.
        </p>

        {sources_section}

        <h2>Updates &amp; Schedule</h2>
        <p>
            The crawler runs automatically once per day at 08:00 UTC via GitHub Actions, and this website
            updates immediately after each run completes. Each run analyzes a bounded number of articles
            within a wall-clock budget so results are always published; anything left over is drained by
            smaller off-peak analysis runs throughout the day, so no article is lost between runs. The
            archive preserves all historical daily reports for research and trend analysis.
        </p>
    </div>

{footer_html}
</body>
</html>'''


def generate_all_reports(output_dir: str = "html_output", github_pages_dir: str = None):
    """Generate all HTML reports (current day + archive + how it works)"""
    generator = HTMLReportGenerator(output_dir, github_pages_dir)

    # Generate today's report
    today_file = generator.generate_daily_report()
    print(f"Generated today's report: {today_file}")

    # Generate archive index
    archive_file = generator.generate_archive_index()
    print(f"Generated archive index: {archive_file}")

    # Generate how it works page
    how_it_works_file = generator.generate_how_it_works()
    print(f"Generated how it works page: {how_it_works_file}")

    return today_file, archive_file, how_it_works_file


if __name__ == "__main__":
    generate_all_reports()
