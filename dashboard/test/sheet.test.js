import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import * as R from "../src/research.js";
import * as S from "../src/sheet.js";

function fakeEnv() {
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  const prepare = (sql, args = []) => ({ bind: (...a) => prepare(sql, a), first: async () => db.prepare(sql).get(...args) ?? null,
    all: async () => ({ results: db.prepare(sql).all(...args) }), run: async () => ({ meta: { changes: Number(db.prepare(sql).run(...args).changes) } }) });
  return { DB: { prepare, batch: async (l) => { for (const s of l) await s.run(); } }, db };
}
const T = 1_800_000_000;
const item = (n, x = {}) => ({ key: `k${n}`, type: "find_person", priority: n, payload: { organisation: `Org ${n}`, website: `org${n}.com` }, ...x });
const row = (task, x = {}) => ({ row: 2, task: String(task), result: "found", name: "Jane Doe", title: "CISO", link: "https://org1.com/team", text: "Jane Doe, CISO", ...x });
async function ready(n = 8, open = 5) {
  const env = fakeEnv(); await R.createKey(env, T); const { key } = await S.createSheetKey(env, T);
  await R.update(env, { sheet_open: open }, T); await R.queue(env, { items: Array.from({ length: n }, (_, i) => item(i + 1)) }, T);
  const go = async (body = {}, t = T) => S.sync(env, await R.settings(env), body, t);
  const muse = async (t = T, want = { limit: 50 }) => (await R.nextItems(env, await R.settings(env), want, t)).items;
  return { env, key, go, muse };
}
const says = (r) => r.says.map((x) => x.say);

test("the sheet key and the assistant's key open only their own door", async () => {
  const { env, key } = await ready(); const main = (await R.createKey(env, T)).key;
  assert.ok(await R.authorized(env, `Bearer ${key}`, "sheet_hash")); assert.ok(await R.authorized(env, `Bearer ${main}`));
  assert.equal(await R.authorized(env, `Bearer ${key}`), null); assert.equal(await R.authorized(env, `Bearer ${main}`, "sheet_hash"), null);
  assert.ok(!JSON.stringify(env.db.prepare("SELECT v FROM kv").all()).includes(key));
});
test("the Sheet holds a fixed number of tasks, in order, and says what to do in one sentence", async () => {
  const { go, muse } = await ready(); const a = await go();
  assert.deepEqual(a.tasks.map((x) => x[0]), [1, 2, 3, 4, 5]); assert.equal(a.tasks[0].length, S.TASK_COLUMNS.length); assert.match(a.tasks[0][1], /Org 1/);
  assert.deepEqual((await go({}, T + 1800)).tasks.map((x) => x[0]), [1, 2, 3, 4, 5], "nothing new until something is done");
  for (const type of R.TYPES) assert.ok(S.whatToDo(type, { organisation: "Acme", search: "Labs in Erode", person: { name: "Al Bo", title: "CIO" } }).length > 40, type);
  assert.deepEqual((await muse()).map((x) => x.item_id), [6, 7, 8], "the main assistant never gets what is in the Sheet");
  assert.equal((await muse(T + 60, { ids: "1", limit: 5 })).length, 0);
});
test("rows become results, wrong rows come back with the reason, and a repeat adds nothing", async () => {
  const { env, go } = await ready(); await go();
  const r = await go({ rows: [row(1, { row: 2 }), row(1, { row: 3, name: "Raj Kumar", title: "Head of IT", email: "raj@org1.com" }), row(2, { row: 4, link: "" }), row(3, { row: 5, link: "https://www.linkedin.com/in/x" }),
    row(4, { row: 6, email: "jane [at] org4" }), row("Task 5", { row: 7, title: "" }), row(99, { row: 8 }), row(8, { row: 9, result: "" , name: "", link: "" })] });
  assert.deepEqual([2, 3].map((n) => r.says.find((x) => x.row === n).say), Array(2).fill("Received, being checked"));
  for (const [n, want] of [[4, /full page link/], [5, /does not count/], [6, /email address/], [7, /job title/], [8, /not on the list/], [9, /Result must be/]]) assert.match(r.says.find((x) => x.row === n).say, want);
  const w = (await R.unhandled(env)).results; assert.equal(w.length, 1);
  assert.deepEqual([w[0].result.by, w[0].result.outcome, w[0].result.people.map((p) => p.name)], ["meta", "found", ["Jane Doe", "Raj Kumar"]]);
  await go({ rows: [row(1)] }); assert.equal((await R.unhandled(env)).results.length, 1, "the same row sent twice");
  await go({ rows: [row(1, { name: "Mary Major" })] }); assert.equal((await R.unhandled(env)).results.length, 2, "one more person for the same task");
  assert.deepEqual(r.tasks.map((x) => x[0]), [2, 3, 4, 5, 6], "a finished task makes room for the next one");
});
test("what the Sheet cannot find or prove goes to the main assistant, with what was tried", async () => {
  const { env, go, muse } = await ready(8, 3); await go();
  assert.equal((await R.settings(env)).focus, "", "connecting alone changes nothing for the main assistant");
  const a = await go({ rows: [row(1, { result: "not found", name: "", note: "site is down" }), row(2, { row: 3 }), row(3, { row: 4 })] });
  assert.deepEqual(says(a), ["Noted. Muse looks again", "Received, being checked", "Received, being checked"]);
  assert.equal((await R.settings(env)).focus, "leftovers");
  const w = (await R.unhandled(env)).results; const id = (n) => w.find((x) => x.item.organisation === `Org ${n}`).id;
  await R.markHandled(env, { handled: [{ id: id(1), verdict: "nothing", note: "" }, { id: id(2), verdict: "refused", note: "1 not found on the page" }, { id: id(3), verdict: "added", note: "1 new contact(s)" }] }, T + 60);
  const b = await go({ checking: [2, 3] }, T + 120);
  assert.deepEqual(b.settled, [{ task: 2, say: "Refused. Muse looks again: 1 not found on the page" }, { task: 3, say: "Added: 1 new contact(s)" }]);
  const list = await R.workList(env, await R.settings(env), {}, T + 120); assert.deepEqual([list.waiting_total, list.when_done, list.in_progress.length], [2, "stop", 0]);
  const got = await muse(T + 120); assert.deepEqual(got.map((x) => x.item_id), [1, 2], "only the leftovers");
  assert.match(got[0].earlier, /found nothing.*site is down/); assert.match(got[1].earlier, /Jane Doe, CISO, https:\/\/org1.com\/team.*not found on the page/);
  assert.deepEqual(says(await go({ rows: [row(2)] }, T + 180)), ["Not needed any more"]);
  const m = await R.submit(env, { results: [{ item_id: 1, outcome: "not_found" }, { item_id: 4, outcome: "not_found" }] }, T + 200);
  assert.deepEqual(m.results.map((x) => x.status), ["accepted", "rejected"], "nobody hands in what is with the other one");
  assert.match((await R.startSearches(env, await R.settings(env), { searches: ["Hospitals in Salem, India"] }, T)).message, /other assistant/);
  await R.update(env, { focus: "all" }, T); assert.ok((await muse(T + 300)).length > 0, "the owner can give it everything again");
});
test("a second good row for a task keeps it away from the main assistant", async () => {
  const { env, go } = await ready(2, 2); await go(); await go({ rows: [row(1)] }); await go({ rows: [row(1, { name: "Mary Major" })] });
  const [a, b] = (await R.unhandled(env)).results; await R.markHandled(env, { handled: [{ id: a.id, verdict: "added" }, { id: b.id, verdict: "refused" }] }, T);
  assert.equal(env.db.prepare("SELECT who FROM research_items WHERE id = 1").get().who, "sheet");
});
test("someone who left needs a successor with proof, else it is a second look", async () => {
  const { env, go } = await ready(0, 5); const p = { organisation: "Acme", website: "acme.com", person: { name: "Al Bo", title: "CIO" } };
  await R.queue(env, { items: [1, 2, 3].map((n) => item(n, { type: "check_person", payload: p })) }, T); await go();
  const r = await go({ rows: [row(1, { result: "left" }), row(2, { row: 3, result: "left", name: "" }), row(3, { row: 4, name: "Al  Bo", title: "CIO" })] });
  assert.deepEqual(says(r), ["Received, being checked", "Noted. Muse looks again", "Received, being checked"]);
  assert.deepEqual((await R.unhandled(env)).results.map((x) => [x.result.still_there, x.result.outcome]), [["no", "partial"], ["", "not_found"], ["yes", "partial"]]);
});
test("unanswered tasks come back after three days at the end of the line, and pausing empties the Sheet", async () => {
  const { env, go, muse } = await ready(4, 5); await R.update(env, { sheet_open: 5 }, T); await go();
  await R.queue(env, { items: [item(9)] }, T); const later = T + S.HOLD_S + 10;
  await R.update(env, { sheet_open: 5 }, T); const a = await go({}, later); assert.equal(a.tasks.length, 5); assert.equal(env.db.prepare("SELECT attempts FROM research_items WHERE key = 'k9'").get().attempts, 1);
  await R.update(env, { sheet_on: false }, later); const b = await go({}, later + 60); assert.deepEqual([b.tasks.length, b.message], [0, "Paused in LeadForge"]);
  assert.equal((await muse(later + S.HOLD_S + 100)).length, 5, "nothing is lost while it is paused");
});
test("the overview counts both assistants apart", async () => {
  const { env, go, muse } = await ready(4, 2); await go(); await muse(); await go({ rows: [row(1)] });
  const o = await R.overview(env, T); assert.deepEqual([o.given_today, o.sheet.week.given, o.sheet.week["done:partial"], o.outcomes, o.sheet.in_sheet], [2, 2, 1, {}, 1]);
  assert.equal(o.recent[0].by, "meta");
});

// ---------------------------------------------------------------- the script inside Google Sheets, against a stand-in for Google
function google(env, key) {
  const props = new Map(); const sheets = []; const timers = []; const alerts = [];
  const make = (name) => {
    const cells = [];                    // rows of columns
    const range = (r, c, h = 1, w = 1) => { let self; const own = { setValues(v) { assert.equal(v.length, h); v.forEach((line, i) => { assert.equal(line.length, w); line.forEach((x, j) => { (cells[r - 1 + i] ||= [])[c - 1 + j] = typeof x === "string" && x[0] === "'" ? x.slice(1) : x; }); }); return self; },
      setValue: (v) => self.setValues([[v]]), getDisplayValues: () => Array.from({ length: h }, (_, i) => Array.from({ length: w }, (_, j) => String((cells[r - 1 + i] || [])[c - 1 + j] ?? ""))) };
      self = new Proxy(own, { get: (t, k) => t[k] || (() => self) }); return self; };
    const last = () => { let n = cells.length; while (n && !(cells[n - 1] || []).some((x) => x !== undefined && x !== "")) n--; return n; };
    const s = { name, cells, getLastRow: last, getLastColumn: () => Math.max(0, ...cells.map((x) => (x || []).length)), getMaxRows: () => 1000, getRange: range, deleteRow: (n) => cells.splice(n - 1, 1), getDataRange: () => range(1, 1, Math.max(1, last()), Math.max(1, s.getLastColumn())) };
    return new Proxy(s, { get: (t, k) => t[k] || (() => {}) });
  };
  const book = { getSheetByName: (n) => sheets.find((x) => x.name === n) || null, insertSheet: (n, at) => { const s = make(n); at === 0 ? sheets.unshift(s) : sheets.push(s); return s; }, deleteSheet: (s) => sheets.splice(sheets.indexOf(s), 1),
    getUrl: () => "https://docs.google.com/spreadsheets/d/abc", getSpreadsheetTimeZone: () => "Asia/Kolkata", toast: () => {} };
  book.insertSheet("Sheet1"); let clock = T; let code = 200; let answer = null;
  const ui = { ButtonSet: {}, Button: { OK: 1 }, prompt: () => ({ getSelectedButton: () => 1, getResponseText: () => ` ${key} ` }), alert: (m) => alerts.push(m) };
  const G = { SpreadsheetApp: { getActive: () => book, getUi: () => ui, WrapStrategy: {} }, PropertiesService: { getScriptProperties: () => ({ getProperty: (k) => props.get(k) ?? null, setProperty: (k, v) => props.set(k, v) }) },
    ScriptApp: { getProjectTriggers: () => [...timers], deleteTrigger: () => timers.pop(), newTrigger: (f) => ({ timeBased: () => ({ everyMinutes: (n) => ({ create: () => timers.push([f, n]) }) }) }) },
    LockService: { getScriptLock: () => ({ tryLock: () => true, releaseLock() {} }) }, Utilities: { formatDate: (_d, _z, f) => new Date((clock + 19800) * 1000).toISOString().replace(/^(\d+-\d+-\d+)T(\d+).*/, f === "H" ? "$2" : "$1") },
    UrlFetchApp: { fetch: (url, o) => { assert.equal(url, "https://leadforge.test/api/research/sheet"); assert.equal(o.headers.Authorization, `Bearer ${key}`); G.sent = JSON.parse(o.payload); return { getResponseCode: () => code, getContentText: () => JSON.stringify(answer) }; } } };
  const src = readFileSync(new URL("../public/sheet-script.txt", import.meta.url), "utf8").replace("__LEADFORGE__", "https://leadforge.test");
  const app = new Function(...Object.keys(G), `${src}; return { sync, connect, stop };`)(...Object.values(G));
  // Google's script waits for the answer; here the answer is made ready with a dry run first.
  const run = async (f = "sync", t = T) => { clock = t; const before = answer; answer = { wait: true, message: "dry" }; app.sync(); const body = G.sent; answer = before; answer = await S.sync(env, await R.settings(env), body, t); return app[f](); };
  return { run, sheets, tab: (n) => book.getSheetByName(n), timers, alerts, setCode: (c) => { code = c; }, props };
}
test("the script fills the tabs, hands rows in, writes the answers back and tidies at night", async () => {
  const { env, key } = await ready(6, 3); const g = google(env, key); g.props.set("KEY", key);
  await g.run("connect"); assert.deepEqual(g.timers, [["sync", 30]]); assert.match(g.alerts[0], /Connected/);
  assert.deepEqual(g.sheets.map((s) => s.name).sort(), ["Findings", "Start", "Tasks"], "the empty first sheet is gone");
  assert.deepEqual(g.tab("Tasks").cells.map((r) => r[0]), ["Task", 1, 2, 3]);
  const start = g.tab("Start").cells; assert.match(start.at(-1)[1], /spreadsheets\/d\/abc/); assert.equal(start[1][1], "Working");
  const f = g.tab("Findings").cells; assert.deepEqual(f[0], S.FINDING_COLUMNS);
  f.push([1, "found", "Jane Doe", "CISO", "Org 1", "org1.com", "https://org1.com/team", "Jane Doe, CISO"], [2, "found", "Raj Kumar", "Head of IT", "", "", "", "x"], ["3", "not found"]);
  await g.run(); assert.deepEqual(f.slice(1).map((r) => r[12]), ["Received, being checked", "Fix: add the full page link, starting with https://", "Noted. Muse looks again"]);
  assert.deepEqual(g.tab("Tasks").cells.map((r) => r[0]), ["Task", 2, 4, 5]);
  f[2][6] = "https://org2.com/it"; await g.run(); assert.equal(f[2][12], "Received, being checked", "a corrected row is sent again");
  const w = (await R.unhandled(env)).results.filter((x) => x.result.people.length); await R.markHandled(env, { handled: w.map((x) => ({ id: x.id, verdict: "added", note: "=1 new" })) }, T);
  const night = T - (T + 19800) % 86400 + 86400 + 3 * 3600; await g.run("sync", night);
  assert.deepEqual([f.length, g.tab("Done").cells.length], [1, 4]); assert.equal(g.tab("Done").cells[1][12], "Added: =1 new");
  g.setCode(401); assert.match(await g.run("sync", night + 60), /refused the key/); assert.match(g.tab("Start").cells[1][1], /refused the key/);
  g.setCode(200); await g.run("stop"); assert.equal(g.timers.length, 0);
});
