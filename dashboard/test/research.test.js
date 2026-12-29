import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import * as R from "../src/research.js";

// D1's interface on top of real SQLite, so the SQL itself is tested.
function fakeEnv() {
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  const prepare = (sql, args = []) => ({ bind: (...a) => prepare(sql, a), first: async () => db.prepare(sql).get(...args) ?? null,
    all: async () => ({ results: db.prepare(sql).all(...args) }), run: async () => ({ meta: { changes: Number(db.prepare(sql).run(...args).changes) } }) });
  return { DB: { prepare, batch: async (l) => { for (const s of l) await s.run(); } }, db };
}
const T = 1_800_000_000;
const item = (n, x = {}) => ({ key: `k${n}`, type: "find_person", priority: n, payload: { organisation: `Org ${n}`, website: `org${n}.com` }, ...x });
const person = (x = {}) => ({ name: "Jane Doe", title: "CISO", page_link: "https://org1.com/team", exact_text: "Jane Doe, CISO", email: "Jane.Doe@org1.com",
  email_page_link: "https://org1.com/contact", email_exact_text: "Write to jane.doe@org1.com", page_year: "2026", ...x });
async function ready(n = 5, daily = 100) {
  const env = fakeEnv(); const { key } = await R.createKey(env, T);
  await R.update(env, { daily, extra: 300 }, T); await R.queue(env, { items: Array.from({ length: n }, (_, i) => item(i + 1)) }, T);
  return { env, key, s: await R.settings(env) };
}

test("only the exact key works, and a new key replaces the old one", async () => {
  const { env, key } = await ready();
  assert.ok(await R.authorized(env, `Bearer ${key}`));
  for (const bad of ["", null, key, `Bearer ${key}0`, `Bearer lfr_${"0".repeat(48)}`]) assert.equal(await R.authorized(env, bad), null);
  assert.ok(!JSON.stringify(env.db.prepare("SELECT v FROM kv").all()).includes(key));
  await R.createKey(env, T + 1);
  assert.equal(await R.authorized(env, `Bearer ${key}`), null);
});
test("two runs never get the same item, and an expired item comes back", async () => {
  const { env, s } = await ready(5);
  const a = await R.nextItems(env, s, { limit: 3 }, T); const b = await R.nextItems(env, s, { limit: 10 }, T);
  assert.deepEqual([a.items.length, b.items.length], [3, 2]);
  assert.equal(new Set([...a.items, ...b.items].map((x) => x.item_id)).size, 5);
  assert.equal(a.items[0].organisation, "Org 1");
  assert.equal((await R.nextItems(env, s, { limit: 10 }, T + 60)).items.length, 0);
  assert.equal((await R.nextItems(env, s, { limit: 10 }, T + R.LEASE_S + 1)).items.length, 5);
});
test("the daily amount and the off switch hold", async () => {
  const { env } = await ready(60, 30); await R.update(env, { after: "stop" }, T); const s = await R.settings(env);
  assert.equal((await R.nextItems(env, s, { limit: 25 }, T)).items.length, 25);
  const b = await R.nextItems(env, s, { limit: 25, extra: true }, T); assert.deepEqual([b.items.length, b.left_today, b.extra_left], [5, 0, 0]);
  assert.equal((await R.nextItems(env, s, { limit: 25 }, T)).items.length, 0);
  assert.equal((await R.nextItems(env, s, { limit: 25 }, T + 86400)).items.length, 25);
  await R.update(env, { enabled: false }, T);
  assert.match((await R.nextItems(env, await R.settings(env), { limit: 5 }, T + 2 * 86400)).message, /Paused/);
});
test("a result needs proof, a retry does not count twice, and unknown items are refused", async () => {
  const { env, s } = await ready(3); const [i] = (await R.nextItems(env, s, { limit: 1 }, T)).items;
  const send = async (x) => (await R.submit(env, { item_id: i.item_id, outcome: "found", people: [person()], ...x }, T)).results[0];
  assert.match((await send({ people: [person({ email_exact_text: "Contact Jane" })] })).errors[0], /exactly as published/);
  assert.match((await send({ people: [person({ page_link: "org1.com" })] })).errors[0], /page_link/);
  assert.match((await send({ people: [] })).errors[0], /needs people/);
  assert.match((await send({ outcome: "maybe" })).errors[0], /outcome/);
  assert.equal((await send({})).status, "accepted"); assert.equal((await send({})).status, "already_received");
  assert.equal((await R.submit(env, { item_id: 999, outcome: "not_found" }, T)).results[0].status, "rejected");
  assert.equal((await R.submit(env, { item_id: 3, outcome: "not_found" }, T)).results[0].status, "rejected", "item 3 was not handed out");
  const w = await R.unhandled(env); assert.equal(w.results.length, 1); assert.equal(w.results[0].result.people[0].email, "jane.doe@org1.com");
  await R.markHandled(env, { handled: [{ id: w.results[0].id, verdict: "added", note: "ok" }] }, T);
  assert.equal((await R.unhandled(env)).results.length, 0);
});
test("could-not-check comes back the same day, not-found waits 90 days", async () => {
  const { env, s } = await ready(2); const it = (await R.nextItems(env, s, { limit: 2 }, T)).items;
  const r = await R.submit(env, { results: [{ item_id: it[0].item_id, outcome: "deferred" }, { item_id: it[1].item_id, outcome: "not_found" }] }, T);
  assert.deepEqual(r.results.map((x) => x.status), ["will_retry_later", "accepted"]);
  assert.deepEqual((await R.nextItems(env, s, { limit: 5 }, T + 7 * 3600)).items.map((x) => x.item_id), [it[0].item_id]);
  await R.queue(env, { items: [item(2)] }, T + 80 * 86400); assert.equal((await R.nextItems(env, s, { limit: 5 }, T + 80 * 86400)).items.some((x) => x.item_id === it[1].item_id), false);
  await R.queue(env, { items: [item(2)] }, T + 91 * 86400); assert.ok((await R.nextItems(env, s, { limit: 5 }, T + 91 * 86400)).items.some((x) => x.item_id === it[1].item_id));
});
test("finished work is reported until it is due again", async () => {
  const { env, s } = await ready(3); const it = (await R.nextItems(env, s, { limit: 2 }, T)).items;
  await R.submit(env, { results: [{ item_id: it[0].item_id, outcome: "not_found" }] }, T);
  const key = (await env.DB.prepare("SELECT key FROM research_items WHERE id = ?").bind(it[0].item_id).first()).key;
  assert.deepEqual((await R.finished(env, T + 60)).keys, [key]); assert.deepEqual((await R.finished(env, T + 91 * 86400)).keys, []);
});
test("refilling the list drops open work that is no longer needed and keeps the rest", async () => {
  const { env } = await ready(4);
  const r = await R.queue(env, { items: [item(1), item(2), { key: "x", type: "delete_everything", payload: {} }], finish_started: T + 10 }, T + 10);
  assert.deepEqual([r.queued, r.removed], [2, 2]);
  const o = await R.overview(env, T + 10); assert.deepEqual(o.waiting, { find_person: 2 }); assert.equal("hash" in o, false);
});
test("the workflow starts for waiting results, for a short list, and once a day", async () => {
  const { env, s } = await ready(3, 5);
  assert.equal(await R.dueForRun(env, T), true); await R.markDispatched(env, T); assert.equal(await R.dueForRun(env, T + 1800), false);
  assert.equal(await R.dueForRun(env, T + 4000), false); assert.equal(await R.dueForRun(env, T + 7 * 3600), true, "fewer open items than a day needs");
  const [i] = (await R.nextItems(env, s, { limit: 1 }, T)).items; await R.submit(env, { item_id: i.item_id, outcome: "found", people: [person()] }, T + 3700);
  assert.equal(await R.dueForRun(env, T + 3800), false, "the assistant may still be sending"); assert.equal(await R.dueForRun(env, T + 4700), true);
});

test("the whole list is visible without taking anything, and work can be chosen", async () => {
  const { env, s } = await ready(3); await R.queue(env, { items: [item(7, { type: "check_person", payload: { organisation: "Seven", website: "seven.com", person: { name: "Al Bo" } } })] }, T);
  const w = await R.workList(env, s, {}, T);
  assert.deepEqual([w.waiting, w.waiting_total, w.left_today, w.extra_left, w.given_today], [{ find_person: 3, check_person: 1 }, 4, 100, 300, 0]);
  assert.deepEqual(w.items.at(-1), { item_id: 4, type: "check_person", organisation: "Seven", website: "seven.com", person: "Al Bo" });
  const p = await R.workList(env, s, { type: "find_person", limit: "2" }, T); assert.deepEqual([p.items.length, p.next_offset], [2, 2]);
  assert.equal((await R.workList(env, s, { type: "find_person", limit: "2", offset: "2" }, T)).next_offset, null);
  assert.deepEqual((await R.nextItems(env, s, { type: "check_person", limit: 50 }, T)).items.map((x) => x.item_id), [4]);
  assert.deepEqual((await R.nextItems(env, s, { ids: "3,99" , limit: 50 }, T)).items.map((x) => x.item_id), [3]);
  assert.equal((await R.nextItems(env, s, { type: "nonsense", limit: 50 }, T)).items.length, 0);
  assert.deepEqual((await R.workList(env, s, {}, T + 60)).in_progress.map((x) => [x.item_id, x.minutes_left]), [[3, 179], [4, 179]]);
});
test("ten helpers can share a hundred items, and spare capacity needs an explicit extra", async () => {
  const { env, s } = await ready(130); const a = await R.nextItems(env, s, { limit: 100 }, T);
  assert.deepEqual([a.items.length, a.left_today, a.extra_left], [100, 0, 300]);
  const b = await R.nextItems(env, s, { limit: 10 }, T); assert.equal(b.items.length, 0); assert.match(b.message, /extra=true/);
  assert.equal((await R.nextItems(env, s, { limit: 10, extra: "true" }, T)).items.length, 10);
});
test("the assistant can start its own searches within the amount, never the same one twice", async () => {
  const { env } = await ready(1, 5); await R.update(env, { extra: 1 }, T); const s = await R.settings(env);
  const texts = ["Hospitals in Salem, India", "hospitals in salem, india", "Labs in Erode, India", "x"];
  const a = await R.startSearches(env, s, { searches: texts }, T); assert.deepEqual(a.searches.map((x) => x.status), ["started", "started"]);
  assert.equal((await R.startSearches(env, s, { searches: texts }, T)).searches[0].status, "already_searched");
  const c = await R.startSearches(env, s, { searches: Array.from({ length: 10 }, (_, i) => `Manufacturers in city number ${i}`) }, T);
  assert.deepEqual(c.searches.map((x) => x.status).filter((x) => x === "started").length, 4);
  const id = a.searches[0].item_id;
  assert.equal((await R.submit(env, { item_id: id, outcome: "found", people: [person({ website: "new.org", organisation: "New" })] }, T)).results[0].status, "accepted");
  await R.queue(env, { items: [item(1)], finish_started: T + 9 }, T + 9); assert.equal((await R.workList(env, s, {}, T + 9)).in_progress.length, 5, "a refill never drops its running searches");
  await R.update(env, { enabled: false }, T); assert.match((await R.startSearches(env, await R.settings(env), { searches: texts }, T)).message, /Paused/);
});
test("a known website is recognised in any spelling", async () => {
  const { env } = await ready(1); await R.saveKnown(env, { domains: ["acme.com", "bad domain", "b.org"] });
  assert.deepEqual(await R.known(env, { websites: ["https://www.Acme.com/about", "new.in", "nonsense", "http://b.org"] }), { known: ["acme.com", "b.org"], new: ["new.in"] });
});
test("a batch that broke off can go on, and the cap only stops a runaway loop", async () => {
  const { env, s } = await ready(8); const a = (await R.nextItems(env, s, { limit: 5 }, T)).items.map((x) => x.item_id);
  await R.submit(env, { item_id: a[0], outcome: "not_found" }, T + 60);
  const open = (await R.workList(env, s, {}, T + 120)).in_progress.map((x) => x.item_id); assert.deepEqual(open, a.slice(1));
  const again = await R.nextItems(env, s, { ids: a, limit: 50 }, T + 120);
  assert.deepEqual(again.items.map((x) => x.item_id), a.slice(1), "a finished item is not handed out again"); assert.equal(again.items[0].organisation, "Org 2");
  assert.equal((await R.workList(env, s, {}, T + 120)).given_today, 5, "going on does not count twice");
  assert.equal((await R.nextItems(env, s, { limit: 5 }, T + 120)).items.length, 3, "others still get only free items");
  assert.equal((await R.update(env, { daily: 99999 }, T)).daily, 2000);
});
