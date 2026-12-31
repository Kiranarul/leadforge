// Meta AI's helpers: the free first pass.
//
// Meta AI gives up early on long lists, and can be scheduled once an hour at most. So the work is cut for it:
// one Google Sheet with four helper tabs, five tasks per tab, one simple question per row with ready searches,
// and the answer goes into the same row. One hourly run does all four tabs. A fifth tab, "Team chat", is where
// the two assistants write to each other; LeadForge adds one line about what held up.
// A free timer inside the Sheet (public/sheet-script.txt) watches the tab "Status". When every helper is done, it
// swaps answers for new tasks with one call, exchange(). Nobody spends credits on it, and nobody checks the answers: the "research" workflow opens every page for free. What fails gets a second try by Meta AI with
// other searches, and only then goes to Muse (who = 'muse').
import { usageToday } from "./usage.js";
import { AGAIN_S, BUSY, META_TRIES, READY, SECOND_LOOK, cleanResult, dayOf, domainOf, hex, int, list, patch, save, settings, sha, tally, text } from "./research.js";

export const HOLD_S = 3 * 86400;        // a task nobody answers goes to the end of the list after this
export const HELPERS = 4;               // tabs in the Sheet; the prompts name them, so the number is fixed
const MAX_ROWS = 400;
const LINK_RE = /^https?:\/\/[^\s/$.?#][^\s]{3,1500}$/i;
const EMAIL_RE = /^[a-z0-9][a-z0-9._%+'-]{0,63}@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$/i;
// Search results, sign-in walls and contact databases prove nothing.
const NO_PROOF = /^https?:\/\/(?:[^/]*\.)?(?:linkedin\.com|zoominfo\.com|rocketreach\.co|contactout\.com|apollo\.io|lusha\.com|hunter\.io|signalhire\.com|bing\.com|duckduckgo\.com|meta\.ai|google\.[a-z.]+\/search)/i;

export async function createSheetKey(env, t) {
  const key = "lfs_" + hex(crypto.getRandomValues(new Uint8Array(24)));
  await save(env, { ...(await settings(env)), sheet_hash: await sha(key) }, t);
  return { key };                       // goes straight into the copied script; only its hash is stored
}

// ---------------------------------------------------------------- one row per answer
export const COLUMNS = ["Task", "What to do", "Searches to try", "Organisation", "Website", "Person", "Place",
  "Result", "Name", "Job title", "Website found", "Page link", "Copied text", "Year", "Email", "Email page link", "Confidence", "Note"];
const FIELD = ["task", "", "", "organisation", "site", "", "", "result", "name", "title", "website", "link", "text", "year", "email", "email_link", "confidence", "note"];
const LINES = { find_email_style: 2, find_companies: 5 };      // answers wanted per task
// Searches for new companies: one per helper in every run, before any other work, because they keep the whole list alive. More would be too much: each is five rows. One that still brings new companies comes back soon.
const SEARCHES = HELPERS; const NEW_ENOUGH = 2; const SEARCH_AGAIN_S = 3 * 86400; const SKIP_LIST = 4000;

export function whatToDo(type, p) {
  const org = p.organisation || p.website || "this organisation"; const who = p.person ? p.person.name : "this person"; const job = p.person && p.person.title ? ` as ${p.person.title}` : "";
  return {
    check_person: `Does ${who} still work at ${org}${job}? Yes: Result "found" and the page that shows it. Someone else has the job now: Result "left", and the name and page of that new person. Search the name alone too: a newer page may show another employer.`,
    find_person: `Who is the head of IT or information security at ${org}? CISO first, then CIO, CTO, IT director or IT manager. Do all searches for this person first. If no page names one, give the person who runs the organisation: CEO, managing director, COO, administrator, owner or founder. One person is enough, and "not found" is right only if you found neither. Then search that name once more: if a newer page shows another employer, the person has left, so look for the successor.${p.have && p.have.length ? ` We already have ${p.have.join(", ")}: do not give them again. If they are the only ones you find, write "not found".` : ""}`,
    find_email_style: `Find one staff member of ${org} whose own work email is written out on a public page. Not info@ or contact@. Each row needs a different person. For this question an older page is fine too; write its year.`,
    find_website: `Our website for ${org} is closed or moved. Find the official website of today. Fill in only Website found and Page link.`,
    register_contact: `Find the official website of ${org}${p.also && p.also.length ? `, known to the public as ${p.also.join(" or ")},` : ""}${p.place ? ` in ${p.place}` : ""} (Website found), and a page that shows ${who} working there${job}.`,
    find_companies: `Find 5 organisations that we do not have yet: ${p.search || org}. Each row is another one: its name under Organisation, its own website under Website found, and its head of IT or information security, or if no page names one, the person who runs it. Page link and Copied text are for that person. If there are no more new ones, write "not found" in the rows that are left.`,
  }[type] || "";
}
// Ready searches, because "try harder" does not help an assistant that works alone. The second try looks in other places.
export function searches(type, p, second) {
  const o = `"${p.organisation || p.website || ""}"`; const w = p.website || ""; const who = p.person ? `"${p.person.name}"` : ""; const at = p.place ? ` ${p.place}` : "";
  const site = w ? [`site:${w} management team leadership`] : [];
  const door = p.also && p.also.length ? `"${p.also[0]}"` : o;             // the name the public knows, when it is not the registered one
  const first = {
    check_person: [`${who} ${o}`, ...(w ? [`site:${w} ${who}`] : []), `${o} ${p.person && p.person.title ? p.person.title : "IT head"}`],
    find_person: [`${o} CISO OR "information security"`, `${o} CIO OR CTO OR "IT director" OR "IT head"`, ...site, `${o} CEO OR "managing director" OR COO OR owner`],
    find_email_style: [`"@${w}"`, `site:${w} email contact department`, `"@${w}" filetype:pdf`],
    find_website: [`${o} official website`, `${o} new website OR merged OR renamed`],
    register_contact: [`${door}${at} official website`, `${who} ${door}`, `${o}${at} leadership`],
    find_companies: [`${p.search || ""}`, `list of ${p.search || ""}`, `${p.search || ""} head of IT`],
  }[type] || [];
  const other = {
    check_person: [`${who} ${o} speaker OR award OR interview`, `${o} annual report ${p.person && p.person.title ? p.person.title : "IT"}`, `${o} appoints OR appointed CIO OR CISO`],
    find_person: [`${o} cybersecurity speaker OR panel OR webinar`, `${o} appoints chief information officer`, `${o} annual report OR tender "information technology"`, `${o} founder OR president OR administrator OR "chief executive"`],
    find_email_style: [`"@${w}" conference OR research OR author`, `"@${w}" press release contact`, `"@${w}" tender OR vendor OR careers`],
    find_website: [`${o} address phone`, `${o} press release`],
    register_contact: [`${door}${at} address phone`, `${door} press release OR news`, `${who}${at}`],
    find_companies: [`${p.search || ""} association members`, `${p.search || ""} award winners`, `${p.search || ""} hiring IT manager`, `largest ${p.search || ""}`],
  }[type] || [];
  return (second ? other : first).map((x) => x.trim()).filter((x) => x.length > 4).join("  ;  ");
}
function taskRows(x) {
  const p = JSON.parse(x.payload); const blank = Array(COLUMNS.length - 7).fill("");
  const again = x.fix ? `Missing last time: ${x.fix}. ` : x.before ? `Second try, look in other places. ${x.before} ` : "";
  const n = LINES[x.type] || 1; const skip = (i) => (!x.skip ? "" : i ? " Skip the websites named in the first row of this task." : ` We already have these, so skip them: ${x.skip}.`);
  return Array.from({ length: n }, (_, i) => [x.id, `${again}${n > 1 ? `(${i + 1} of ${n}) ` : ""}${whatToDo(x.type, p)}${skip(i)}`, searches(x.type, p, !!x.before || !!x.second), p.organisation || "", p.website || "", (p.person || {}).name || "", p.place || "", ...blank]);
}

// ---------------------------------------------------------------- reading the answers
function kind(x) {
  const w = x.result.toLowerCase();
  if (/time ?-?out|timed out|out of time|too slow|blocked|try later/.test(w)) return "";      // not answered: it stays for the next run
  if (/\bleft\b|no longer|replaced/.test(w)) return "left";
  if (/not|none|nothing|\bno\b|unsure|unclear/.test(w)) return "not_found";
  return /found|yes|still|partial/.test(w) || x.name || (x.website && x.link) ? "found" : "";
}
const lower = (s) => s.toLowerCase().replace(/[^a-z0-9]/g, "");
// What is missing in one row, in words an assistant can act on.
function missing(type, x) {
  if (x.kind === "not_found" || (x.kind === "left" && !x.name)) return "";
  if (!x.name && type !== "find_website") return "the person's name";
  if (type === "find_companies" && !x.organisation) return "the organisation's name under Organisation";
  if (!LINK_RE.test(x.link)) return "the full page link, starting with https://";
  if (NO_PROOF.test(x.link)) return "a page that counts as proof, not LinkedIn, a contact database or a search result";
  if (["find_website", "register_contact", "find_companies"].includes(type) && !x.website) return "the organisation's own website";
  if (type === "find_website") return "";
  if (!x.title && type !== "find_email_style") return "the job title as the page shows it";
  if (!x.text) return "the words copied from the page";
  if (x.email && !EMAIL_RE.test(x.email)) return "the complete email address, or an empty field";
  if (x.email && x.email_link && (!LINK_RE.test(x.email_link) || NO_PROOF.test(x.email_link))) return "a public page that shows the email";
  if (type === "find_email_style" && !x.email) return "the email address";
  return "";
}
function resultOf(type, payload, rows) {
  const people = rows.filter((x) => x.name && ["found", "left"].includes(x.kind)).map((x) => ({
    name: x.name, title: x.title, organisation: x.organisation, website: x.website, page_link: x.link, exact_text: x.text, page_year: x.year,
    email: x.email, email_page_link: x.email_link || x.link, email_exact_text: x.text.toLowerCase().includes(x.email.toLowerCase()) ? x.text : x.email, email_page_year: x.year }));
  const site = rows.find((x) => x.website && x.kind === "found"); const asked = lower((payload.person || {}).name || "");
  const left = type === "check_person" && rows.some((x) => x.kind === "left" && x.name && lower(x.name) !== asked);
  const there = type === "check_person" && !left && people.some((p) => lower(p.name) === asked);
  const { result, errors } = cleanResult({
    outcome: people.some((p) => p.email) || (type === "find_website" && site) ? "found" : people.length ? "partial" : "not_found", people,
    still_there: left ? "no" : there ? "yes" : "", website: site && type !== "find_companies" ? site.website : "", website_link: site ? site.link : "",
    notes: rows.map((x) => x.note).filter(Boolean).join(" | ") });
  return { result: { ...result, by: "meta" }, errors };
}
// The tabs come back as they are: lines of cells, or objects with the column names.
function readRow(r) {
  const at = (i) => (Array.isArray(r) ? r[i] : r && typeof r === "object" ? r[COLUMNS[i]] ?? r[COLUMNS[i].toLowerCase().replace(/ /g, "_")] : "");
  const max = { link: 1500, email_link: 1500, text: 600, note: 300, result: 40, year: 20 }; const x = {};
  FIELD.forEach((f, i) => { if (f) x[f] = text(at(i), max[f] || 200); });
  x.task = int(x.task.replace(/\D+/g, ""), 1, 1e12, 0); x.email = x.email.replace(/^mailto:/i, "");
  if (/^(not[ _]?found|none|n\/a|unknown|-|—)$/i.test(x.email)) x.email = "";
  for (const k of ["name", "title", "link", "website"]) if (/^(not[ _]?found|none|n\/a|unknown|-|—)$/i.test(x[k])) x[k] = "";
  if (/low|medium|high/i.test(x.confidence)) x.note = `${x.note ? x.note + ". " : ""}Confidence ${x.confidence.toLowerCase()}`;
  x.kind = kind(x); return x;
}

function sameTask(item, x) {
  const p = JSON.parse(item.payload); const a = lower(x.organisation); const [c, d] = [lower(x.site), lower(p.website || "")];
  if (item.type === "find_companies" || (!a && !c)) return true;             // there the helper writes the organisation itself
  return [p.organisation, ...(p.also || [])].map((n) => lower(n || "")).some((b) => a && b && (a.includes(b) || b.includes(a))) || !!(c && d && (c.includes(d) || d.includes(c)));
}
// ---------------------------------------------------------------- companies we already have
// One company, one website: www.x.com, x.com and city.x.com are the same.
const baseOf = (d) => { const p = d.split("."); return p.slice(/^(?:(?:co|com|org|net|ac|edu|gov|nic|gen|ind|res)\.[a-z]{2}|[a-z]{2}\.us)$/.test(p.slice(-2).join(".")) ? -3 : -2).join("."); };
async function alreadyHave(env, websites) {
  const asked = [...new Set(websites.map(domainOf).filter(Boolean).flatMap((d) => [d, baseOf(d)]))]; if (!asked.length) return new Set();
  const have = new Set((await env.DB.prepare("SELECT value AS d FROM json_each(?) WHERE value IN (SELECT domain FROM research_known) OR value IN (SELECT domain FROM prospects)").bind(JSON.stringify(asked)).all()).results.map((x) => baseOf(x.d)));
  // Named in the last hour or so, and not merged yet.
  for (const r of (await env.DB.prepare("SELECT p.value ->> '$.website' AS w FROM research_results r JOIN research_items i ON i.id = r.item_id, json_each(r.data, '$.people') p WHERE r.handled = 0 AND i.type = 'find_companies'").all()).results) if (r.w) have.add(baseOf(domainOf(r.w)));
  return have;
}
// What we have in the cities of these searches, so nobody spends time on it. The check after the search catches the rest.
async function skipLists(env, items) {
  const city = (x) => JSON.parse(x.payload).city || ""; const cities = JSON.stringify([...new Set(items.map(city).filter(Boolean))]); const lists = new Map();
  if (cities === "[]") return lists;
  const add = (c, w) => { const d = domainOf(w); if (d) lists.set(c, (lists.get(c) || new Set()).add(d)); };
  for (const r of (await env.DB.prepare("SELECT region AS c, domain AS w FROM prospects WHERE region IN (SELECT value FROM json_each(?)) ORDER BY added DESC").bind(cities).all()).results) add(r.c, r.w);
  for (const r of (await env.DB.prepare(`SELECT i.payload ->> '$.city' AS c, p.value ->> '$.website' AS w FROM research_items i JOIN research_results r ON r.item_id = i.id, json_each(r.data, '$.people') p
    WHERE i.type = 'find_companies' AND i.payload ->> '$.city' IN (SELECT value FROM json_each(?))`).bind(cities).all()).results) add(r.c, r.w);
  return new Map(items.map((x) => [x.id, [...(lists.get(city(x)) || [])]]));
}
const HAVE = "Already in LeadForge: ";

async function takeRows(env, body, t) {
  const all = list(body.rows, MAX_ROWS).map(readRow); const rows = all.filter((x) => x.task && x.kind);
  const sum = { received: 0, second_try: 0, to_you: 0, incomplete: 0, not_needed: 0, not_ours: all.filter((x) => !x.task && x.name && lower(x.name) !== "name").length }; const fixes = new Map();
  if (!rows.length) return { sum, fixes };
  const ids = JSON.stringify([...new Set(rows.map((x) => x.task))]);
  const items = new Map((await env.DB.prepare("SELECT id, type, payload, status, who, attempts FROM research_items WHERE id IN (SELECT value FROM json_each(?))").bind(ids).all()).results.map((x) => [x.id, x]));
  const had = new Map(); const just = new Set(); const last = new Map();       // earlier tries, and answers of the last minutes: a repeated request is not a second try
  for (const r of (await env.DB.prepare("SELECT item_id, created, data FROM research_results WHERE item_id IN (SELECT value FROM json_each(?)) AND json_extract(data, '$.by') = 'meta' ORDER BY id").bind(ids).all()).results) { had.set(r.item_id, (had.get(r.item_id) || 0) + 1); last.set(r.item_id, r); if (t - r.created < 300) just.add(r.item_id); }
  const have = await alreadyHave(env, rows.filter((x) => (items.get(x.task) || {}).type === "find_companies").map((x) => x.website));
  const writes = []; const counts = {}; const groups = new Map();
  for (const x of rows) groups.set(x.task, [...(groups.get(x.task) || []), x]);
  for (const [id, rowsOfTask] of groups) {
    // Meta AI has added tasks of its own, with made-up numbers. Such a row must never end up at another company.
    const item = items.get(id); const group = item ? rowsOfTask.filter((x) => sameTask(item, x)) : [];
    sum.not_ours += rowsOfTask.length - group.length;
    if (!group.length) continue;
    if (item.who !== "sheet" || item.status !== "leased" || just.has(id)) { sum.not_needed++; continue; }
    const wide = item.type === "find_companies"; const dup = [];
    if (wide) for (const x of group) {
      const b = x.kind === "found" && x.website ? baseOf(domainOf(x.website)) : ""; if (!b) continue;
      if (have.has(b)) { dup.push(b); Object.assign(x, { kind: "not_found", name: "", website: "", link: "" }); } else if (!missing(item.type, x)) have.add(b);
    }
    if (dup.length) sum.already_known = (sum.already_known || 0) + dup.length;
    const wrong = group.map((x) => missing(item.type, x)); const good = group.filter((_, i) => !wrong[i]);
    const facts = good.filter((x) => ["found", "left"].includes(x.kind) && (x.name || x.website));
    const use = facts.length ? facts : good.length === group.length ? good : [];
    const { result, errors } = use.length ? resultOf(item.type, JSON.parse(item.payload), use) : { errors: [wrong.find(Boolean)] };
    if (errors.length) {                // it stays with the helper, with the missing part named; the third time Muse takes it
      const over = item.attempts >= 3;
      if (over && wide) { writes.push(env.DB.prepare("UPDATE research_items SET status = 'done', not_before = ?, attempts = 0, updated = ? WHERE id = ?").bind(t + AGAIN_S.not_found, t, id)); sum.incomplete++; continue; }
      writes.push(env.DB.prepare("UPDATE research_items SET attempts = ?, status = ?, who = ?, updated = ? WHERE id = ?").bind(over ? 0 : item.attempts + 1, over ? "open" : "leased", over ? "muse" : "sheet", t, id));
      if (over) sum.to_you++; else { sum.incomplete++; fixes.set(id, text(errors[0], 160)); }
      continue;
    }
    if (dup.length) result.notes = text(`${HAVE}${[...new Set(dup)].join(", ")}. ${result.notes}`, 600);
    // The Sheet sends the same answers again when it could not finish the swap. That is not a second try either.
    if (last.has(id) && t - last.get(id).created < 3600 && last.get(id).data === JSON.stringify(result)) { sum.not_needed++; continue; }
    // Nothing found: a second try with other searches first, because that is free. Then it is Muse's turn, unless we have a leader there already.
    const enough = wide || (JSON.parse(item.payload).have || []).length > 0;
    const next = facts.length || !(wide || SECOND_LOOK.includes(item.type)) ? null : (had.get(id) || 0) + 1 < META_TRIES ? "sheet" : enough ? null : "muse";
    const rest = !wide ? AGAIN_S[result.outcome] : facts.length >= NEW_ENOUGH ? SEARCH_AGAIN_S : AGAIN_S.not_found;
    writes.push(env.DB.prepare("INSERT INTO research_results (item_id, outcome, data, created, handled) VALUES (?, ?, ?, ?, 0)").bind(id, result.outcome, JSON.stringify(result), t),
      env.DB.prepare("UPDATE research_items SET status = ?, who = ?, not_before = ?, attempts = 0, updated = ? WHERE id = ?").bind(next ? "open" : "done", next || "sheet", next ? 0 : t + rest, t, id));
    counts[result.outcome] = (counts[result.outcome] || 0) + 1;
    sum[next === "sheet" ? "second_try" : next === "muse" ? "to_you" : "received"]++;
  }
  for (const [k, n] of Object.entries(counts)) writes.push(tally(env, t, `sheet:done:${k}`, n));
  for (let i = 0; i < writes.length; i += 50) await env.DB.batch(writes.slice(i, i + 50));
  return { sum, fixes };
}

// ---------------------------------------------------------------- one call: answers in, new lists out
// One line for the Team chat, so Meta AI learns what goes wrong without costing the other assistant a thought.
async function chatLine(env, since) {
  const r = (await env.DB.prepare("SELECT verdict, note FROM research_results WHERE handled > ? AND json_extract(data, '$.by') = 'meta' AND json_array_length(data, '$.people') > 0 LIMIT 300").bind(since).all()).results;
  if (!r.length) return "";
  const bad = r.filter((x) => ["refused", "unproven"].includes(x.verdict)); const n = (rx) => bad.filter((x) => rx.test(x.note || "")).length;
  const why = [[n(/not found on the page/), "the name was not on the page", "Open the page and copy the words that show the name."], [n(/job title/), "the job title was not next to the name", "Use a page that shows the name and the job title together."],
    [n(/do not name the company/), "the page did not name the company", "Use a page that shows the person together with the company."], [n(/could not open/), "the page could not be opened", "Choose a page that opens without signing in."], [n(/website/), "the website belongs to someone else", "Check that the home page shows the organisation's name."]].filter((x) => x[0]).sort((a, b) => b[0] - a[0]);
  return `I checked ${r.length} answer(s) that named someone: ${r.length - bad.length} held up, ${bad.length} did not${why.length ? " (" + why.map((x) => `${x[1]}: ${x[0]}`).join(", ") + "). " + why[0][2] : "."}`;
}
const WHY = { refused: "LeadForge did not find the name on that page.", unproven: "LeadForge could not prove it from that page.", nothing: "Nothing was found." };
export async function exchange(env, s, body, t) {
  if ((await usageToday(env.DB)).paused) return { wait: true, message: BUSY };
  const since = s.sheet_seen || t; const chat_line = await chatLine(env, since);
  if (!s.sheet_seen || t - s.sheet_seen > 300) await patch(env, "sheet_seen", t);
  const link = text(body.sheet_link, 300);
  if (/^https:\/\/docs\.google\.com\/spreadsheets\/d\/[\w-]{20,}/.test(link) && link !== s.sheet_link) await patch(env, "sheet_link", link.split(/[?#]/)[0]);
  const { sum, fixes } = await takeRows(env, body, t);
  // Meta AI's first real answer proves that this way works: from then on Muse gets only what Meta AI could not settle.
  if (!s.focus && sum.received + sum.second_try) await patch(env, "focus", "leftovers");
  const HELD = "SELECT id, type, payload FROM research_items WHERE status = 'leased' AND who = 'sheet' AND lease_until >= ? ORDER BY priority, id LIMIT 100";
  let held = (await env.DB.prepare(HELD).bind(t).all()).results; const free = s.sheet_on ? s.sheet_open - held.length : 0;
  if (free > 0) {
    // Tasks that came back unanswered go to the end of the line.
    const r = await env.DB.prepare(`UPDATE research_items SET status = 'leased', who = 'sheet', lease_until = ?, day = ?, attempts = attempts + 1, updated = ?
      WHERE id IN (SELECT id FROM (SELECT id, type, attempts, priority, ROW_NUMBER() OVER (PARTITION BY type = 'find_companies' ORDER BY attempts, priority, id) AS nr FROM research_items WHERE ${READY} AND who <> 'muse')
        WHERE type <> 'find_companies' OR nr <= ? ORDER BY type <> 'find_companies', attempts, priority, id LIMIT ?) RETURNING id`).bind(t + HOLD_S, dayOf(t), t, t, t, Math.max(0, SEARCHES - held.filter((x) => x.type === "find_companies").length), free).all();
    if (r.results.length) { await tally(env, t, "sheet:given", r.results.length).run(); held = (await env.DB.prepare(HELD).bind(t).all()).results; }
  }
  if (!s.sheet_on) held = [];
  const tried = new Map(); const ids = JSON.stringify(held.map((x) => x.id)); const wide = new Set(held.filter((x) => x.type === "find_companies").map((x) => x.id));
  const skip = wide.size ? await skipLists(env, held.filter((x) => wide.has(x.id))) : new Map(); const second = new Set();
  for (const r of held.length ? (await env.DB.prepare("SELECT item_id, verdict, data FROM research_results WHERE item_id IN (SELECT value FROM json_each(?)) AND json_extract(data, '$.by') = 'meta' ORDER BY id").bind(ids).all()).results : []) {
    const d = JSON.parse(r.data); const p = d.people[0];
    if (wide.has(r.item_id)) {            // a new round of the same search: other searches, and nothing we have
      second.add(r.item_id); const more = d.notes.startsWith(HAVE) ? d.notes.slice(HAVE.length).split(". ")[0].split(", ").map(domainOf).filter(Boolean) : [];
      skip.set(r.item_id, [...new Set([...more, ...(skip.get(r.item_id) || [])])]); continue;
    }
    const hint = text(d.notes, 220);
    tried.set(r.item_id, `${hint ? `Your note from last time: "${hint}". If it names a person, look for a public page that proves it. ` : ""}${p ? `Last time: ${p.name}, ${p.page_link}. ` : ""}${WHY[r.verdict] || WHY.nothing}`);
  }
  const strange = sum.not_ours ? [`${sum.not_ours} row(s) were not tasks from me, so I ignored them. Work only on rows that already have a task number, and never add a company or a row.`] : [];
  if (sum.already_known) strange.push(`${sum.already_known} organisation(s) you named are already in LeadForge. Compare the website with the skip list before you research anyone.`);
  // Company searches go one to each helper, the rest fills the tabs in order up to an even share. A task never spans two tabs.
  const weight = (x) => LINES[x.type] || 1; const share = Math.ceil(Math.max(s.sheet_open, held.reduce((n, x) => n + weight(x), 0)) / HELPERS);
  const load = Array(HELPERS).fill(0); const tab = new Map(); const put = (x, at) => { load[at] += weight(x); tab.set(x.id, at); };
  held.filter((x) => wide.has(x.id)).forEach((x, i) => put(x, i % HELPERS));
  for (const x of held) if (!wide.has(x.id)) put(x, load.findIndex((n) => n < share));
  const lists = Array.from({ length: HELPERS }, (_, i) => ({ tab: `Helper ${i + 1}`, rows: [] }));
  for (const x of held) {
    const names = (skip.get(x.id) || []).join(", ");
    lists[tab.get(x.id)].rows.push(...taskRows({ ...x, fix: fixes.get(x.id), before: tried.get(x.id), second: second.has(x.id), skip: names.length > SKIP_LIST ? names.slice(0, names.lastIndexOf(", ", SKIP_LIST)) : names }));
  }
  const muse = await env.DB.prepare("SELECT COUNT(*) AS n FROM research_items WHERE status = 'open' AND who = 'muse'").first();
  return { message: !s.sheet_on ? "Meta AI is paused by the owner. Leave the tabs empty." : held.length ? "Write these lists into the tabs, over the old content." : "No tasks are waiting right now.",
    answers: sum, waiting_for_you: muse.n, chat_line: [...strange, chat_line].filter(Boolean).join(" "), columns: COLUMNS, lists };
}
