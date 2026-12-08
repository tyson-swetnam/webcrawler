// DuckDB-WASM smoke test for docs/analytics.html.
//
// Loads Parquet fixtures written by the pipeline's own writer
// (make_fixtures.py → python duckdb from constraints.txt) into the SAME
// @duckdb/duckdb-wasm release the page imports from the CDN, then runs every
// query the page issues — read from docs/analytics-queries.js, the module the
// page itself imports — and fails on any error. Catches the python writer
// producing Parquet the browser reader can't decode, and SQL the older wasm
// engine can't run.
//
// Every fixture dir gets its own DuckDB instance. The page picks its views by
// DESCRIBE-probing the files, so the run covers both a current snapshot (with
// the topics columns, themes_daily by topic) and a legacy one written before
// they existed; each case also runs once per topic scope view.
//
// Usage: node smoke.mjs [--allow-empty-scopes] [FIXTURE_DIR ...]
//        (default: ./fixtures/current ./fixtures/legacy, both written by a
//        bare `python make_fixtures.py`). Name a dir `current` or `legacy` to
//        also assert which view path it takes. --allow-empty-scopes is for
//        real snapshots (e.g. a copy of docs/data/), where quantum/robotics
//        may have no rows yet; the generated fixtures always have some.

import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const require = createRequire(import.meta.url);
const duckdb = require("@duckdb/duckdb-wasm/dist/duckdb-node-blocking.cjs");

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "..", "..");
const ARGS = process.argv.slice(2);
const ALLOW_EMPTY_SCOPES = ARGS.includes("--allow-empty-scopes");
const DIR_ARGS = ARGS.filter((a) => !a.startsWith("--"));
const FIXTURE_DIRS = (DIR_ARGS.length
    ? DIR_ARGS
    : [path.join(HERE, "fixtures", "current"), path.join(HERE, "fixtures", "legacy")]
).map((d) => path.resolve(d));
const PAGE = path.join(REPO, "docs", "analytics.html");

const Q = await import(pathToFileURL(path.join(REPO, "docs", "analytics-queries.js")).href);

// ── Guard: the page must use the pinned wasm version and no inline SQL ──
const pkg = JSON.parse(readFileSync(path.join(HERE, "package.json"), "utf8"));
const pinned = pkg.dependencies["@duckdb/duckdb-wasm"];
const html = readFileSync(PAGE, "utf8");
const cdn = html.match(/@duckdb\/duckdb-wasm@([0-9][^/"]*)\//);
const failures = [];
if (!cdn) failures.push("could not find the duckdb-wasm CDN import in analytics.html");
else if (cdn[1] !== pinned) {
    failures.push(`analytics.html loads duckdb-wasm@${cdn[1]} but the smoke test pins ${pinned}; bump package.json`);
}
const installed = JSON.parse(
    readFileSync(path.join(HERE, "node_modules", "@duckdb", "duckdb-wasm", "package.json"), "utf8")
).version;
if (installed !== pinned) failures.push(`installed duckdb-wasm ${installed} != pinned ${pinned} (run npm ci)`);
// Every query must live in analytics-queries.js so this test sees it.
const script = html.slice(html.indexOf('<script type="module">'));
if (/\b(SELECT|DESCRIBE|CREATE\s+(OR\s+REPLACE\s+)?VIEW)\b/.test(script)) {
    failures.push("analytics.html contains inline SQL; move it into docs/analytics-queries.js");
}

if (Object.keys(Q.META_QUERIES).length !== 5) failures.push("expected 5 meta-bar queries");
if (Q.EXAMPLES.length < 8) failures.push(`expected >= 8 example queries, got ${Q.EXAMPLES.length}`);
if (JSON.stringify(Object.keys(Q.SCOPE_VIEW_SQL)) !== JSON.stringify(Q.TOPICS)) {
    failures.push(`SCOPE_VIEW_SQL keys ${Object.keys(Q.SCOPE_VIEW_SQL)} != TOPICS ${Q.TOPICS}`);
}

// The pre-topics header query: topicCounts.ai_total must keep returning it.
const LEGACY_AI_TOTAL_SQL = "SELECT COUNT(*) AS ai_total FROM articles WHERE is_ai_related";

// ── Boot duckdb-wasm the way Node can (blocking bindings, same .wasm) ───
const DIST = path.dirname(require.resolve("@duckdb/duckdb-wasm/dist/duckdb-node-blocking.cjs"));
const bundles = {
    mvp: {
        mainModule: path.join(DIST, "duckdb-mvp.wasm"),
        mainWorker: path.join(DIST, "duckdb-node-mvp.worker.cjs"),
    },
    eh: {
        mainModule: path.join(DIST, "duckdb-eh.wasm"),
        mainWorker: path.join(DIST, "duckdb-node-eh.worker.cjs"),
    },
};

const isView = (sql) => /^\s*CREATE\s+(OR\s+REPLACE\s+)?VIEW/i.test(sql);
const toJson = (rows) => JSON.stringify(rows, (_, v) => (typeof v === "bigint" ? v.toString() : v));
let totalCases = 0;

for (const FIXTURES of FIXTURE_DIRS) {
    const tag = path.basename(FIXTURES);
    const fail = (msg) => failures.push(`[${tag}] ${msg}`);

    const db = await duckdb.createDuckDB(bundles, new duckdb.VoidLogger(), duckdb.NODE_RUNTIME);
    await db.instantiate(() => {});
    const conn = db.connect();
    const version = conn.query("SELECT version() AS v").toArray()[0].toJSON().v;
    console.log(`\n== ${FIXTURES}\nduckdb-wasm ${installed} (engine ${version})`);

    for (const name of ["articles.parquet", "themes_daily.parquet"]) {
        db.registerFileBuffer(name, new Uint8Array(readFileSync(path.join(FIXTURES, name))));
    }

    // Mirrors queryRows() in analytics.html, including the JSON conversion
    // (Arrow decode problems surface there, not in query()).
    const queryRows = (sql) => conn.query(sql).toArray().map((r) => r.toJSON());

    // View selection, exactly as bootstrap() in the page does it.
    let legacy = null;
    try {
        const articlesView = Q.articlesViewSql(queryRows(Q.ARTICLES_COLUMNS_PROBE_SQL));
        const themesView = Q.themesDailyViewSql(queryRows(Q.THEMES_DAILY_COLUMNS_PROBE_SQL));
        legacy = articlesView === Q.ARTICLES_VIEW_LEGACY_SQL;
        const themesLegacy = themesView === Q.THEMES_DAILY_VIEW_LEGACY_SQL;
        if (themesLegacy !== legacy) fail(`articles legacy=${legacy} but themes_daily legacy=${themesLegacy}`);
        // fixtures/current must take the current path and fixtures/legacy the
        // legacy one, or the two runs can't be told apart.
        if (tag === "current" && legacy) fail("current fixture fell back to the legacy views (no topics column?)");
        if (tag === "legacy" && !legacy) fail("legacy fixture picked the current views");
        console.log(`views: ${legacy ? "legacy (topics shim)" : "current"}`);
        queryRows(articlesView);
        queryRows(themesView);
    } catch (e) {
        fail(`view setup: ${e.message || e}`);
        conn.close();
        continue;
    }

    // [name, sql, minRows] — minRows > 0 where the fixtures guarantee data, so
    // a broken filter (e.g. a date window that never matches) also fails.
    const cases = [
        ...Object.entries(Q.META_QUERIES).map(([k, sql]) => [`meta: ${k}`, sql, 1]),
        ["panel: themes over time (themes_daily)", Q.THEMES_OVER_TIME_DAILY_SQL, 1],
        ["panel: themes over time (articles scan)", Q.THEMES_OVER_TIME_ARTICLES_SQL, 1],
        ["panel: impact distribution", Q.IMPACT_DISTRIBUTION_SQL, 1],
        ["panel: university leaderboard", Q.UNIVERSITY_LEADERBOARD_SQL, 1],
        ["panel: articles per day", Q.ARTICLES_PER_DAY_SQL, 1],
        // EXAMPLES[0] is the SQL playground's default query.
        ...Q.EXAMPLES.map((ex, i) => [`example ${i}: ${ex.label}`, ex.sql, 1]),
    ];

    // Each case once per topic scope (the scope only replaces `scoped`, so
    // the panels must not depend on which one is active).
    for (const topic of Q.TOPICS) {
        // The legacy shim only yields ['ai'] / [], so quantum and robotics
        // scopes are legitimately empty there.
        const scopeMin = (legacy || ALLOW_EMPTY_SCOPES) && (topic === "quantum" || topic === "robotics") ? 0 : 1;
        const scopeCases = [
            [`scope view: ${topic}`, Q.SCOPE_VIEW_SQL[topic], 0],
            [`scope rows: ${topic}`, "SELECT * FROM scoped LIMIT 5", scopeMin],
            ...cases,
        ];
        for (const [name, sql, minRows] of scopeCases) {
            totalCases++;
            const label = `[${topic}] ${name}`;
            try {
                const rows = queryRows(sql);
                toJson(rows);
                if (!isView(sql) && rows.length < minRows) {
                    fail(`${label}: expected >= ${minRows} rows, got ${rows.length}`);
                    console.log(`FAIL  ${label} (${rows.length} rows)`);
                } else if (topic === "all") {
                    console.log(`ok    ${label}${isView(sql) ? "" : ` (${rows.length} rows)`}`);
                }
            } catch (e) {
                fail(`${label}: ${e.message || e}`);
                console.log(`FAIL  ${label}: ${e.message || e}`);
            }
        }
    }
    console.log(`(${Q.TOPICS.length} scopes x ${cases.length + 2} cases; non-"all" scopes print failures only)`);

    try {
        // Schema sanity: the columns the page relies on must decode with the
        // types it expects (themes/topics lists, published_date a date), and
        // the legacy shim must present the same shape as a current file.
        const types = Object.fromEntries(
            queryRows("DESCRIBE SELECT * FROM articles").map((r) => [r.column_name, r.column_type])
        );
        for (const [col, want] of [
            ["themes", "VARCHAR[]"],
            ["published_date", "DATE"],
            ["is_ai_related", "BOOLEAN"],
            ["topics", "VARCHAR[]"],
            ["topics_source", "VARCHAR"],
        ]) {
            if (types[col] !== want) fail(`articles.${col}: expected ${want}, got ${types[col]}`);
        }
        const cols = queryRows("DESCRIBE SELECT * FROM themes_daily").map((r) => r.column_name);
        if (toJson(cols) !== toJson(["date", "topic", "theme", "n"])) {
            fail(`themes_daily columns ${cols}, expected date, topic, theme, n`);
        }

        // Header number unchanged: topicCounts.ai_total == the old aiTotal.
        const [counts] = queryRows(Q.META_QUERIES.topicCounts);
        const [{ ai_total: oldAi }] = queryRows(LEGACY_AI_TOTAL_SQL);
        if (String(counts.ai_total) !== String(oldAi)) {
            fail(`topicCounts.ai_total ${counts.ai_total} != legacy aiTotal ${oldAi}`);
        }
        // Scoped views agree with topicCounts.
        for (const [topic, col] of [["ai", null], ["quantum", "quantum_total"], ["robotics", "robotics_total"], ["all", "in_scope_total"]]) {
            queryRows(Q.SCOPE_VIEW_SQL[topic]);
            const [{ n }] = queryRows("SELECT COUNT(*) AS n FROM scoped");
            if (col && String(n) !== String(counts[col])) fail(`scope ${topic}: ${n} rows != topicCounts.${col} ${counts[col]}`);
            console.log(`scope ${topic}: ${n} rows`);
        }
        // is_ai_related == ('ai' in topics) whenever topics is a list.
        const [{ bad }] = queryRows(
            "SELECT COUNT(*) AS bad FROM articles WHERE topics IS NOT NULL AND is_ai_related IS DISTINCT FROM list_contains(topics, 'ai')"
        );
        if (Number(bad) !== 0) fail(`${bad} rows break is_ai_related == list_contains(topics, 'ai')`);

        // The themes chart reads only topic='ai' rows from themes_daily, so
        // it must match the articles-scan fallback exactly (no 'all' or
        // other-topic rows leaking in, no double counting).
        const daily = toJson(queryRows(Q.THEMES_OVER_TIME_DAILY_SQL));
        const scan = toJson(queryRows(Q.THEMES_OVER_TIME_ARTICLES_SQL));
        if (daily !== scan) fail("themes over time: themes_daily (topic='ai') differs from the articles scan");
    } catch (e) {
        fail(`schema/consistency checks: ${e.message || e}`);
    }

    conn.close();
}

if (failures.length) {
    console.error(`\n${failures.length} failure(s):`);
    for (const f of failures) console.error(`  - ${f}`);
    process.exit(1);
}
console.log(`\nAll ${totalCases} analytics query runs passed across ${FIXTURE_DIRS.length} fixture dir(s).`);
