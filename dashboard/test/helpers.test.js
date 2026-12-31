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
test("without a head of IT, the person who runs the organisation is an answer", async () => {
  const { env, go, who } = await ready(1, 5); const [r] = rowsOf(await go()); assert.match(r[1], /CISO first.*Do all searches for this person first.*CEO, managing director/); assert.match(r[2], /CISO.*CEO OR/);
  assert.match(H.searches("find_person", { organisation: "Acme" }, true), /founder OR president/);
  assert.equal((await go([fill(r, { "Job title": "Chief Executive Officer", "Copied text": "Jane Doe, Chief Executive Officer" })], T + H4)).answers.received, 1); assert.equal(who(1), "done/sheet");
  assert.equal((await R.unhandled(env)).results[0].result.people[0].title, "Chief Executive Officer");
});
test("once a week Muse reviews organisations where Meta AI found a leader but no head of IT", async () => {
  const { env, go, muse, merge, who } = await ready(16, 16); const r = rowsOf(await go()); const DAY = 86400;
  await go(r.map((x, i) => fill(x, i === 0 ? { "Job title": "Director of IT" } : i === 1 ? { "Job title": "Medical Director" } : i === 2 ? { "Job title": "Chief Information Officer" } : { "Job title": "Chief Executive Officer", "Page link": `https://org${i + 1}.com/team` })), T + H4);
  assert.equal((await muse(T + H4 + 1)).length, 0, "nothing is checked yet"); await R.update(env, {}, T); await merge("added", "", T + H4 + 60);
  assert.equal((await muse(T + H4 + 120)).length, 0, "the week's look is over"); const got = await muse(T + 7 * DAY);
  assert.deepEqual(got.map((x) => x.item_id), [2, 4, 5, 6, 7, 8, 9, 10, 11, 12], "leaders only, the most important first, ten at most"); assert.match(got[0].earlier, /reported Jane Doe, Medical Director/); assert.equal(who(1), "done/sheet");
  assert.equal((await R.submit(env, { results: [{ item_id: 2, outcome: "not_found" }] }, T + 7 * DAY + 9)).accepted, 1);
  assert.equal((await R.workList(env, await R.settings(env), {}, T + 8 * DAY)).waiting_total, 9, "no second list in the same week");
  assert.deepEqual((await muse(T + 14 * DAY)).map((x) => x.item_id).slice(-4), [13, 14, 15, 16]);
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
test("new companies: what we have is named before the search and dropped after it", async () => {
  const { env, go, who } = await ready(1, 5, { type: "find_companies", payload: { search: "hospitals in and around Boston, USA", city: "Boston" } }); const DAY = 86400;
  env.db.exec("INSERT INTO prospects (domain, name, region) VALUES ('old.org', 'Old', 'Boston'), ('far.org', 'Far', 'Miami'); INSERT INTO research_known VALUES ('chain.com'), ('trust.co.in')");
  const r = rowsOf(await go()); assert.equal(r.length, 5); assert.match(r[0][1], /5 organisations that we do not have yet: hospitals.*skip them: old\.org\./); assert.match(r[1][1], /first row of this task/); assert.ok(!r[1][1].includes("old.org") && !r[0][1].includes("far.org"));
  const co = (i, name, site) => fill(r[i], { Organisation: name, "Website found": site, "Page link": `https://${site.replace(/^https?:\/\//, "").split("/")[0]}/team` });
  const b = await go([co(0, "New One", "https://www.new1.org/home"), co(1, "Old", "old.org"), co(2, "Chain Boston", "boston.chain.com"), co(3, "New One again", "new1.org"), co(4, "Trust", "www.trust.co.in")], T + H4);
  assert.deepEqual([b.answers.received, b.answers.already_known], [1, 4]); assert.match(b.chat_line, /4 organisation\(s\) you named are already in LeadForge/);
  const [got] = (await R.unhandled(env)).results; assert.deepEqual(got.result.people.map((p) => p.organisation), ["New One"]); assert.match(got.result.notes, /^Already in LeadForge: old\.org, chain\.com, new1\.org, trust\.co\.in\./); assert.equal(who(1), "done/sheet");
  assert.equal(env.db.prepare("SELECT not_before n FROM research_items").get().n, T + H4 + 90 * DAY, "one new company is not enough to ask again soon");
});
test("a search with nothing new gets one other try, then rests; a good one comes back in three days", async () => {
  const { env, go, who, muse } = await ready(2, 5, { type: "find_companies", payload: { search: "clinics in and around Denver, USA", city: "Denver" } }); const DAY = 86400; const at = (id) => env.db.prepare("SELECT not_before n FROM research_items WHERE id = ?").get(id).n;
  env.db.exec("INSERT INTO research_known VALUES ('known.org')"); const r = rowsOf(await go()); const co = (row, name, site) => fill(row, { Organisation: name, "Website found": site, "Page link": `https://${site}/team` });
  const mine = (l, id) => l.filter((x) => x[0] === id); const [a, z] = [mine(r, 1), mine(r, 2)];
  const b = await go([co(a[0], "Known", "known.org"), ...a.slice(1).map((x) => none(x)), co(z[0], "A", "a.org"), co(z[1], "B", "b.org"), fill(z[2], { Organisation: "", "Website found": "c.org" })], T + H4);
  assert.deepEqual([b.answers.second_try, b.answers.received, b.answers.already_known], [1, 1, 1]); assert.equal(at(2), T + H4 + 3 * DAY); assert.equal((await R.unhandled(env)).results.find((x) => x.result.people.length).result.people.length, 2, "a row without a name does not count");
  const again = mine(rowsOf(b), 1); assert.match(again[0][1], /skip them: known\.org, a\.org, b\.org\./); assert.doesNotMatch(again[0][1], /Second try/); assert.notEqual(again[0][2], a[0][2]);
  assert.equal((await go(again.map((x) => none(x)), T + 2 * H4)).answers.received, 1); assert.deepEqual([who(1), at(1)], ["done/sheet", T + 2 * H4 + 90 * DAY]); assert.equal((await muse(T + 3 * H4)).length, 0, "Muse never searches for companies");
  await R.queue(env, { items: [item(2, { type: "find_companies" })], diff: true }, T + 4 * DAY); assert.equal(who(2), "open/");
});
test("at most one company search per helper, and the rows are spread evenly", async () => {
  const { env, go } = await ready(16, 20); await R.queue(env, { items: Array.from({ length: 9 }, (_, i) => item(i + 101, { type: "find_companies", priority: 0, payload: { search: "labs in and around Ohio City", city: "X" } })) }, T);
  const a = await go(); const wide = (l) => new Set(l.rows.filter((x) => /do not have yet/.test(x[1])).map((x) => x[0])).size; const sizes = a.lists.map((l) => l.rows.length);
  assert.deepEqual(a.lists.map(wide), [1, 1, 1, 1], "searches that wait side by side go to different helpers"); assert.equal(new Set(rowsOf(a).map((x) => x[0])).size, 20); assert.deepEqual(sizes, [9, 9, 9, 9]);
  for (const l of a.lists) for (const m of a.lists) if (l !== m) assert.ok(!l.rows.some((x) => m.rows.some((y) => y[0] === x[0])), "a task never spans two tabs");
});
test("every run has four searches for new companies, however much other work waits", async () => {
  const { env, go } = await ready(40, 20); await R.queue(env, { items: Array.from({ length: 9 }, (_, i) => item(i + 101, { type: "find_companies", priority: 9000 + i, payload: { search: "labs in and around Ohio City", city: "X" } })) }, T);
  const wide = (a) => new Set(rowsOf(a).filter((x) => /do not have yet/.test(x[1])).map((x) => x[0])); const a = await go(); assert.deepEqual([...wide(a)].sort(), [41, 42, 43, 44]);
  assert.equal(new Set(rowsOf(a).map((x) => x[0])).size, 20); const b = await go(rowsOf(a).map((r) => none(r)), T + H4); assert.equal(wide(b).size, 4);
  const past = await R.finished(env, T + 2 * H4); assert.deepEqual(past.rounds, { k101: 1, k102: 1, k103: 1, k104: 1 }, "the refill learns how often each search was done");
});
test("people we already have are named in the task, and such a company never costs Muse a thought", async () => {
  const { go, who } = await ready(1, 5, { payload: { organisation: "Acme", website: "acme.com", have: ["Al Bo (CEO)", "Cy Do (COO)"] } }); let r = rowsOf(await go());
  assert.match(r[0][1], /We already have Al Bo \(CEO\), Cy Do \(COO\): do not give them again/);
  r = rowsOf(await go([none(r[0])], T + H4)); assert.equal(who(1), "leased/sheet"); await go([none(r[0])], T + 2 * H4); assert.equal(who(1), "done/sheet");
});
test("a clinic with another name on the door is searched and answered under that name", async () => {
  const { env, go } = await ready(1, 5, { type: "register_contact", payload: { organisation: "SNF OPERATIONS LLC", also: ["OAK KNOLL CENTER"], place: "Framingham, MA", person: { name: "Al Bo", title: "CEO" } } }); const [r] = rowsOf(await go());
  assert.match(r[1], /SNF OPERATIONS LLC, known to the public as OAK KNOLL CENTER, in Framingham/); assert.match(r[2], /^"OAK KNOLL CENTER" Framingham, MA official website/);
  const b = await go([fill(r, { Organisation: "Oak Knoll Center", "Website found": "oakknoll.com", "Page link": "https://oakknoll.com/team" })], T + H4); assert.deepEqual([b.answers.received, b.answers.not_ours], [1, 0]);
  assert.equal((await R.unhandled(env)).results[0].result.website, "oakknoll.com");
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
  const read = (f) => readFileSync(new URL(`../public/${f}`, import.meta.url), "utf8"); const api = JSON.parse(read("research-api.json")); const job = read("research-job.txt"); const helper = read("helper-job.txt"); const script = read("sheet-script.txt");
  assert.equal(api.paths["/api/research/helpers"].post.operationId, "exchangeWithMetaAi"); for (const a of ["getWorkList", "getNextWorkItems", "submitResults"]) assert.ok(job.includes(a));
  assert.match(api.paths["/api/research/helpers"].post.requestBody.content["application/json"].schema.properties.rows.items.description, new RegExp(`all ${H.COLUMNS.length} cells`));
  for (const c of H.COLUMNS.slice(7)) assert.ok(helper.includes(c), c); assert.match(helper, /first seven columns/);
  for (const text of [helper, job]) { assert.ok(text.includes('"LeadForge team"') && text.includes("Team chat") && text.includes('"Status"')); assert.ok(!text.includes("{"), "ready to paste as it is"); }
  assert.match(helper, /the person who runs it: CEO/); assert.match(job, /You are the reviewer/); assert.match(job, /every Monday at 12:00/); assert.match(job, /run LeadForge/); assert.doesNotMatch(job, /every day|weekdays|Once a day/, "Muse is no daily worker");
  for (const state of ["ready", "running", "done"]) assert.ok(helper.includes(state) && script.includes(`'${state}'`));
  assert.deepEqual(script.match(/__\w+__/g), ["__LEADFORGE__", "__KEY__"]); assert.match(script, /^\/\*\*[^]*?@OnlyCurrentDoc\n \*\/\nfunction start\(\)/, "Run starts the first function"); assert.ok(script.includes(`'Helper ${H.HELPERS}'`) && !script.includes(`'Helper ${H.HELPERS + 1}'`));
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
test("the Sheet's own key opens the exchange and nothing else", async () => {
  const { env } = await ready(); const main = (await R.createKey(env, T)).key; const { key } = await H.createSheetKey(env, T);
  assert.ok(await R.authorized(env, `Bearer ${key}`, "sheet_hash")); assert.ok(await R.authorized(env, `Bearer ${main}`), "Muse stays connected");
  assert.equal(await R.authorized(env, `Bearer ${key}`), null); assert.equal(await R.authorized(env, `Bearer ${main}`, "sheet_hash"), null); assert.equal(await R.authorized(env, "Bearer lfs_", "sheet_hash"), null);
  assert.ok(!JSON.stringify(env.db.prepare("SELECT v FROM kv").all()).includes(key)); assert.ok(!JSON.stringify(await R.overview(env, T)).includes("hash"));
});

// ---------------------------------------------------------------- the timer inside Google Sheets, against a stand-in for Google
const MIN = 60;
function google(env) {
  const props = new Map(); const sheets = []; const timers = []; let clock = T; let mode = "ok"; let calls = 0;
  const make = (name) => {
    const cells = [];                    // lines of columns
    const range = (r, c, h = 1, w = 1) => { let self; const own = {
      setValues(v) { if (mode === "breaks" && name === "Helper 2") throw new Error("Service Spreadsheets timed out"); assert.equal(v.length, h); v.forEach((l, i) => { assert.equal(l.length, w, name); l.forEach((x, j) => { (cells[r - 1 + i] ||= [])[c - 1 + j] = typeof x === "string" && x[0] === "'" ? x.slice(1) : x; }); }); return self; },
      getDisplayValues: () => Array.from({ length: h }, (_, i) => Array.from({ length: w }, (_, j) => String((cells[r - 1 + i] || [])[c - 1 + j] ?? ""))) };
      self = new Proxy(own, { get: (t, k) => t[k] || (() => self) }); return self; };
    const last = () => { let n = cells.length; while (n && !(cells[n - 1] || []).some((x) => x !== undefined && x !== "")) n--; return n; };
    const s = { name, cells, getLastRow: last, getRange: range, getDataRange: () => range(1, 1, Math.max(1, last()), Math.max(1, ...cells.map((x) => (x || []).length))) };
    return new Proxy(s, { get: (t, k) => t[k] || (() => {}) });
  };
  const book = { getSheetByName: (n) => sheets.find((x) => x.name === n) || null, insertSheet: (n, at) => { const s = make(n); at === 0 ? sheets.unshift(s) : sheets.push(s); return s; }, getUrl: () => "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/edit", toast() {} };
  for (const n of ["Team chat", "Helper 1", "Helper 2", "Helper 3", "Helper 4"]) book.insertSheet(n); book.getSheetByName("Team chat").cells.push(["Time", "From"]);
  const chain = () => new Proxy({}, { get: () => () => chain() });
  const G = { SpreadsheetApp: { getActive: () => book, newDataValidation: chain, newConditionalFormatRule: chain }, PropertiesService: { getScriptProperties: () => ({ getProperty: (k) => props.get(k) ?? null, setProperty: (k, v) => { assert.equal(typeof v, "string"); props.set(k, v); } }) },
    ScriptApp: { getProjectTriggers: () => [...timers], deleteTrigger: () => timers.pop(), newTrigger: (f) => ({ timeBased: () => ({ everyMinutes: (n) => ({ create: () => timers.push([f, n]) }) }) }) },
    LockService: { getScriptLock: () => ({ tryLock: () => true, releaseLock() {} }) }, Utilities: { formatDate: (d) => new Date(+d + 19800e3).toISOString().slice(5, 16) }, Date: Object.assign(function (x) { return new Date(x); }, { now: () => clock * 1000 }),
    UrlFetchApp: { fetch: async (url, o) => { calls++; assert.equal(url, "https://leadforge.test/api/research/helpers"); assert.equal(o.headers.Authorization, "Bearer lfs_x"); if (mode === "offline") throw new Error("DNS");
      const got = mode === "refused" ? {} : await H.exchange(env, await R.settings(env), JSON.parse(o.payload), clock); return { getResponseCode: () => (mode === "refused" ? 401 : 200), getContentText: () => JSON.stringify(got) }; } } };
  // Google's fetch waits for the answer by itself; the test has to say so.
  const src = readFileSync(new URL("../public/sheet-script.txt", import.meta.url), "utf8").replace("__LEADFORGE__", "https://leadforge.test").replace("__KEY__", "lfs_x").replace("function round_(", "async function round_(").replace("UrlFetchApp.fetch(", "await UrlFetchApp.fetch(");
  const app = new Function(...Object.keys(G), `${src}; return { start, stop, check, swap: () => round_(true) };`)(...Object.values(G));
  const at = (min) => { clock = T + min * MIN; }; const st = () => book.getSheetByName("Status").cells.slice(1, 5).map((r) => r[1]);
  const set = (i, state) => { const r = book.getSheetByName("Status").cells[i]; r[1] = state; r[2] = `${clock}`; };
  const work = (i, n = 99, x = {}) => { const c = book.getSheetByName(`Helper ${i}`).cells; for (let k = 1; k < c.length && n > 0; k++) if (c[k][0] && !c[k][7]) { c[k] = fill(c[k], { Name: `Person ${c[k][0]}`, ...x }); n--; } };
  return { app, at, st, set, work, tab: (n) => book.getSheetByName(n).cells, timers, setMode: (m) => { mode = m; }, calls: () => calls };
}
test("four times done starts the next round by itself, and nothing earlier", async () => {
  const { env } = await ready(30, 20); const g = google(env); assert.equal(await g.app.start(), "New tasks are ready"); assert.deepEqual(g.timers, [["check", 5]]);
  assert.deepEqual(g.st(), ["ready", "ready", "ready", "ready"]); assert.equal(g.tab("Helper 1").filter((r) => r[0] > 0).length, 5); assert.deepEqual(g.tab("Helper 1")[0], H.COLUMNS);
  for (const i of [1, 2, 3, 4]) { g.at(i * 5); g.set(i, "running"); g.work(i, 2); assert.match(await g.app.check(), /Waiting for/); assert.equal(g.st()[i - 1], "running"); g.work(i); g.set(i, "done"); }
  assert.equal(g.calls(), 1, "no call to LeadForge while helpers work"); g.at(25); assert.equal(await g.app.check(), "New tasks are ready");
  assert.equal((await R.unhandled(env)).results.length, 20); assert.deepEqual(g.st(), ["ready", "ready", "done", "done"]); assert.equal(g.tab("Status")[4][4], "No tasks", "only 10 were left for the second round");
  assert.ok(["Helper 1", "Helper 4"].every((n) => g.tab(n).slice(1).every((r) => !r[7]))); assert.deepEqual(g.tab("Status")[7].slice(0, 2), ["Round", 2]); assert.match(g.tab("Status")[8][1], /20 to LeadForge, 0 second try/);
  g.app.stop(); assert.equal(g.timers.length, 0);
});
test("a helper that broke off, forgot its status or lied is put right", async () => {
  const { env } = await ready(20, 20); const g = google(env); await g.app.start();
  g.at(5); g.set(1, "running"); g.work(1, 2); g.work(2); g.set(3, "done"); await g.app.check(); assert.deepEqual(g.st(), ["running", "ready", "ready", "ready"], "done without an answer does not count");
  g.at(20); g.work(1, 1); await g.app.check(); g.at(40); await g.app.check(); assert.deepEqual(g.st(), ["running", "done", "ready", "ready"], "still answering, and a full tab counts as done");
  g.at(56); await g.app.check(); assert.equal(g.st()[0], "ready"); assert.match(g.tab("Status")[1][4], /Stopped halfway/); assert.equal(g.tab("Helper 1").filter((r) => r[7]).length, 4, "its answers stay (3 and the header)");
  g.at(60); g.set(3, "running"); assert.match(await g.app.swap(), /Helper 3 is still running/); assert.equal(g.calls(), 1);
  g.set(3, "ready"); await g.app.check(); g.at(170); assert.match(await g.app.check(), /Waiting for/); g.at(185); assert.equal(await g.app.check(), "New tasks are ready", "after two quiet hours the finished answers go in");
  assert.equal((await R.unhandled(env)).results.length, 8); assert.ok(g.tab("Helper 1").concat(g.tab("Helper 2"), g.tab("Helper 3"), g.tab("Helper 4")).filter((r) => r[0] > 0).length === 12, "the unanswered ones are still there");
});
test("no connection, a wrong key or a swap that broke off lose nothing", async () => {
  const { env, who } = await ready(24, 20); const g = google(env); await g.app.start(); const all = (min) => { g.at(min); for (const i of [1, 2, 3, 4]) { g.work(i, 99, i === 1 ? { Result: "not found", Name: "", Note: "opened 3 pages" } : {}); g.set(i, "done"); } };
  all(10); g.setMode("offline"); assert.match(await g.app.check(), /did not answer/); assert.equal(g.tab("Helper 1")[1][7], "not found"); g.setMode("ok"); g.at(15); assert.match(await g.app.check(), /did not answer/, "waits 15 minutes"); assert.equal(g.calls(), 2);
  g.at(26); g.setMode("refused"); assert.match(await g.app.check(), /refused the key/); g.at(42); g.setMode("breaks"); await assert.rejects(g.app.check()); assert.deepEqual(g.st(), ["done", "done", "done", "done"]);
  g.setMode("ok"); g.at(47); assert.equal(await g.app.check(), "New tasks are ready"); assert.equal(who(1), "leased/sheet", "sending the same answer again was not a second try"); assert.equal((await R.unhandled(env)).results.length, 20);
  assert.match(g.tab("Helper 1").find((r) => r[0] === 1)[1], /^Your note from last time|^Second try/);
});
