import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import * as R from "../src/research.js";
import { DAILY_READS, DAILY_WRITES, metered, remember, saveUsage, usageToday } from "../src/usage.js";

// D1 on real SQLite, with the row counts D1 would report.
function env() {
  const db = new DatabaseSync(":memory:"); const cost = { read: 10, written: 0 }; let asked = 0;
  db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  const prepare = (sql, args = []) => {
    const meta = (changes = 0) => { asked++; return { rows_read: cost.read, rows_written: cost.written || changes, changes }; };
    return { bind: (...a) => prepare(sql, a), all: async () => { const results = db.prepare(sql).all(...args); return { results, meta: meta(/^\s*(INSERT|UPDATE|DELETE)/.test(sql) ? results.length : 0) }; },
      first: async () => db.prepare(sql).get(...args) ?? null, run: async () => { const c = Number(db.prepare(sql).run(...args).changes); return { results: [], meta: meta(c) }; } };
  };
  return { plain: { DB: { prepare, batch: async (l) => Promise.all(l.map((s) => s.run())) }, NAME: "x" }, db, cost, asked: () => asked };
}

test("use is counted per day, saved in small steps, and pauses background work at 80%", async () => {
  const { plain, db, cost } = env(); const e = metered(plain);
  assert.equal(e.NAME, "x"); assert.equal(metered(e), e);
  await e.DB.prepare("SELECT 1 AS a").first(); await saveUsage(e);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM database_usage").get().n, 0, "10 rows are not worth a write");
  cost.read = 900; await e.DB.batch([e.DB.prepare("SELECT 1 AS a"), e.DB.prepare("SELECT 2 AS a")]).catch(() => {}); await e.DB.prepare("SELECT 1 AS a").all(); await saveUsage(e);
  const saved = db.prepare("SELECT rows_read FROM database_usage").get().rows_read; assert.ok(saved > 900 && saved < 4000);
  cost.read = 0; let u = await usageToday(e.DB); assert.equal(u.paused, false); assert.ok(u.share < 0.01);
  db.prepare("UPDATE database_usage SET rows_read = ?").run(DAILY_READS * 0.81); u = await usageToday(e.DB); assert.equal(u.paused, true);
  db.prepare("UPDATE database_usage SET rows_read = 0, rows_written = ?").run(DAILY_WRITES * 0.85); assert.equal((await usageToday(e.DB)).paused, true);
  assert.ok(u.resets_at > Date.now() && u.resets_at - Date.now() <= 86_400_000);
});
test("a remembered list is asked once, and forgotten as soon as something is saved", async () => {
  const { plain } = env(); const e = metered(plain); let asked = 0; const load = async () => ++asked;
  assert.deepEqual([await remember(e.DB, "a", 60, load), await remember(e.DB, "a", 60, load), await remember(e.DB, "b", 60, load)], [1, 1, 2]);
  await e.DB.prepare("INSERT INTO events (ts, text) VALUES (1, 'x')").run(); assert.equal(await remember(e.DB, "a", 60, load), 3);
  assert.equal(await remember(e.DB, "c", -1, load), 4); assert.equal(await remember(e.DB, "c", 60, load), 5);
});
test("the assistant stops before the free day is used up, and can still hand in", async () => {
  const { plain, db } = env(); const e = metered(plain); const t = Math.floor(Date.now() / 1000); await R.createKey(e, t);
  await R.queue(e, { items: [1, 2].map((n) => ({ key: `k${n}`, type: "find_person", priority: n, payload: { organisation: `O${n}` } })) }, t);
  const s = await R.settings(e); const got = await R.nextItems(e, s, { limit: 1 }, t); assert.equal(got.items.length, 1);
  db.prepare("INSERT INTO database_usage (day, rows_read) VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET rows_read = excluded.rows_read").run(new Date().toISOString().slice(0, 10), DAILY_READS * 0.9);
  const no = await R.nextItems(e, s, { limit: 1 }, t); assert.equal(no.items.length, 0); assert.match(no.message, /05:30 India time/);
  assert.match((await R.startSearches(e, s, { searches: ["private hospitals in Pune"] }, t)).message, /nearly used/);
  assert.equal((await R.submit(e, { item_id: got.items[0].item_id, outcome: "not_found" }, t)).accepted, 1);
});
test("a refill writes only what changed and drops what is gone", async () => {
  const { plain, db } = env(); const t = 1_800_000_000; const item = (n, x = {}) => ({ key: `k${n}`, type: "find_person", priority: n * 1000, payload: { organisation: `O${n}` }, ...x });
  const stamps = () => Object.fromEntries(db.prepare("SELECT key, updated FROM research_items ORDER BY key").all().map((x) => [x.key, x.updated - t]));
  await R.queue(plain, { items: [item(1), item(2), item(3), item(4)], diff: true }, t);
  await R.queue(plain, { items: [item(1), item(2, { payload: { organisation: "New name" } }), item(3, { priority: 9000 }), item(4, { priority: 4200 }), item(5)], diff: true }, t + 50);
  assert.deepEqual(stamps(), { k1: 0, k2: 50, k3: 50, k4: 0, k5: 50 });
  assert.equal((await R.queue(plain, { items: [], keep: ["k1", "k2", "k5"] }, t + 50)).removed, 2); assert.deepEqual(Object.keys(stamps()), ["k1", "k2", "k5"]);
  db.prepare("UPDATE research_items SET status = 'done', not_before = ? WHERE key = 'k1'").run(t + 100);
  await R.queue(plain, { items: [item(1)], diff: true }, t + 60); assert.equal(db.prepare("SELECT status FROM research_items WHERE key = 'k1'").get().status, "done");
  await R.queue(plain, { items: [item(1)], diff: true }, t + 200); assert.equal(db.prepare("SELECT status FROM research_items WHERE key = 'k1'").get().status, "open", "due again");
});
