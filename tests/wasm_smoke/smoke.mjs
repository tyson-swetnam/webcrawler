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
// Usage: node smoke.mjs [FIXTURE_DIR]   (default: ./fixtures)

import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const require = createRequire(import.meta.url);
const duckdb = require("@duckdb/duckdb-wasm/dist/duckdb-node-blocking.cjs");

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "..", "..");
const FIXTURES = path.resolve(process.argv[2] || path.join(HERE, "fixtures"));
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
if (/\b(SELECT|CREATE\s+VIEW)\b/.test(script)) {
    failures.push("analytics.html contains inline SQL; move it into docs/analytics-queries.js");
}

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
const db = await duckdb.createDuckDB(bundles, new duckdb.VoidLogger(), duckdb.NODE_RUNTIME);
await db.instantiate(() => {});
const conn = db.connect();
const version = conn.query("SELECT version() AS v").toArray()[0].toJSON().v;
console.log(`duckdb-wasm ${installed} (engine ${version}); fixtures: ${FIXTURES}`);

for (const name of ["articles.parquet", "themes_daily.parquet"]) {
    db.registerFileBuffer(name, new Uint8Array(readFileSync(path.join(FIXTURES, name))));
}

// Mirrors queryRows() in analytics.html, including the JSON conversion
// (Arrow decode problems surface there, not in query()).
const queryRows = (sql) => conn.query(sql).toArray().map((r) => r.toJSON());

// [name, sql, minRows] — minRows > 0 where the fixtures guarantee data, so
// a broken filter (e.g. a date window that never matches) also fails.
const cases = [
    ["view: articles", Q.ARTICLES_VIEW_SQL, 0],
    ["view: themes_daily", Q.THEMES_DAILY_VIEW_SQL, 0],
    ...Object.entries(Q.META_QUERIES).map(([k, sql]) => [`meta: ${k}`, sql, 1]),
    ["panel: themes over time (themes_daily)", Q.THEMES_OVER_TIME_DAILY_SQL, 1],
    ["panel: themes over time (articles scan)", Q.THEMES_OVER_TIME_ARTICLES_SQL, 1],
    ["panel: impact distribution", Q.IMPACT_DISTRIBUTION_SQL, 1],
    ["panel: university leaderboard", Q.UNIVERSITY_LEADERBOARD_SQL, 1],
    ["panel: articles per day", Q.ARTICLES_PER_DAY_SQL, 1],
    // EXAMPLES[0] is the SQL playground's default query.
    ...Q.EXAMPLES.map((ex, i) => [`example ${i}: ${ex.label}`, ex.sql, 1]),
];

if (Object.keys(Q.META_QUERIES).length !== 5) failures.push("expected 5 meta-bar queries");
if (Q.EXAMPLES.length < 8) failures.push(`expected >= 8 example queries, got ${Q.EXAMPLES.length}`);

for (const [name, sql, minRows] of cases) {
    try {
        const rows = queryRows(sql);
        JSON.stringify(rows, (_, v) => (typeof v === "bigint" ? v.toString() : v));
        const isView = /^\s*CREATE\s+VIEW/i.test(sql);
        if (!isView && rows.length < minRows) {
            failures.push(`${name}: expected >= ${minRows} rows, got ${rows.length}`);
            console.log(`FAIL  ${name} (${rows.length} rows)`);
        } else {
            console.log(`ok    ${name}${isView ? "" : ` (${rows.length} rows)`}`);
        }
    } catch (e) {
        failures.push(`${name}: ${e.message || e}`);
        console.log(`FAIL  ${name}: ${e.message || e}`);
    }
}

// Schema sanity: the columns the page relies on must decode with the types
// it expects (themes must be a list, published_date a date).
try {
    const types = Object.fromEntries(
        queryRows("DESCRIBE SELECT * FROM articles").map((r) => [r.column_name, r.column_type])
    );
    for (const [col, want] of [["themes", "VARCHAR[]"], ["published_date", "DATE"], ["is_ai_related", "BOOLEAN"]]) {
        if (types[col] !== want) failures.push(`articles.${col}: expected ${want}, got ${types[col]}`);
    }
} catch (e) {
    failures.push(`DESCRIBE articles: ${e.message || e}`);
}

conn.close();

if (failures.length) {
    console.error(`\n${failures.length} failure(s):`);
    for (const f of failures) console.error(`  - ${f}`);
    process.exit(1);
}
console.log(`\nAll ${cases.length} analytics queries passed.`);
