// SQL issued by analytics.html against the DuckDB-WASM views `articles`
// (docs/data/articles.parquet) and `themes_daily` (themes_daily.parquet).
//
// Kept in one ES module so the page and the CI smoke test
// (tests/wasm_smoke/smoke.mjs) run the exact same strings: the smoke test
// loads freshly written Parquet fixtures into the pinned duckdb-wasm build
// and fails if any of these queries errors. Add every new query here, not
// inline in the page.

export const ARTICLES_VIEW_SQL = "CREATE VIEW articles AS SELECT * FROM 'articles.parquet'";
export const THEMES_DAILY_VIEW_SQL = "CREATE VIEW themes_daily AS SELECT * FROM 'themes_daily.parquet'";

// ── Pre-canned example queries ──────────────────────────────────────
export const EXAMPLES = [
    {
        label: "Top themes overall",
        sql: `SELECT theme, COUNT(*) AS articles
FROM (SELECT UNNEST(themes) AS theme FROM articles WHERE is_ai_related)
GROUP BY 1
ORDER BY 2 DESC;`
    },
    {
        label: "Top themes — last 30 days",
        sql: `SELECT theme, COUNT(*) AS articles
FROM (
  SELECT UNNEST(themes) AS theme
  FROM articles
  WHERE is_ai_related
    AND published_date >= CURRENT_DATE - INTERVAL 30 DAY
)
GROUP BY 1
ORDER BY 2 DESC;`
    },
    {
        label: "Theme trend — weekly counts",
        sql: `SELECT
  date_trunc('week', published_date) AS week,
  theme,
  COUNT(*) AS articles
FROM (
  SELECT published_date, UNNEST(themes) AS theme
  FROM articles
  WHERE is_ai_related
    AND published_date >= CURRENT_DATE - INTERVAL 90 DAY
)
GROUP BY 1, 2
ORDER BY 1 DESC, 3 DESC;`
    },
    {
        label: "Top universities — last 30 days",
        sql: `SELECT university_name, COUNT(*) AS articles
FROM articles
WHERE is_ai_related
  AND published_date >= CURRENT_DATE - INTERVAL 30 DAY
  AND university_name IS NOT NULL
  AND university_name != ''
GROUP BY 1
ORDER BY 2 DESC
LIMIT 20;`
    },
    {
        label: "Editorial picks — most recent",
        sql: `SELECT
  editorial_pick_rank AS rank,
  editorial_impact_category AS category,
  university_name AS university,
  title,
  url
FROM articles
WHERE editorial_pick_rank IS NOT NULL
ORDER BY editorial_picked_at DESC, editorial_pick_rank ASC
LIMIT 50;`
    },
    {
        label: "Impact-score leaders",
        sql: `SELECT
  university_name,
  title,
  ROUND(impact_scientific, 1) AS sci,
  ROUND(impact_financial, 1) AS fin,
  ROUND(impact_partnership, 1) AS part,
  ROUND((impact_scientific + impact_financial + impact_partnership) / 3, 2) AS composite
FROM articles
WHERE is_ai_related AND impact_scientific IS NOT NULL
ORDER BY composite DESC
LIMIT 30;`
    },
    {
        label: "Theme co-occurrence (which themes appear together)",
        sql: `WITH theme_pairs AS (
  SELECT a AS theme_a, b AS theme_b
  FROM articles, UNNEST(themes) AS t1(a), UNNEST(themes) AS t2(b)
  WHERE a < b
)
SELECT theme_a, theme_b, COUNT(*) AS together
FROM theme_pairs
GROUP BY 1, 2
ORDER BY 3 DESC
LIMIT 25;`
    },
    {
        label: "Universities heaviest in a single theme",
        sql: `SELECT
  university_name,
  theme,
  COUNT(*) AS articles
FROM (
  SELECT university_name, UNNEST(themes) AS theme
  FROM articles
  WHERE is_ai_related AND university_name IS NOT NULL AND university_name != ''
)
GROUP BY 1, 2
ORDER BY 3 DESC
LIMIT 30;`
    },
];

// ── Meta bar (each returns exactly one row) ─────────────────────────
export const META_QUERIES = {
    total: "SELECT COUNT(*) AS total FROM articles",
    aiTotal: "SELECT COUNT(*) AS ai_total FROM articles WHERE is_ai_related",
    universities: "SELECT COUNT(DISTINCT university_name) AS unis FROM articles WHERE university_name IS NOT NULL AND university_name != ''",
    dateRange: "SELECT MIN(published_date) AS first, MAX(published_date) AS last FROM articles WHERE published_date IS NOT NULL",
    picks: "SELECT COUNT(*) AS picks FROM articles WHERE editorial_pick_rank IS NOT NULL",
};

// ── Themes over time: pre-aggregate path and articles-scan fallback ──
export const THEMES_OVER_TIME_DAILY_SQL = `
            SELECT
              date_trunc('week', date)::DATE AS week,
              theme,
              SUM(n)::INT AS n
            FROM themes_daily
            WHERE date >= CURRENT_DATE - INTERVAL 90 DAY
            GROUP BY 1, 2
            ORDER BY 1, 2
        `;

export const THEMES_OVER_TIME_ARTICLES_SQL = `
            SELECT
              date_trunc('week', published_date)::DATE AS week,
              theme,
              COUNT(*)::INT AS n
            FROM (
              SELECT published_date, UNNEST(themes) AS theme
              FROM articles
              WHERE is_ai_related
                AND published_date >= CURRENT_DATE - INTERVAL 90 DAY
                AND themes IS NOT NULL
            )
            GROUP BY 1, 2
            ORDER BY 1, 2
        `;

export const IMPACT_DISTRIBUTION_SQL = `
            SELECT
              editorial_impact_category AS category,
              COUNT(*)::INT AS n
            FROM articles
            WHERE editorial_pick_rank IS NOT NULL AND editorial_impact_category IS NOT NULL
            GROUP BY 1
            ORDER BY 2 DESC
        `;

export const UNIVERSITY_LEADERBOARD_SQL = `
            SELECT
              university_name AS university,
              COUNT(*)::INT AS articles,
              COUNT(*) FILTER (WHERE editorial_pick_rank IS NOT NULL)::INT AS picks
            FROM articles
            WHERE is_ai_related
              AND published_date >= CURRENT_DATE - INTERVAL 30 DAY
              AND university_name IS NOT NULL AND university_name != ''
            GROUP BY 1
            ORDER BY articles DESC
            LIMIT 20
        `;

export const ARTICLES_PER_DAY_SQL = `
            SELECT published_date::DATE AS day, COUNT(*)::INT AS n
            FROM articles
            WHERE is_ai_related
              AND published_date >= CURRENT_DATE - INTERVAL 60 DAY
            GROUP BY 1
            ORDER BY 1
        `;
