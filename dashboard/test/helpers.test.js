import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import * as R from "../src/research.js";
import * as H from "../src/helpers.js";

function fakeEnv() {
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  const prepare = (sql, args = []) => ({ bind: (...a) => prepare(sql, a), first: async () => db.prepare(sql).get(...args) ?? null,
    all: async () => ({ results: db.prepare(sql).all(...args) }), run: async () => ({ meta: { changes: Number(db.prepare(sql).run(...args).changes) } }) });
  return { DB: { prepare, batch: async (l) => { for (const s of l) await s.run(); } }, db };
}
const T = 1_800_000_000; const H4 = 4 * 3600;
const item = (n, x = {}) => ({ key: `k${n}`, type: "find_person", priority: n, payload: { organisation: `Org ${n}`, website: `org${n}.com` }, ...x });
const col = (n) => H.COLUMNS.indexOf(n);
// A helper fills in the row it was given, exactly as in the Sheet.
const fill = (row, x = {}) => { const r = [...row]; const v = { Result: "found", Name: "Jane Doe", "Job title": "CISO", "Page link": "https://org1.com/team", "Copied text": "Jane Doe, CISO", ...x }; for (const k of Object.keys(v)) r[col(k)] = v[k]; return r; };
const rowsOf = (x) => x.lists.flatMap((l) => l.rows);
const none = (row, note = "opened 3 pages") => fill(row, { Result: "not found", Name: "", "Job title": "", "Page link": "", "Copied text": "", Note: note });
async function ready(n = 12, open = 10, more = {}) {
  const env = fakeEnv(); await R.createKey(env, T); await R.update(env, { sheet_open: open }, T);
  await R.queue(env, { items: Array.from({ length: n }, (_, i) => item(i + 1, more)) }, T);
  const go = async (rows, t = T, x = {}) => H.exchange(env, await R.settings(env), { rows, ...x }, t);
  const muse = async (t = T, want = { limit: 50 }) => (await R.nextItems(env, await R.settings(env), want, t)).items;
  const merge = async (verdict, note = "", t = T) => R.markHandled(env, { handled: (await R.unhandled(env)).results.map((x) => ({ id: x.id, verdict, note })) }, t);
  const who = (id) => { const x = env.db.prepare("SELECT status, who FROM research_items WHERE id = ?").get(id); return `${x.status}/${x.who}`; };
  return { env, go, muse, merge, who };
}

test("each helper gets five tasks with one question and ready searches, and room for the answer", async () => {
  const { go, muse } = await ready(); const a = await go();
  assert.deepEqual(a.lists.map((l) => [l.tab, l.rows.map((r) => r[0])]), [["Helper 1", [1, 2, 3]], ["Helper 2", [4, 5, 6]], ["Helper 3", [7, 8, 9]], ["Helper 4", [10]]]);
  for (const r of rowsOf(a)) { assert.equal(r.length, H.COLUMNS.length); assert.ok(r.slice(7).every((c) => c === "")); assert.match(r[2], /"Org \d+" CISO.*;.*site:org\d+.com/); }
  assert.deepEqual((await go(a.lists.flatMap((l) => l.rows), T + H4)).lists, a.lists, "untouched rows change nothing");
  assert.deepEqual((await muse()).map((x) => x.item_id), [11, 12], "Muse never gets what is in the Sheet");
  assert.equal((await muse(T + 60, { ids: "1", limit: 5 })).length, 0);
  for (const type of R.TYPES) for (const second of [false, true]) {
    const p = { organisation: "Acme", website: "acme.com", search: "labs in Erode, India", place: "Erode", person: { name: "Al Bo", title: "CIO" } };
    assert.ok(H.whatToDo(type, p).length > 40 && H.searches(type, p, second).split(";").length >= 2, type); assert.notEqual(H.searches(type, p, true), H.searches(type, p, false));
  }
});
test("some kinds of task have more than one line", async () => {
  const { env, go } = await ready(1, 5, { type: "find_email_style" }); const a = await go(); assert.deepEqual(rowsOf(a).map((r) => r[0]), [1, 1]);
  const b = await go(rowsOf(a).map((r, i) => fill(r, { Name: ["Jane Doe", "Raj Kumar"][i], "Job title": "", Email: ["jane.doe@org1.com", "raj.kumar@org1.com"][i], "Copied text": "Contact" })), T + H4);
  assert.equal(b.answers.received, 1); assert.deepEqual((await R.unhandled(env)).results[0].result.people.map((p) => p.email), ["jane.doe@org1.com", "raj.kumar@org1.com"]);
});
test("a failed task gets one free second try with other searches, and only then goes to Muse", async () => {
  const { env, go, muse, merge, who } = await ready(5, 5); const first = rowsOf(await go()); assert.equal((await R.settings(env)).focus, "");
  const b = await go([none(first[0], "site was down"), fill(first[1]), fill(first[2]), first[3]], T + H4);
  assert.deepEqual(b.answers, { received: 2, second_try: 1, to_you: 0, incomplete: 0, not_needed: 0, not_ours: 0 }); assert.equal((await R.settings(env)).focus, "leftovers");
  const again = rowsOf(b).find((r) => r[0] === 1); assert.match(again[1], /^Second try/); assert.notEqual(again[2], first[0][2]); assert.deepEqual([who(1), who(2)], ["leased/sheet", "done/sheet"]);
  await R.markHandled(env, { handled: (await R.unhandled(env)).results.map((x) => ({ id: x.id, verdict: { "Org 1": "nothing", "Org 2": "refused", "Org 3": "added" }[x.item.organisation], note: "n" })) }, T + H4 + 60);
  assert.deepEqual([who(1), who(2), who(3)], ["leased/sheet", "open/sheet", "done/sheet"]); assert.equal((await muse(T + H4 + 60)).length, 0, "Muse spends nothing yet");
  const c = rowsOf(await go([], T + 2 * H4)); assert.match(c.find((r) => r[0] === 2)[1], /Jane Doe, https:\/\/org1.com\/team. LeadForge did not find the name/);
  const d = await go([none(c.find((r) => r[0] === 1)), fill(c.find((r) => r[0] === 2), { Name: "Mary Major" })], T + 3 * H4); assert.deepEqual([d.answers.to_you, d.answers.received], [1, 1]);
  await merge("unproven", "1 page(s) LeadForge could not open", T + 3 * H4 + 60); assert.deepEqual([who(1), who(2)], ["open/muse", "open/muse"]);
  const list = await R.workList(env, await R.settings(env), {}, T + 4 * H4); assert.deepEqual([list.waiting_total, list.when_done], [2, "stop"]);
  const got = await muse(T + 4 * H4); assert.deepEqual(got.map((x) => x.item_id), [1, 2]); assert.match(got[0].earlier, /found nothing.*site was down.*found nothing/); assert.match(got[1].earlier, /Jane Doe.*Mary Major/);
  assert.equal((await go([fill(c[0])], T + 4 * H4 + 9)).answers.not_needed, 1, "too late: Muse has it");
  assert.equal((await R.submit(env, { item_id: 4, outcome: "not_found" }, T)).results[0].status, "rejected", "Muse cannot hand in Meta AI's task");
});
test("the same call sent twice is not a second try", async () => {
  const { env, go } = await ready(5, 5); const r = rowsOf(await go()); await go([none(r[0]), fill(r[1])], T + H4);
  assert.deepEqual((await go([none(r[0]), fill(r[1])], T + H4 + 60)).answers, { received: 0, second_try: 0, to_you: 0, incomplete: 0, not_needed: 2, not_ours: 0 }); assert.equal((await R.unhandled(env)).results.length, 2);
});
test("an incomplete answer goes back with the missing part named, and the third time to Muse", async () => {
  const { go, who } = await ready(9, 5); let rows = rowsOf(await go());
  const bad = [{ "Page link": "" }, { "Page link": "https://www.linkedin.com/in/x" }, { "Job title": "" }, { Email: "jane [at] org4" }, { "Copied text": "" }];
  const b = await go(rows.map((r, i) => fill(r, bad[i])), T + H4); assert.equal(b.answers.incomplete, 5); rows = rowsOf(b);
  [/full page link/, /LinkedIn/, /job title/, /complete email/, /words copied/].forEach((want, i) => assert.match(rows[i][1], want)); assert.ok(rows.every((r) => /^Missing last time/.test(r[1]) && r[7] === ""));
  await go([fill(rows[0], bad[0])], T + 2 * H4); assert.equal(who(1), "leased/sheet");
  assert.equal((await go([fill(rows[0], bad[0])], T + 3 * H4)).answers.to_you, 1); assert.equal(who(1), "open/muse");
});
test("someone who left needs a successor, and answers survive odd spelling", async () => {
  const { env, go } = await ready(4, 5, { type: "check_person", payload: { organisation: "Acme", website: "acme.com", person: { name: "Al Bo", title: "CIO" } } }); const r = rowsOf(await go());
  const asObject = Object.fromEntries(H.COLUMNS.map((c, i) => [c, fill(r[3], { Name: "Al  Bo", Result: "Yes, still there" })[i]]));
  const b = await go([fill(r[0], { Result: "Left the company" }), fill(r[1], { Result: "left", Name: "" }), fill(r[2], { Result: "", Email: "N/A" }), asObject, H.COLUMNS, [], null, ["Task 77", "x"]], T + H4);
  assert.deepEqual(b.answers, { received: 3, second_try: 1, to_you: 0, incomplete: 0, not_needed: 0, not_ours: 0 });
  assert.deepEqual((await R.unhandled(env)).results.map((x) => x.result.still_there), ["no", "", "", "yes"]);
});
test("a good second person for the same task keeps it away from Muse", async () => {
  const { go, who, merge } = await ready(1, 5, { type: "find_companies", payload: { search: "Labs in Erode, India" } }); const r = rowsOf(await go()); assert.equal(r.length, 5);
  await go([fill(r[0], { Organisation: "Erode Labs", "Website found": "erodelabs.in" })], T + H4); await merge("refused"); assert.equal(who(1), "done/sheet", "a search for new companies is not worth a second look");
});
test("the owner's switches hold, and nothing is lost while Meta AI is paused", async () => {
  const { env, go, muse } = await ready(5, 5); const link = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/edit#gid=0";
  await go([], T, { sheet_link: link }); assert.equal((await R.overview(env, T)).sheet.link, link.split("#")[0]);
  await go([], T, { sheet_link: "https://evil.example/x" }); assert.equal((await R.overview(env, T)).sheet.link, link.split("#")[0]);
  await R.update(env, { sheet_on: false }, T); const b = await go([], T + 60); assert.deepEqual(b.lists.map((l) => l.rows.length), [0, 0, 0, 0]); assert.match(b.message, /paused/);
  assert.equal((await muse(T + H.HOLD_S + 100)).length, 5);
  await R.update(env, { focus: "leftovers" }, T); assert.match((await R.startSearches(env, await R.settings(env), { searches: ["Hospitals in Salem, India"] }, T)).message, /Meta AI/);
});
test("the overview counts both assistants apart", async () => {
  const { env, go, muse } = await ready(7, 5); const r = rowsOf(await go()); await muse(); await go([fill(r[0])], T + H4);
  const o = await R.overview(env, T + H4); assert.deepEqual([o.given_today, o.sheet.week.given, o.sheet.week["done:partial"], o.outcomes, o.sheet.in_sheet], [2, 6, 1, {}, 5]); assert.equal(o.recent[0].by, "meta");
});
test("the messages and the connector description fit the code", () => {
  const read = (f) => readFileSync(new URL(`../public/${f}`, import.meta.url), "utf8"); const api = JSON.parse(read("research-api.json")); const job = read("research-job.txt"); const helper = read("helper-job.txt");
  assert.equal(api.paths["/api/research/helpers"].post.operationId, "exchangeWithMetaAi"); for (const a of ["exchangeWithMetaAi", "getNextWorkItems", "submitResults"]) assert.ok(job.includes(a));
  assert.match(api.paths["/api/research/helpers"].post.requestBody.content["application/json"].schema.properties.rows.items.description, new RegExp(`all ${H.COLUMNS.length} cells`));
  for (const c of H.COLUMNS.slice(7)) assert.ok(helper.includes(c), c); assert.match(helper, /first seven columns/); for (const text of [helper, job]) { assert.ok(text.includes('"LeadForge team"') && text.includes("Team chat") && text.includes(`Helper ${H.HELPERS}`)); assert.ok(!text.includes(`Helper ${H.HELPERS + 1}`)); }
  assert.ok(!helper.includes("{"), "ready to paste as it is"); assert.deepEqual(job.match(/\{\w+\}/g), ["{LEADFORGE}"]);
});
test("a time-out is not an answer, doubts reach Muse, and LeadForge tells the team what held up", async () => {
  const { env, go, merge, muse, who } = await ready(4, 4); const a = await go(); assert.equal(a.chat_line, ""); const r = rowsOf(a);
  const b = await go([fill(r[0], { Result: "timeout", Name: "" }), fill(r[1], { Result: "Timed out" }), fill(r[2], { Confidence: "low", Note: "two pages disagree" }), fill(r[3])], T + H4);
  assert.deepEqual(b.answers, { received: 2, second_try: 0, to_you: 0, incomplete: 0, not_needed: 0, not_ours: 0 }); assert.deepEqual([who(1), who(2)], ["leased/sheet", "leased/sheet"]);
  assert.deepEqual(rowsOf(b).map((x) => [x[0], x[7]]), [[1, ""], [2, ""]], "the same tasks again, empty");
  await merge("refused", "1 not found on the page", T + H4 + 60); const c = await go([], T + 2 * H4);
  assert.equal(c.chat_line, "I checked 2 answer(s) that named someone: 0 held up, 2 did not (the name was not on the page: 2). Open the page and copy the words that show the name.");
  assert.equal((await go([], T + 3 * H4)).chat_line, "", "said once");
  await go(rowsOf(c).filter((x) => x[0] === 3).map((x) => none(x)), T + 4 * H4); const [m] = await muse(T + 4 * H4 + 1); assert.equal(m.item_id, 3); assert.match(m.earlier, /two pages disagree. Confidence low/);
});
test("tasks that Meta AI made up are ignored, also when the number belongs to another company", async () => {
  const { env, go, who } = await ready(6, 5); const r = rowsOf(await go()); const made = (id, org, site) => { const x = fill(r[0], { Name: "Ugur Sahin" }); x[0] = id; x[3] = org; x[4] = site; return x; };
  const b = await go([fill(r[0]), made(6832, "GSK", "gsk.com"), made(2, "BioNTech", "biontech.de"), made(6, "CureVac", "curevac.com"), made("", "Moderna", "modernatx.com"), H.COLUMNS, Array(18).fill("")], T + H4);
  assert.deepEqual(b.answers, { received: 1, second_try: 0, to_you: 0, incomplete: 0, not_needed: 0, not_ours: 4 }); assert.match(b.chat_line, /^4 row\(s\) were not tasks from me/);
  assert.deepEqual((await R.unhandled(env)).results.map((x) => x.item.organisation), ["Org 1"]); assert.equal(who(2), "leased/sheet", "the real task 2 is still open"); assert.equal(rowsOf(b).find((x) => x[0] === 2)[3], "Org 2");
  assert.equal((await go([none(rowsOf(b).find((x) => x[0] === 2), "J. Roe, IT head, only on ZoomInfo")], T + 2 * H4)).lists.flatMap((l) => l.rows).find((x) => x[0] === 2)[1].includes('"J. Roe, IT head, only on ZoomInfo'), true, "the hint helps the second try");
});
