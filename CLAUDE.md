# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

AI University News Crawler — a Python application that crawls 380+ university, national-laboratory, and research-facility news sites for AI-related content, analyzes articles with Claude (via the Claude Code CLI, authenticated with a Claude Max subscription — no API keys), and publishes a daily static website to GitHub Pages.

**Live site:** https://tyson-swetnam.github.io/webcrawler

## Running the Crawler

There is only ONE production entry point:

```bash
source venv/bin/activate && python -m crawler
```

This runs the complete pipeline:
1. Scrapy crawl of university news sites (three parallel subprocess groups to avoid Twisted/asyncio conflict): front pages + RSS feeds + sitemaps (config, robots.txt, /sitemap.xml)
2. Content extraction via Trafilatura, with htmldate + discovery-channel date fallbacks (undated articles are excluded)
3. Deduplication via SHA-256 URL/content hashing against PostgreSQL
4. Batched Claude analysis via the Claude Code CLI (~15 articles/prompt, structured JSON output: relevance, summary, key points, themes, impact scores)
5. Editorial curation — Claude picks up to 10 Top News stories from the last 7 days (one structured CLI call), persisted to `docs/data/top_news.json`
6. Parquet snapshot — full history exported to `docs/data/articles.parquet` + pre-aggregated `themes_daily.parquet` for the analytics dashboard
7. HTML report generation to both `output/` and `docs/`, plus a Pagefind full-text search index (`docs/pagefind/`)
8. Optional Slack/email notifications (disabled by default)

Debug a single university:
```bash
source venv/bin/activate && scrapy crawl university_news -a start_urls='["https://news.stanford.edu"]'
```

### AI Backend (Claude Max subscription)

Analysis calls go through `claude -p --output-format json --json-schema` (headless Claude Code CLI). Auth is the `CLAUDE_CODE_OAUTH_TOKEN` env var created with `claude setup-token` (~1-year lifetime). There are NO `ANTHROPIC_API_KEY`/`OPENAI_API_KEY` settings anymore.

- `crawler/ai/claude_cli.py` — low-level runner; raises `ClaudeQuotaExhausted` when the subscription window is used up (hard stop, not a 429)
- `crawler/ai/claude_code_analyzer.py` — batches `AI_ARTICLES_PER_PROMPT` (15) articles per message; failed/skipped articles keep `last_analyzed = NULL` so the next run resumes them
- `AI_MESSAGE_BUDGET` (400) soft-caps subscription messages per run
- `MAX_PIPELINE_MINUTES` (75 default, 70 in CI) wall-clock-caps crawl+analysis so the Parquet export and site publish always run before the CI step timeout; leftovers resume later
- `ANALYZE_ONLY=true` skips crawling and only drains the stored backlog (used by the Backlog Analyzer workflow)
- Never pass `--bare` to the CLI — it skips OAuth token reads

### Automated Execution

- **GitHub Actions is the production scheduler**: `.github/workflows/daily-crawler.yml` runs at 08:00 UTC (01:00 MST — kept off the owner's working hours because CI shares their Claude Max usage window), uses ephemeral PostgreSQL (hydrated from `docs/data/articles.parquet` on the `website` branch), installs a pinned Claude Code CLI, live-probes subscription auth in preflight (fast-fail on a bad/expired token), and publishes the site into `website:/docs` — the folder GitHub Pages serves — with rebase+retry. Per-run brakes (`MAX_ARTICLES_PER_RUN=1000`, `MAX_PIPELINE_MINUTES=70`) stop analysis early enough that the export/publish steps always beat the 90-minute step timeout. Requires the `CLAUDE_CODE_OAUTH_TOKEN` repository secret.
- **Backlog draining**: `.github/workflows/backlog-processor.yml` ("Backlog Analyzer") runs crawl-free `ANALYZE_ONLY` chunks (~1,500 articles) at 03:00/13:00 UTC and re-triggers itself via `workflow_dispatch` (bounded by a `remaining_runs` budget) while backlog remains — but stops chaining during 14:00–23:00 UTC (MST workday) or when a daily crawl is queued (GitHub keeps only one pending run per concurrency group, so a chain link would cancel it). Both workflows share the `website-publish` concurrency group so they queue instead of racing pushes to the `website` branch.
- **Archive backfill**: `.github/workflows/backfill-archive.yml` ("Archive Backfill", manual dispatch only) recovers from crawler outages: it crawls/analyzes with a wide `MAX_ARTICLE_AGE_DAYS` window derived from a `start_date` input (so the 30-day filter doesn't exclude gap articles), self-chains like the Backlog Analyzer, and runs `scripts/regenerate_all_archives.py` to rebuild per-publication-date archive pages and the Pagefind index.
- **Seeding published state**: every workflow runs `scripts/seed_from_website.sh` before the pipeline. CI checks out `main`, whose committed `docs/` is a stale snapshot from the old self-hosted runs, so the script restores `docs/data/*` **and the full `docs/archive/` page set** from the `website` branch. Without the archive seeding the regenerated index only lists the months committed to `main` — the failure that hid April–July 2026 while those pages were live.
- **Manual dispatches are dry runs unless `publish=true`**: all three workflows take a boolean `publish` input (default false) that gates every push to `website` and every self-chain dispatch; scheduled runs always publish and chain links pass `publish=true`. A dry run still spends Claude quota. Use it for experiments; never test `github.event.inputs.publish` (the string `'false'` is truthy) — use `inputs.publish`.
- **PR checks**: `.github/workflows/tests.yml` runs `pytest tests/` and `tests/wasm_smoke/` — a Node test that loads fixtures written by the pipeline's own Parquet writer into `@duckdb/duckdb-wasm@1.29.0` (the exact version `docs/analytics.html` loads) and runs every dashboard query from `docs/analytics-queries.js`. Keep dashboard SQL in that module, not inline in the page; bump the pin in `tests/wasm_smoke/package.json` together with the CDN import.
- GitHub Actions is the only scheduler. The old self-hosted systemd/cron runner was decommissioned in July 2026 and its deployment files removed.

## Development Setup

```bash
python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt -c constraints.txt
npm install -g @anthropic-ai/claude-code && claude setup-token
cp .env.example .env  # Edit with DATABASE_URL and CLAUDE_CODE_OAUTH_TOKEN
```

### Code Quality

```bash
black crawler/       # Format
flake8 crawler/      # Lint
mypy crawler/        # Type check
```

### Testing

```bash
pytest tests/        # unit tests (CLI/quota, analyzer, editor, parquet store, spider, classifier, workflows)
pytest tests/test_editor_and_themes.py::test_validate_picks_caps_and_defaults_category   # single test
pytest tests/ -k source_health                                                          # by keyword
```

Unit tests need no Postgres or Claude CLI: `tests/conftest.py` sets a dummy `DATABASE_URL` before import, because `crawler.config.settings` instantiates the global `Settings()` at import time. CI uses Python 3.11. Root-level `test_*.py` files, if present, are untracked ad-hoc scripts, not part of the suite. `tests/test_workflows.py` asserts workflow invariants (publish guard, pinned Pagefind, `.nojekyll`).

`tests/test_topics_postgres.py` covers JSONB behaviour that SQLite can't (metadata reassignment surviving commit, the `in_scope()` filter). It skips unless `TEST_POSTGRES_URL` is set; CI provides a postgres:15 service. Locally: `docker run --rm -d -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:15` then `TEST_POSTGRES_URL=postgresql://postgres:test@localhost:55432/postgres pytest tests/test_topics_postgres.py`.

Dashboard smoke test (needs Node):
```bash
(cd tests/wasm_smoke && npm ci) && venv/bin/python tests/wasm_smoke/make_fixtures.py && (cd tests/wasm_smoke && node smoke.mjs)
```

Ad-hoc test scripts are in `scripts/`:
- `scripts/test_notifications.py` — test Slack/email delivery
- `scripts/test_html_generator.py` — test HTML generation
- `scripts/test_database.sh` — verify DB connectivity

### Database

Tables are created by `Base.metadata.create_all()` in `DatabaseManager.create_tables()`. Alembic is configured but the `migrations/versions/` directory is empty. A raw SQL schema is available at `scripts/schema.sql`.

```bash
# Manual setup (alternative to scripts/setup_database.sh)
sudo -u postgres psql -c "CREATE DATABASE ai_news_crawler; CREATE USER crawler WITH PASSWORD 'pw'; GRANT ALL PRIVILEGES ON DATABASE ai_news_crawler TO crawler;"
```

## Architecture

### Pipeline Flow (`crawler/__main__.py`)

`cli()` → `asyncio.run(main())`:

1. **Hydrate**: ephemeral Postgres is seeded from `docs/data/articles.parquet` (deduped by `(url_id, content_hash)`)
2. **Crawl**: `run_crawl_with_analysis()` spawns three spider subprocess groups (peer/r1/facilities); success requires ≥2 of 3 groups
3. **Analyze incrementally**: `ClaudeCodeAnalyzer.batch_analyze()` processes articles while the crawl runs; `drain_unanalyzed()` catches stragglers afterwards. Analysis stops cleanly at the `max_pipeline_minutes` wall-clock deadline or the `max_articles_per_run` cap so later phases always run; `analyze_only` mode skips the crawl entirely (Backlog Analyzer). Zero analyses with pending articles fails the run, unless the stop was expected (quota, deadline, cap)
4. **Source health**: per-group `spider_health_<group>.json` reports merge into `docs/data/source_health.json`; domains failing 7 consecutive runs are auto-disabled and listed on `docs/source-health.html`
5. **Curate**: `EditorialCurator.curate_top_news()` ranks the top ~50 candidates (last 7 days, by composite impact score) and has Claude pick ≤10 Top News stories with editorial notes and impact categories; snapshot saved to `docs/data/top_news.json` so the tab survives empty runs. Curation runs once *before* analysis (on already-analyzed articles) so a quota-exhausting analysis phase can't leave the run without picks, and is retried afterwards only if new in-scope articles were analyzed (`_count_new_relevant_articles`)
6. **Snapshot**: `ParquetStore.export_from_postgres()` writes `docs/data/articles.parquet` (editorial picks stamped on; latest analysis per article chosen with a `row_number()` window — a correlated `IN … LIMIT 1` subquery here once took 46–84 min and caused most run timeouts, so keep it set-based), plus `export_themes_daily()` → `themes_daily.parquet` (`date, topic, theme, n`; per-topic rows plus `topic='all'` rows that count each in-scope article once — always filter on `topic`, or sums double-count)
7. **Export**: `LocalExporter.export_all()` writes JSON/CSV/HTML/TXT to `output/`
8. **Website**: `HTMLReportGenerator` renders the static site to both `output/` and `docs/`; `_heal_archive_pages()` fills in day pages for any date that has stored articles but no page (the archive index is a scan of `docs/archive/*.html`, so a missing page = an invisible day); per-article search stubs are indexed with the `pagefind` CLI into `docs/pagefind/`
9. **Notify**: optional Slack/email daily reports

### Key Modules

| Module | Purpose |
|--------|---------|
| `crawler/__main__.py` | Entry point, pipeline orchestration |
| `crawler/config/settings.py` | Pydantic Settings, all config from `.env`. Global instance: `from crawler.config.settings import settings`. `_institution_entries()` emits one entry per verified news source (primary + ai_tag + secondary, capped 3/institution) |
| `crawler/config/scrapy_defaults.py` | The single Scrapy settings dict shared by the spider and subprocess launcher |
| `crawler/spiders/university_spider.py` | Scrapy spider. Discovery = front page + RSS (with pubDate freshness) + sitemaps (lastmod-filtered, index recursion). RSS autodiscovery from `<link rel=alternate>` → `docs/data/discovered_feeds.json`. Undated articles excluded |
| `crawler/ai/claude_cli.py` | Headless Claude Code CLI runner (subscription auth), quota detection, preflight |
| `crawler/ai/claude_code_analyzer.py` | `ClaudeCodeAnalyzer` — batched structured-output analysis, resumable on quota exhaustion |
| `crawler/ai/editor.py` | `EditorialCurator` — Top News picks via one structured CLI call |
| `crawler/ai/themes.py` | Closed-vocabulary theme taxonomy helpers (`themes.json` v2, 36 theme ids, each with a `topics` list; `validate_themes(raw, topics)` keeps `frontier_ai` first and only logs off-topic themes) |
| `crawler/ai/topics.py` | Topic model (`ai`/`quantum`/`robotics`, from `topics.json`). `article_metadata['topics']`: NULL = unlabelled, `[]` = out of scope. `set_topics()` is the only writer — it reassigns the JSONB dict (not mutable-tracked) and keeps `is_ai_related == ('ai' in topics)`. Exported as parquet `topics VARCHAR[]` + `topics_source`; `crawler/db/filters.py` `in_scope()` (SQL) and `topics.is_in_scope()` (Python) are the visibility predicates |
| `crawler/storage/parquet_store.py` | `ParquetStore` — durable Parquet source of truth (`articles.parquet`, `themes_daily.parquet`), bi-directional Postgres sync, stable hash-derived ids. `pending_content` carries full text for unanalyzed articles only, so the backlog survives ephemeral CI databases |
| `crawler/db/models.py` | SQLAlchemy ORM: `URL`, `Article`, `AIAnalysis`, `NotificationSent`, `HostCrawlState` |
| `crawler/db/session.py` | `DatabaseManager` — connection pooling, `create_tables()`, session management |
| `crawler/extractors/content.py` | `ContentExtractor` (Trafilatura wrapper) |
| `crawler/utils/source_health.py` | Rolling per-domain health, auto-disable/probe policy, HTML report |
| `crawler/utils/html_generator.py` | `HTMLReportGenerator` — renders the static website (tabbed dense-list layout, Top News, archive, Pagefind search stubs, How It Works page) |
| `crawler/utils/university_classifier.py` | `UniversityClassifier` — classifies articles into peer/r1/hpc/national_lab/global (priority: national_lab > hpc > peer > global > r1) |
| `crawler/utils/university_name_mapper.py` | Maps hostnames to canonical university names (uses `universities.json`) |
| `crawler/utils/local_exporter.py` | JSON/CSV/HTML/TXT export to `output/` |
| `crawler/utils/deduplication.py` | SHA-256 URL/content hashing. `BloomFilter` class exists but is unused; dedup is DB-backed |
| `crawler/notifiers/slack.py` | Slack Block Kit notifications (max 10 articles) |
| `crawler/notifiers/email.py` | SMTP HTML+text email via SSL or TLS |

### University Source Configuration

Sources are split across multiple JSON files in `crawler/config/`:
- `peer_institutions.json` (27 sources) — top-tier: MIT, Stanford, CMU, etc.
- `r1_universities.json` (186 sources) — Carnegie R1 universities
- `major_facilities.json` (10 sources) — HPC & research centers
- `national_laboratories.json` (54 sources) — national labs: Argonne, Los Alamos, NIST, etc.
- `global_institutions.json` (102 sources) — international institutions

`settings.university_source_type = "all"` loads all five. Sources use schema v3.0.0 with `news_sources` arrays. Every entry with `verified: true` is crawled (primary + ai_tag + secondary, up to 3 per institution). RSS feeds are preferred over HTML when `USE_RSS_FEEDS=True`. One-off verification artifacts live in `archive/config/`.

### AI Analysis (actual behavior)

Coverage is three **topics**: `ai`, `quantum`, `robotics` (`crawler/config/topics.json`, multi-label). Single provider: Claude via the Claude Code CLI (`settings.claude_code_model`, default alias `sonnet`). One batched prompt covers ~15 articles and returns a JSON array validated against a schema: `topics` (0–3 topic ids; `[]` = out of scope), `confidence` (0–1, stored as `ai_confidence_score`), `summary`, `key_points` (≤5), `relevance_score` (1–10, significance within its topic(s)), `themes` (1–5 ids validated against `crawler/config/themes.json`), and `impact_scores` (`scientific`/`financial`/`partnership`, each 1–10). The model no longer outputs `is_ai_related`: the consensus dict still carries it, **derived** as `'ai' in topics`, and `_store_batch` writes topics via `set_topics(article, consensus["topics"], "analysis")` (falling back to `["ai"] if is_ai_related else []` if a consensus lacks `topics`). Themes and impact scores are stored on `article_metadata` so they flow into the Parquet snapshot. Results are written to the same `ai_analyses` columns as before; `openai_*`/`gemini_*` columns remain NULL for new rows.

- **Themes** (`themes.json` v2, 36 ids): each theme lists its `topics`. AI-only themes (the original AI set plus `frontier_ai`), quantum themes (`quantum_computing`, `quantum_algorithms`, `quantum_networking`, `quantum_sensing`, `post_quantum_crypto`, `quantum_materials`, `general_quantum`), robotics themes (`robotics` = "Robotics (general)", `medical_robotics`, `field_robotics`, `soft_robotics`, `industrial_robotics`, `human_robot_interaction`), AI+robotics (`autonomous_vehicles`, `embodied_ai`), and cross-topic themes listing all three (`ai_policy` = "Policy & Governance", `hpc_systems`, `ai_partnerships`, `ai_funding`, `ai_workforce`). No existing id was renamed. `docs/analytics.html` `THEME_LABELS` must match the labels in `themes.json` (`tests/test_pipeline_scope.py` checks it).
- **`frontier_ai`** ("Frontier AI & Superintelligence") is the editorial focus tag: AGI/ASI, frontier-model capabilities/scaling, alignment and control, catastrophic risk, frontier governance — not routine LLM applications. Rows with it get a FRONTIER badge and `frontier: true` in the Top News snapshot.
- **Visibility**: never filter on `is_ai_related == True` to decide what to show. Use `crawler.db.filters.in_scope()` in SQL (analyzed AND (`is_ai_related` OR topics ∩ {quantum, robotics})) and `crawler.ai.topics.is_in_scope(article)` for ORM object lists (notifications). AI-only consumers (the dashboard's AI charts, `crawler/scripts/backfill_themes.py`) keep `is_ai_related` deliberately.
- **Naming caveat**: in the render dicts built by `html_generator._fetch_articles_for_date`, the key `'topics'` means **key points** (legacy name, rendered as pills). The topic ids live in `'fields'` (plus `'themes'` and a `'frontier'` bool), and the HTML uses "field" too: rows carry `data-field="ai robotics"` / `data-frontier="1"`, and the field bar uses `.field-btn[data-field-filter]`. Elsewhere (`_editorial_candidates`, notifier/exporter report dicts, parquet) `topics` means topic ids.
- **Exports**: notifier/exporter report dicts carry `topics` (topic ids); the local CSV has a comma-joined `topics` column and the text summary counts in-scope articles alongside AI ones.

A separate `EditorialCurator` call (`crawler/ai/editor.py`) selects Top News: candidates from the last 7 days are ranked by composite impact score (top 50), and one structured prompt returns ≤10 picks with `rank`, `editorial_note`, and an `impact_category` from: Scientific Breakthrough, Major Funding, Strategic Partnership, Policy Impact.

### Website Generation

`HTMLReportGenerator` produces a static site with:
- **Tabbed dense-list layout** on the front page: Top News | All | Peer | R1 | HPC | Labs | Global, with per-category color dots, an inline filter box, expandable rows (summary + topic pills), and a 25-row "show more" cap per tab
- **Field bar** (All · AI · Quantum · Robotics) above the tabs, shown when at least two fields have rows; topic badges (`.field-badge-<id>`) and a FRONTIER badge per row. The AI badge is deliberately omitted on pages where fewer than two topics have rows (an AI-only page would label every row "AI"; `_render_field_badges(show_ai=multi_field)`, rows and Top News alike) and is hidden under 640px; Quantum/Robotics/FRONTIER badges always render
- **Top News tab**: editorial picks with rank, impact badge, and editorial note; falls back to the persisted snapshot `docs/data/top_news.json` when the current run has no picks. Snapshot picks carry `fields` (topic ids) and `frontier`; readers default them to `["ai"]` / `false`, and both writers (`HTMLReportGenerator.save_top_news_snapshot`, `__main__._save_top_news_snapshot`) must write them because archive regeneration renders `index.html` from the snapshot
- Classification via `UniversityClassifier` fuzzy-matching against source JSON files (priority: national_lab > hpc > peer > global > r1; default r1)
- **Dual output**: writes to both `output/` (local) and `docs/` (GitHub Pages, committed to `website` branch)
- Pages: `index.html` (in-scope articles from the last 5 days), `archive/YYYY-MM-DD.html` (daily), `archive/index.html` (file-scan based, monthly grouping, Pagefind search UI + popular-topic pills), `how_it_works.html` (regenerated every run), `source-health.html`
- `analytics.html` is a **static, hand-maintained page** (not generated) — a DuckDB-WASM dashboard that queries `data/articles.parquet` + `data/themes_daily.parquet` in the browser: themes over time, impact-category distribution, university leaderboard, articles per day, and an SQL playground
- **Search**: `generate_search_stubs()` emits per-article HTML stubs that the `pagefind` CLI indexes into `docs/pagefind/` (filters: category, university, `theme` = theme labels, `topic` = topic badges AI/Quantum/Robotics, date). The theme facet was renamed `topic` → `theme` in PR2+3. The archive search UI opens the `topic` and `category` filters (`theme` is available in the filter panel); the popular-theme pills run a full-text search on the theme label (`searchTheme()`), because Pagefind UI 1.x won't search on filters alone. Pills always include taxonomy labels; non-taxonomy names are capped at 40 chars
- Styling: DM Sans (Google Fonts), light minimal design with CSS custom properties, responsive

### Database Tables

- **urls**: URL tracking, SHA-256 `url_hash`, crawl status, content change detection via `content_hash`
- **articles**: Extracted content, `is_ai_related` boolean, `ai_confidence_score`, `university_name`, JSONB `article_metadata` (includes `topics`, `topics_source`, `themes`, `impact_scores`, `date_estimated`, `discovered_via`)
- **ai_analyses**: Provider results + consensus summary (Claude-only going forward)
- **notifications_sent**: Delivery log per channel
- **host_crawl_state**: Per-domain crawl delays, `blocked_until`

Unique constraint on articles: `(url_id, content_hash)` enables detecting content updates at same URL.

## Output Directories

- `output/` — local output (gitignored): results JSON, CSV exports, HTML reports, per-group `spider_health_*.json`
- `docs/` on `main` is the template copied over `website:docs/` on every run (`cp -r docs/*`), so hand-maintained pages like `analytics.html` are edited on `main`. But `main`'s `docs/data/*` and generated pages are stale — the live data lives only on `origin/website` (read it with `git show origin/website:docs/data/<file>`); CI seeds `docs/data/` from there before each run.
- `docs/` — GitHub Pages (committed to `website` branch): `index.html`, `analytics.html`, `how_it_works.html`, `source-health.html`, `archive/`, `pagefind/` (search index), `data/` (`articles.parquet`, `themes_daily.parquet`, `top_news.json`, `source_health.json`, `discovered_feeds.json`)
