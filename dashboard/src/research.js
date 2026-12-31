// Work list for an outside research assistant.
//
// The assistant holds one limited key. With it, it can see the open work, take items, hand in
// results, start its own company searches and ask whether a website is already known. It cannot read
// leads, change them, send anything or see any other part of the dashboard.
// Results wait here until the "research" workflow has opened the links and merged what holds up.
//
// A second, free assistant (Meta AI) goes first, through a Google Sheet, see helpers.js. research_items.who says
// whose turn it is: '' = nobody yet, 'sheet' = Meta AI, 'muse' = Meta AI could not settle it.
import { usageToday } from "./usage.js";

const KEY = "research";
export const TYPES = ["check_person", "find_person", "find_email_style", "find_website", "register_contact", "find_companies"];
export const OUTCOMES = ["found", "partial", "not_found", "deferred", "needs_decision"];
export const LEASE_S = 3 * 3600;
export const MAX_NEXT = 100;            // enough for ten helpers with ten items each
const MAX_RESULTS = 25;
const RETRY_DEFERRED_S = 6 * 3600;
const MAX_ATTEMPTS = 5;
export const AGAIN_S = { not_found: 90 * 86400, found: 180 * 86400, partial: 120 * 86400, needs_decision: 180 * 86400, deferred: 30 * 86400 };
const DISPATCH_GAP_S = 1700;           // at most one merge per half hour
const MAX_DAILY = 2000;                 // only a stop for a runaway loop; more than a day of real work

export const hex = (bytes) => [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
export const sha = async (s) => hex(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s))));
// The working day is counted in India time, like the schedule.
export const dayOf = (t) => new Date((t + 19800) * 1000).toISOString().slice(0, 10);
export const text = (v, n) => String(v == null ? "" : v).replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, n);
export const list = (v, n) => (Array.isArray(v) ? v.slice(0, n) : []);
export const int = (v, lo, hi, d) => { const n = parseInt(v, 10); return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : d; };

export async function settings(env) {
  const row = await env.DB.prepare("SELECT v FROM kv WHERE k = ?").bind(KEY).first();
  return { enabled: false, daily: MAX_DAILY, extra: 0, after: "ask", hash: "", key_created: 0, last_seen: 0, last_dispatch: 0, focus: "", sheet_on: true, sheet_hash: "", sheet_seen: 0, sheet_open: 20, sheet_link: "", ...(row ? JSON.parse(row.v) : {}) };
}
export async function save(env, s, t) {
  await env.DB.prepare("INSERT INTO kv (k, v, updated) VALUES (?, ?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v, updated = excluded.updated")
    .bind(KEY, JSON.stringify(s), t).run();
}

// One field only, so a request that read the settings earlier cannot undo a newer change.
export const patch = (env, field, value) => env.DB.prepare("UPDATE kv SET v = json_set(v, ?, ?) WHERE k = ?").bind(`$.${field}`, value, KEY).run();

// ---------------------------------------------------------------- key
export async function createKey(env, t) {
  const key = "lfr_" + hex(crypto.getRandomValues(new Uint8Array(24)));
  const s = await settings(env);
  await save(env, { ...s, hash: await sha(key), key_created: t, enabled: true }, t);
  return { key };                       // shown once; only its hash is stored
}
// The assistant's key (lfr_), or the key inside the Google Sheet's script (lfs_), which opens only the exchange.
export async function authorized(env, header, field = "hash") {
  const m = String(header || "").match(field === "hash" ? /^Bearer (lfr_[0-9a-f]{48})$/ : /^Bearer (lfs_[0-9a-f]{48})$/);
  if (!m) return null;
  const s = await settings(env);
  if (!s[field]) return null;
  const a = new TextEncoder().encode(await sha(m[1])); const b = new TextEncoder().encode(s[field]);
  let diff = a.length ^ b.length;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ (b[i] || 0);
  return diff === 0 ? s : null;
}

// ---------------------------------------------------------------- handing out work
export const tally = (env, t, name, n) => env.DB.prepare("INSERT INTO research_tally (day, name, n) VALUES (?, ?, ?) ON CONFLICT(day, name) DO UPDATE SET n = n + excluded.n").bind(dayOf(t), name, n);
async function issuedToday(env, t) {
  const r = await env.DB.prepare("SELECT n FROM research_tally WHERE day = ? AND name = 'given'").bind(dayOf(t)).first();
  return r ? r.n : 0;
}
export async function tallied(env, prefix, from, to) {
  const r = await env.DB.prepare("SELECT name, SUM(n) AS n FROM research_tally WHERE day >= ? AND day <= ? GROUP BY name").bind(dayOf(from), dayOf(to)).all();
  return Object.fromEntries(r.results.filter((x) => x.name.startsWith(prefix)).map((x) => [x.name.slice(prefix.length), x.n]));
}
// The free database plan stops answering at its daily limit. The assistant stops well before that.
export const BUSY = "LeadForge's free database allowance for today is nearly used. Stop now, hand in what you have, and go on after 05:30 India time.";
// The daily amount, and on top of it the extra amount for spare capacity (0 when the owner chose "stop").
function room(s, issued) {
  const extra = s.after === "stop" ? 0 : s.extra;
  return { left_today: Math.max(0, s.daily - issued), extra_left: Math.max(0, s.daily + extra - Math.max(issued, s.daily)) };
}
export const READY = "((status = 'open' AND not_before <= ?) OR (status = 'leased' AND lease_until < ?))";
// While the Sheet does the wide work, this assistant sees only what the Sheet could not settle.
const leftovers = (s) => s.focus === "leftovers";
const mine = (s) => (leftovers(s) ? " AND who = 'muse'" : "");
// The reviewer's share, once a week: organisations where Meta AI found a leader but no head of IT, the most important first.
const IT_TITLE = /\b(IT|ICT|CIO|CISO|CTO|CSO|CDO|CMIO)\b|informati|technolog|security|cyber|digital/i;
export const REVIEW = 10;
const REVIEW_GAP_S = 6 * 86400;
async function review(env, s, t) {
  if (!s.enabled || !leftovers(s) || t - (s.reviewed || 0) < REVIEW_GAP_S) return;
  s.reviewed = t; await patch(env, "reviewed", t);
  const r = await env.DB.prepare(`SELECT r.item_id, r.data FROM research_results r JOIN research_items i ON i.id = r.item_id WHERE r.created > ? AND r.verdict IN ('added', 'updated', 'known')
    AND json_extract(r.data, '$.by') = 'meta' AND i.type = 'find_person' AND i.who = 'sheet' AND i.status = 'done' ORDER BY i.priority, i.id LIMIT 500`).bind(t - 30 * 86400).all();
  const ids = [...new Set(r.results.filter((x) => !JSON.parse(x.data).people.some((p) => IT_TITLE.test(p.title))).map((x) => x.item_id))].slice(0, REVIEW);
  if (ids.length) await env.DB.prepare("UPDATE research_items SET status = 'open', who = 'muse', not_before = 0, attempts = 0, updated = ? WHERE id IN (SELECT value FROM json_each(?))").bind(t, JSON.stringify(ids)).run();
}
const seen = (env, s, t) => (t - (s.last_seen || 0) > 300 ? patch(env, "last_seen", t) : null);

export async function nextItems(env, s, want, t) {
  await seen(env, s, t);
  if (!s.enabled) return { items: [], left_today: 0, extra_left: 0, message: "Paused by the owner. Stop for today." };
  if ((await usageToday(env.DB)).paused) return { items: [], left_today: 0, extra_left: 0, message: BUSY };
  await review(env, s, t);
  const before = room(s, await issuedToday(env, t));
  const extra = want.extra === true || want.extra === "1" || want.extra === "true";
  const n = Math.min(int(want.limit, 1, MAX_NEXT, 10), before.left_today + (extra ? before.extra_left : 0));
  if (!n) return { items: [], ...before, message: before.extra_left ? "Today's amount is done. For more, ask with extra=true." : "Today's amount is done. Stop for today." };
  const split = (v) => (Array.isArray(v) ? v : String(v || "").split(",")).map((x) => String(x).trim()).filter(Boolean);
  const types = split(want.type).filter((x) => TYPES.includes(x)); const ids = split(want.ids).map(Number).filter(Number.isInteger).slice(0, MAX_NEXT);
  // Asking for certain items also returns ones that are already reserved, so a batch that broke off can go on.
  const args = [t + LEASE_S, dayOf(t), t, t, t]; let where = (ids.length ? `(${READY} OR (status = 'leased' AND who <> 'sheet'))` : READY) + mine(s);
  if (split(want.type).length) { where += " AND type IN (SELECT value FROM json_each(?))"; args.push(JSON.stringify(types)); }
  if (split(want.ids).length) { where += " AND id IN (SELECT value FROM json_each(?))"; args.push(JSON.stringify(ids)); }
  const again = ids.length ? new Set((await env.DB.prepare("SELECT id FROM research_items WHERE id IN (SELECT value FROM json_each(?)) AND day = ?").bind(JSON.stringify(ids), dayOf(t)).all()).results.map((x) => x.id)) : new Set();
  const r = await env.DB.prepare(`UPDATE research_items SET status = 'leased', lease_until = ?, day = ?, attempts = attempts + 1, updated = ?, who = CASE WHEN who = 'sheet' THEN '' ELSE who END
    WHERE id IN (SELECT id FROM research_items WHERE ${where} ORDER BY priority, id LIMIT ?) RETURNING id, type, payload`).bind(...args, n).all();
  const items = r.results.sort((a, b) => a.id - b.id).map((x) => ({ item_id: x.id, type: x.type, ...JSON.parse(x.payload) }));
  const before_us = await earlier(env, items.map((x) => x.item_id));
  for (const x of items) if (before_us.has(x.item_id)) x.earlier = before_us.get(x.item_id);
  const fresh = items.filter((x) => !again.has(x.item_id)).length;       // going on with a batch does not count twice
  if (fresh) await tally(env, t, "given", fresh).run();
  return { items, ...room(s, await issuedToday(env, t)), message: items.length ? "" : "No such work is waiting." };
}

// What the Sheet already tried, so nobody pays for the same dead end twice.
async function earlier(env, ids) {
  if (!ids.length) return new Map();
  const r = await env.DB.prepare("SELECT item_id, data, note FROM research_results WHERE item_id IN (SELECT value FROM json_each(?)) AND json_extract(data, '$.by') = 'meta' ORDER BY id")
    .bind(JSON.stringify(ids)).all();
  const tries = new Map();
  for (const x of r.results) {
    const d = JSON.parse(x.data); const said = d.people.slice(0, 3).map((p) => [p.name, p.title, p.page_link].filter(Boolean).join(", ")).join("; ");
    tries.set(x.item_id, text(`${tries.get(x.item_id) || ""} Try: Meta AI ${said ? "reported " + said : "found nothing"}. ${x.note ? "LeadForge: " + x.note + ". " : ""}${d.notes ? "Note: " + d.notes : ""}`, 900));
  }
  return tries;
}

// Everything that waits, so the assistant can show it and the owner can choose.
export async function workList(env, s, want, t) {
  await seen(env, s, t); await review(env, s, t);
  const q = (sql, ...a) => env.DB.prepare(sql).bind(...a).all().then((r) => r.results);
  const type = TYPES.includes(want.type) ? want.type : ""; const limit = int(want.limit, 1, 300, 100); const offset = int(want.offset, 0, 1e6, 0);
  const [issued, counts, later, active, done, list] = await Promise.all([
    issuedToday(env, t), q(`SELECT type, COUNT(*) AS n FROM research_items WHERE ${READY}${mine(s)} GROUP BY type`, t, t),
    q("SELECT COUNT(*) AS n FROM research_items WHERE status = 'open' AND not_before > ?" + mine(s), t),
    q("SELECT id, type, payload, lease_until FROM research_items WHERE status = 'leased' AND who <> 'sheet' AND lease_until >= ? ORDER BY id LIMIT 200", t),
    tallied(env, "done:", t, t),
    q(`SELECT id, type, payload FROM research_items WHERE ${READY}${mine(s)} AND (? = '' OR type = ?) ORDER BY priority, id LIMIT ? OFFSET ?`, t, t, type, type, limit, offset),
  ]);
  const waiting = Object.fromEntries(counts.map((x) => [x.type, x.n]));
  const total = type ? waiting[type] || 0 : counts.reduce((a, x) => a + x.n, 0);
  const slim = (x) => { const p = JSON.parse(x.payload); return { item_id: x.id, type: x.type, organisation: p.organisation || p.search || "", website: p.website || "", ...(p.person ? { person: p.person.name } : {}) }; };
  return {
    enabled: s.enabled, daily_amount: s.daily, given_today: issued, ...room(s, issued), when_done: s.after === "stop" || leftovers(s) ? "stop" : "ask_then_continue",
    ...(leftovers(s) ? { note: "Meta AI does the research. This list holds only what it could not settle in two tries, and once a week a few organisations where it found a leader but no head of IT. When it is empty, stop." } : {}),
    waiting, waiting_total: counts.reduce((a, x) => a + x.n, 0), comes_back_later: later[0].n, done_today: done,
    in_progress: active.map((x) => ({ ...slim(x), minutes_left: Math.round((x.lease_until - t) / 60) })),
    items: list.map(slim), next_offset: offset + list.length < total ? offset + list.length : null,
  };
}

// The assistant's own ideas for new companies. Each search becomes a normal item, so its results take the same checks.
export async function startSearches(env, s, body, t) {
  await seen(env, s, t);
  if (!s.enabled) return { searches: [], message: "Paused by the owner. Stop for today." };
  if ((await usageToday(env.DB)).paused) return { searches: [], message: BUSY };
  if (leftovers(s)) return { searches: [], message: "New companies come from Meta AI now. Stop when your list is done." };
  const left = room(s, await issuedToday(env, t)); let free = left.left_today + left.extra_left;
  const wanted = [...new Map(list(body && body.searches, 10).map((x) => text(typeof x === "string" ? x : x && x.search, 240)).filter((x) => x.length >= 10).map((x) => [x.toLowerCase(), x])).values()];
  if (!wanted.length) return { searches: [], message: "Send searches: up to 10 texts such as 'private hospitals with 50 to 500 staff in Coimbatore, India'." };
  const out = [];
  for (const search of wanted) {
    if (free <= 0) { out.push({ search, status: "no_amount_left" }); continue; }
    const r = await env.DB.prepare(`INSERT INTO research_items (key, type, priority, payload, status, lease_until, day, attempts, not_before, created, updated)
      VALUES (?, 'find_companies', 900000, ?, 'leased', ?, ?, 1, 0, ?, ?) ON CONFLICT(key) DO NOTHING RETURNING id`)
      .bind(`own:${(await sha(search.toLowerCase())).slice(0, 32)}`, JSON.stringify({ search, want: "new organisations only", own: true }), t + LEASE_S, dayOf(t), t, t).first();
    if (r) free--;
    out.push(r ? { search, status: "started", item_id: r.id } : { search, status: "already_searched" });
  }
  const started = out.filter((x) => x.item_id).length;
  if (started) await tally(env, t, "given", started).run();
  return { searches: out, ...room(s, await issuedToday(env, t)) };
}

export const domainOf = (v) => { const d = String(v || "").trim().toLowerCase().replace(/^[a-z][a-z0-9+.-]*:\/\//, "").split(/[/?#:]/)[0].replace(/^www\./, "").replace(/\.+$/, ""); return /^(?:[a-z0-9-]+\.)+[a-z]{2,24}$/.test(d) ? d : ""; };
export async function known(env, body) {
  const asked = [...new Set(list(body && body.websites, 200).map(domainOf).filter(Boolean))];
  const r = await env.DB.prepare(`SELECT value AS d FROM json_each(?) WHERE value IN (SELECT domain FROM research_known) OR value IN (SELECT domain FROM prospects)`).bind(JSON.stringify(asked)).all();
  const have = new Set(r.results.map((x) => x.d));
  return { known: asked.filter((d) => have.has(d)), new: asked.filter((d) => !have.has(d)) };
}
export async function saveKnown(env, body) {
  const domains = [...new Set(list(body.domains, 2000).map(domainOf).filter(Boolean))];
  await env.DB.prepare("INSERT OR IGNORE INTO research_known (domain) SELECT value FROM json_each(?)").bind(JSON.stringify(domains)).run();
  return { saved: domains.length };
}

// ---------------------------------------------------------------- taking results
const EMAIL_RE = /^[a-z0-9][a-z0-9._%+'-]{0,63}@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$/i;
const LINK_RE = /^https?:\/\/[^\s/$.?#][^\s]{3,1500}$/i;

function cleanPerson(p, errors, where) {
  const o = {
    name: text(p.name, 120), title: text(p.title, 200), organisation: text(p.organisation, 160), website: text(p.website, 200),
    page_link: text(p.page_link, 1500), exact_text: text(p.exact_text, 600), page_year: text(p.page_year, 20),
    email: text(p.email, 200).toLowerCase(), email_page_link: text(p.email_page_link, 1500) || text(p.page_link, 1500),
    email_exact_text: text(p.email_exact_text, 600) || text(p.exact_text, 600), email_page_year: text(p.email_page_year, 20) || text(p.page_year, 20),
  };
  if (/^(not[ _]?found|none|n\/a|-|—)$/i.test(o.email)) o.email = "";
  if (!o.name) errors.push(`${where}: name is missing`);
  if (!LINK_RE.test(o.page_link)) errors.push(`${where}: page_link must be a full web address`);
  if (o.email) {
    if (!EMAIL_RE.test(o.email)) errors.push(`${where}: "${o.email}" is not an email address`);
    else if (!LINK_RE.test(o.email_page_link)) errors.push(`${where}: email_page_link must be a full web address`);
    else if (!o.email_exact_text.toLowerCase().includes(o.email)) errors.push(`${where}: email_exact_text must contain the email exactly as published`);
  }
  return o;
}
export function cleanResult(raw) {
  const errors = [];
  const outcome = text(raw && raw.outcome, 20).toLowerCase();
  if (!OUTCOMES.includes(outcome)) errors.push(`outcome must be one of: ${OUTCOMES.join(", ")}`);
  const r = {
    outcome, still_there: ["yes", "no", "unclear"].includes(text(raw.still_there, 10).toLowerCase()) ? text(raw.still_there, 10).toLowerCase() : "",
    website: text(raw.website, 200), website_link: text(raw.website_link, 1500), email_domain: text(raw.email_domain, 200).toLowerCase(),
    organisation_status: text(raw.organisation_status, 200), conflicts: text(raw.conflicts, 1200), notes: text(raw.notes, 1200),
    people: list(raw.people, 25).map((p, i) => cleanPerson(p || {}, errors, `people[${i}]`)),
  };
  if (["found", "partial"].includes(outcome) && !r.people.length && !r.website && !r.still_there) errors.push("found or partial needs people, a website or still_there");
  if (outcome === "needs_decision" && !r.conflicts && !r.notes) errors.push("needs_decision needs conflicts or notes");
  return { result: r, errors };
}
export async function submit(env, body, t) {
  const raws = Array.isArray(body && body.results) ? body.results.slice(0, MAX_RESULTS) : [body || {}];
  const ids = raws.map((x) => parseInt(x && x.item_id, 10)).filter(Number.isFinite);
  const known = new Map((await env.DB.prepare("SELECT id, status, attempts, who FROM research_items WHERE id IN (SELECT value FROM json_each(?))")
    .bind(JSON.stringify(ids)).all()).results.map((x) => [x.id, x]));
  const out = []; const writes = []; const taken = {};
  for (const raw of raws) {
    const id = parseInt(raw && raw.item_id, 10);
    const item = known.get(id);
    if (!item) { out.push({ item_id: raw && raw.item_id, status: "rejected", errors: ["unknown item_id"] }); continue; }
    // A network retry of something already handed in must not count twice.
    if (item.who === "sheet") { out.push({ item_id: id, status: "rejected", errors: ["this item is with the other assistant"] }); continue; }
    if (item.status === "done") { out.push({ item_id: id, status: "already_received" }); continue; }
    if (item.status !== "leased") { out.push({ item_id: id, status: "rejected", errors: ["this item was not handed out"] }); continue; }
    const { result, errors } = cleanResult(raw);
    if (errors.length) { out.push({ item_id: id, status: "rejected", errors: errors.slice(0, 8) }); continue; }
    item.status = "done";
    if (result.outcome === "deferred" && item.attempts < MAX_ATTEMPTS) {
      writes.push(env.DB.prepare("UPDATE research_items SET status = 'open', not_before = ?, updated = ? WHERE id = ?").bind(t + RETRY_DEFERRED_S, t, id));
      out.push({ item_id: id, status: "will_retry_later" });
      continue;
    }
    writes.push(
      env.DB.prepare("INSERT INTO research_results (item_id, outcome, data, created, handled) SELECT ?, ?, ?, ?, 0 FROM research_items WHERE id = ? AND status = 'leased'").bind(id, result.outcome, JSON.stringify(result), t, id),
      env.DB.prepare("UPDATE research_items SET status = 'done', not_before = ?, updated = ? WHERE id = ?").bind(t + AGAIN_S[result.outcome], t, id));
    taken[result.outcome] = (taken[result.outcome] || 0) + 1;
    out.push({ item_id: id, status: "accepted" });
  }
  for (const [outcome, n] of Object.entries(taken)) writes.push(tally(env, t, `done:${outcome}`, n));
  if (writes.length) await env.DB.batch(writes);
  return { results: out, accepted: out.filter((x) => x.status === "accepted").length, rejected: out.filter((x) => x.status === "rejected").length };
}

// ---------------------------------------------------------------- the workflow's side
export async function queue(env, body, t) {
  const items = list(body.items, 500).filter((x) => x && TYPES.includes(x.type) && typeof x.key === "string" && x.key && x.payload);
  // With body.diff, a row that did not really change is not written again (its exact place in the queue may drift a little).
  const changed = body.diff ? ` WHERE research_items.type <> excluded.type OR research_items.payload <> excluded.payload
      OR ABS(research_items.priority - excluded.priority) > MAX(300, research_items.priority / 3) OR (status = 'done' AND not_before <= excluded.updated)` : "";
  const st = env.DB.prepare(`INSERT INTO research_items (key, type, priority, payload, status, attempts, not_before, created, updated) VALUES (?, ?, ?, ?, 'open', 0, 0, ?, ?)
    ON CONFLICT(key) DO UPDATE SET type = excluded.type, priority = excluded.priority, payload = excluded.payload, updated = excluded.updated,
      attempts = CASE WHEN status = 'done' AND not_before <= excluded.updated THEN 0 ELSE attempts END,
      who = CASE WHEN status = 'done' AND not_before <= excluded.updated THEN '' ELSE who END,
      status = CASE WHEN status = 'done' AND not_before <= excluded.updated THEN 'open' ELSE status END${changed}`);
  const rows = items.map((x) => st.bind(x.key.slice(0, 200), x.type, int(x.priority, 0, 1e9, 1e6), JSON.stringify(x.payload).slice(0, 4000), t, t));
  for (let i = 0; i < rows.length; i += 50) await env.DB.batch(rows.slice(i, i + 50));
  let removed = 0;
  if (Array.isArray(body.keep)) {        // last page: the keys that are still needed; other open work is dropped
    removed = (await env.DB.prepare("DELETE FROM research_items WHERE status = 'open' AND key NOT IN (SELECT value FROM json_each(?)) AND id NOT IN (SELECT item_id FROM research_results)")
      .bind(JSON.stringify(body.keep.slice(0, 5000).map((k) => String(k).slice(0, 200)))).run()).meta.changes;
  } else if (body.finish_started) {     // last page: drop open work that is no longer needed
    removed = (await env.DB.prepare("DELETE FROM research_items WHERE status = 'open' AND updated < ? AND id NOT IN (SELECT item_id FROM research_results)")
      .bind(int(body.finish_started, 0, 4e9, 0)).run()).meta.changes;
  }
  return { queued: items.length, removed, now: t };
}
export async function unhandled(env) {
  const r = await env.DB.prepare(`SELECT r.id, r.outcome, r.data, r.created, i.type, i.payload FROM research_results r JOIN research_items i ON i.id = r.item_id
    WHERE r.handled = 0 ORDER BY r.id LIMIT 900`).all();
  return { results: r.results.map((x) => ({ id: x.id, type: x.type, created: x.created, item: JSON.parse(x.payload), result: JSON.parse(x.data) })) };
}
export const META_TRIES = 2;            // free tries by Meta AI before the other assistant spends credits
export const SECOND_LOOK = ["check_person", "find_person", "find_email_style", "find_website", "register_contact"];   // worth the other assistant's time
export async function markHandled(env, body, t) {
  const st = env.DB.prepare("UPDATE research_results SET handled = ?, verdict = ?, note = ? WHERE id = ? AND handled = 0");
  const done = list(body.handled, 500).map((x) => ({ id: int(x.id, 0, 1e12, 0), verdict: text(x.verdict, 20), note: text(x.note, 400) }));
  const sheet = new Map((await env.DB.prepare("SELECT id, item_id FROM research_results WHERE id IN (SELECT value FROM json_each(?)) AND handled = 0 AND json_extract(data, '$.by') = 'meta'")
    .bind(JSON.stringify(done.map((x) => x.id))).all()).results.map((x) => [x.id, x.item_id]));
  const rows = done.map((x) => st.bind(t, x.verdict, x.note, x.id));
  const verdicts = {}; for (const x of done) { const k = `${sheet.has(x.id) ? "sheet:" : ""}merged:${x.verdict}`; verdicts[k] = (verdicts[k] || 0) + 1; }
  for (const [k, n] of Object.entries(verdicts)) rows.push(tally(env, t, k, n));
  // Something Meta AI claimed did not hold up: it tries once more, then the other assistant gets a turn. Unless another row settled it.
  const again = [...new Set(done.filter((x) => sheet.has(x.id) && ["refused", "unproven"].includes(x.verdict)).map((x) => sheet.get(x.id)))];
  if (again.length) rows.push(env.DB.prepare(`UPDATE research_items SET status = 'open', not_before = 0,
    who = CASE WHEN (SELECT COUNT(*) FROM research_results r WHERE r.item_id = research_items.id AND json_extract(r.data, '$.by') = 'meta') < ${META_TRIES} THEN 'sheet' ELSE 'muse' END, attempts = 0, updated = ? WHERE id IN (SELECT value FROM json_each(?))
    AND who = 'sheet' AND status = 'done' AND type IN (SELECT value FROM json_each(?))
    AND NOT EXISTS (SELECT 1 FROM research_results r WHERE r.item_id = research_items.id AND r.verdict IN ('added', 'updated', 'known'))`).bind(t, JSON.stringify(again), JSON.stringify(SECOND_LOOK)));
  for (let i = 0; i < rows.length; i += 50) await env.DB.batch(rows.slice(i, i + 50));
  return { handled: done.length };
}
// Finished work that is not due again: the refill leaves it out, so it takes no place on the list.
export async function finished(env, t) {
  const [done, rounds] = await Promise.all([env.DB.prepare("SELECT key FROM research_items WHERE status = 'done' AND not_before > ?").bind(t).all(),
    env.DB.prepare("SELECT i.key, COUNT(*) AS n FROM research_results r JOIN research_items i ON i.id = r.item_id WHERE i.type = 'find_companies' GROUP BY i.id").all()]);
  return { keys: done.results.map((x) => x.key), rounds: Object.fromEntries(rounds.results.map((x) => [x.key, x.n])) };      // rounds: how often each search for new companies was done
}
export async function companies(env) {
  return { companies: (await env.DB.prepare("SELECT domain, name, size, region, industry FROM prospects").all()).results };
}

// ---------------------------------------------------------------- the dashboard's side
export async function overview(env, t) {
  const s = await settings(env);
  const q = (sql, ...a) => env.DB.prepare(sql).bind(...a).all().then((r) => r.results);
  const [waiting, today, outcomes, verdicts, unmerged, last, sheet, turns] = await Promise.all([
    q("SELECT type, COUNT(*) AS n FROM research_items WHERE status = 'open' GROUP BY type"), issuedToday(env, t),
    tallied(env, "done:", t - 6 * 86400, t), tallied(env, "merged:", t - 6 * 86400, t),
    q("SELECT COUNT(*) AS n FROM research_results WHERE handled = 0"),
    q(`SELECT r.id, r.outcome, r.data, r.created, r.handled, r.verdict, r.note, i.type, i.payload FROM research_results r JOIN research_items i ON i.id = r.item_id ORDER BY r.id DESC LIMIT 40`),
    tallied(env, "sheet:", t - 6 * 86400, t), q("SELECT who, COUNT(*) AS n FROM research_items WHERE (status = 'leased' AND who = 'sheet') OR (status = 'open' AND who = 'muse') GROUP BY who"),
  ]);
  const map = (rows, k) => Object.fromEntries(rows.map((x) => [x[k], x.n]));
  return {
    enabled: s.enabled, daily: s.daily, extra: s.extra, after: s.after, has_key: !!s.hash, key_created: s.key_created, last_seen: s.last_seen, now: t,
    focus: s.focus || "all", sheet: { on: s.sheet_on, has_key: !!s.sheet_hash, last_seen: s.sheet_seen, open: s.sheet_open, link: s.sheet_link, week: sheet, in_sheet: map(turns, "who").sheet || 0, for_muse: map(turns, "who").muse || 0 },
    waiting: map(waiting, "type"), given_today: today, outcomes, verdicts: { ...verdicts, ...(unmerged[0].n ? { waiting: unmerged[0].n } : {}) },
    recent: last.map((x) => { const d = JSON.parse(x.data); const p = JSON.parse(x.payload);
      return { id: x.id, type: x.type, outcome: x.outcome, by: d.by || "", created: x.created, verdict: x.handled ? x.verdict : "waiting", note: x.note || d.conflicts || d.notes || "",
        organisation: p.organisation || p.search || "", people: d.people.slice(0, 5).map((y) => ({ name: y.name, title: y.title, email: y.email, link: y.email_page_link || y.page_link })) }; }),
  };
}
export async function update(env, body, t) {
  const s = await settings(env);
  if (typeof body.enabled === "boolean") s.enabled = body.enabled;
  if (body.daily != null) s.daily = int(body.daily, 5, MAX_DAILY, s.daily);
  if (body.extra != null) s.extra = int(body.extra, 0, 1000, s.extra);
  if (["ask", "stop"].includes(body.after)) s.after = body.after;
  if (["all", "leftovers"].includes(body.focus)) s.focus = body.focus;
  if (typeof body.sheet_on === "boolean") s.sheet_on = body.sheet_on;
  if (body.sheet_open != null) s.sheet_open = int(body.sheet_open, 4, 100, s.sheet_open);
  await save(env, s, t);
  return overview(env, t);
}

// Start the workflow when results are waiting, when work runs low, or once a day.
export async function dueForRun(env, t) {
  const s = await settings(env);
  if (t - (s.last_dispatch || 0) < DISPATCH_GAP_S) return false;
  const w = await env.DB.prepare("SELECT COUNT(*) AS n, MAX(created) AS newest FROM research_results WHERE handled = 0").first();
  if (w.n && (w.n >= 40 || t - w.newest > 900)) return true;
  if (t - (s.last_dispatch || 0) > 20 * 3600) return true;
  if (!s.enabled || t - (s.last_dispatch || 0) < 6 * 3600) return false;
  return (await env.DB.prepare("SELECT COUNT(*) AS n FROM (SELECT 1 FROM research_items WHERE status = 'open' AND not_before <= ? LIMIT 300)").bind(t).first()).n < Math.min(s.daily, 300);
}
export async function markDispatched(env, t) {
  await env.DB.prepare("INSERT OR IGNORE INTO kv (k, v, updated) VALUES (?, ?, ?)").bind(KEY, JSON.stringify(await settings(env)), t).run();
  await patch(env, "last_dispatch", t);
}
