// LeadForge dashboard: one Worker that drives the whole flow.
//   domains.txt (private data repo) -> harvest (GitHub Actions on RUN_REPO)
//   -> email check (local PC agent, port 25) -> results (private data repo).
// Secrets: DASH_PASSWORD, SESSION_SECRET, AGENT_TOKEN, GH_DATA_TOKEN, GH_RUN_TOKEN.
import { metered, saveUsage, usageToday } from "./usage.js";
import { finderApi, lastSearch, targetTitles, SIZE_BANDS } from "./finder.js";
import { createInstall, redeemInstall } from "./agent-install.js";
import { defaultSettings, normalizeSettings, nextAction, automationProfile, dispatchRun, US_HEALTH_REGIONS, IN_HEALTH_REGIONS } from "./schedule.js";
import * as research from "./research.js";
import * as sheet from "./sheet.js";
import { KEY_PROVIDERS, listKeysMasked, addKeys, updateKey, deleteKey, exportEnabledKeys } from "./keys.js";

const GH = "https://api.github.com";
const RESULT_FILES = ["valid.csv", "new-leads.csv", "catchall.csv", "people.csv", "review.csv", "company.csv", "unbound.csv", "company-info.csv",
  "published.csv", "register.csv"];
const DEFAULTS = { harvest_spd: 7, verify_spd: 15, job_test: 90, job_prepare: 60, job_publish: 90, job_setup: 75 };
const AGENT_ONLINE_S = 90;
const AGENT_LOST_S = 300;
const MAX_PARALLEL = 10;           // workflow max-parallel
const SESSION_S = 7 * 86400;

const now = () => Math.floor(Date.now() / 1000);
const iso = (s) => (s ? Math.floor(Date.parse(s) / 1000) : null);
const avg = (a) => a.reduce((x, y) => x + y, 0) / a.length;
const ema = (old, x, a = 0.35) => (old == null ? x : old * (1 - a) + x * a);
const clampInt = (v, lo, hi, d) => { const n = parseInt(v, 10); return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : d; };
const te = new TextEncoder();

class HttpError extends Error { constructor(status, msg) { super(msg); this.status = status; } }

function json(obj, status = 200, headers = {}) {
  return new Response(JSON.stringify(obj), {
    status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store", ...headers },
  });
}

export default {
  async scheduled(controller, plain) {
    const env = metered(plain);
    const raw = await kvGet(env, "schedule");
    const settings = normalizeSettings(raw || defaultSettings(), raw);
    const ms = Number(controller && controller.scheduledTime) || Date.now();
    let changed = !raw;
    const pcBusy = await pcChecking(env);
    for (const run of settings.runs) {
      const { action, slot } = nextAction(run, ms, pcBusy);
      if (!action) continue;
      run.last_slot = slot.key;
      if (action === "defer") {
        if (!run.deferred) await addEvent(env, `Scheduled run "${run.name}" waits until the PC finishes its email check`);
        run.deferred = true;
        run.last_status = "Waiting for the PC email check to finish";
        changed = true;
        continue;
      }
      run.deferred = false;
      run.last_triggered = now();
      changed = true;
      try {
        run.last_status = await dispatchRun(run, env, { gh, wfPath, syncRunner, enqueueJob, activeJob, addEvent });
      } catch (e) {
        const msg = String((e && e.message) || e).slice(0, 140);
        run.last_status = `Failed: ${msg}`;
        await addEvent(env, `Scheduled run "${run.name}" failed: ${msg}`).catch(() => {});
      }
    }
    if (changed) await kvPut(env, "schedule", settings);
    try { await startResearchRun(env, false); } catch (e) { console.error("research run", e.message); }
    await saveUsage(env, 1);
  },

  async fetch(req, plain, ctx) {
    const env = metered(plain);
    const answer = await respond(req, env, ctx);
    ctx.waitUntil(saveUsage(env));
    return answer;
  },
};

async function respond(req, env, ctx) {
  const url = new URL(req.url);
  try {
    if (url.pathname.startsWith("/api/agent/")) return await agentApi(req, env, url);
    if (url.pathname === "/api/research/sheet" && req.method === "POST") return await sheetApi(req, env);
    if (/^\/api\/research\/(work|next|results|searches|known)$/.test(url.pathname)) return await researchApi(req, env, url);
    if (url.pathname === "/api/automation/schedule" || url.pathname === "/api/automation/keys" || url.pathname.startsWith("/api/automation/finder/") ||
        url.pathname.startsWith("/api/automation/research/")) {
      if (!env.FINDER_AUTOMATION_TOKEN || !(await safeEqual(req.headers.get("authorization"), `Bearer ${env.FINDER_AUTOMATION_TOKEN}`))) {
        throw new HttpError(401, "Automation token required");
      }
      if (url.pathname === "/api/automation/schedule") {
        if (req.method !== "GET") throw new HttpError(405, "GET only");
        const settings = normalizeSettings((await kvGet(env, "schedule")) || defaultSettings());
        return json(automationProfile(settings, url.searchParams.get("id") || ""));
      }
      if (url.pathname === "/api/automation/keys") {
        if (req.method !== "GET") throw new HttpError(405, "GET only");
        return json({ keys: await exportEnabledKeys(env, kvGet, HttpError) });
      }
      const operation = url.pathname.split("/").pop();
      if (url.pathname.startsWith("/api/automation/research/")) {
        const get = { results: research.unhandled, companies: research.companies, finished: research.finished }; const post = { queue: research.queue, handled: research.markHandled, known: research.saveKnown };
        if (req.method === "GET" && Object.hasOwn(get, operation)) return json(await get[operation](env, now()));
        if (req.method === "POST" && Object.hasOwn(post, operation)) return json(await post[operation](env, await req.json().catch(() => ({})), now()));
        throw new HttpError(404, "Not found");
      }
      const allowed = req.method === "GET" ? ["search", "backlog"] : req.method === "POST" ? ["plan", "source", "check", "score", "add", "finish"] : [];
      if (!allowed.includes(operation)) throw new HttpError(404, "Not found");
      url.pathname = `/api/finder/${operation}`;
      return await finderApi(req, env, url, helpers, { automated: true });
    }
    if (url.pathname === "/api/agent-enroll") return json(await enrollAgent(req, env, url));
    if (url.pathname === "/api/login") return await login(req, env);
    if (url.pathname === "/api/logout") {
      return json({ ok: true }, 200, { "set-cookie": "lf_s=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0" });
    }
    if (url.pathname.startsWith("/api/")) {
      if (!(await authed(req, env))) throw new HttpError(401, "Login required");
      if (req.method !== "GET" && req.headers.get("x-lf") !== "1") throw new HttpError(403, "Missing header");
      return await api(req, env, url);
    }
    return env.ASSETS.fetch(req);
  } catch (e) {
    const status = e instanceof HttpError ? e.status : 500;
    if (status === 500) console.error(e && e.stack ? e.stack : String(e));
    // The database refuses everything once the free day is used up; say so instead of "Internal error".
    if (status === 500 && /D1/i.test(e && e.message) && /daily|quota|limit/i.test(e.message)) {
      return json({ error: "The free daily database limit is used up. LeadForge works again after 05:30 India time. Nothing is lost." }, 503);
    }
    return json({ error: e instanceof HttpError ? e.message : "Internal error" }, status);
  }
}

// ---------------------------------------------------------------- research assistant
// Its key opens these five addresses and nothing else.
async function researchApi(req, env, url) {
  const s = await research.authorized(env, req.headers.get("authorization"));
  if (!s) throw new HttpError(401, "Wrong or replaced key");
  const what = url.pathname.split("/").pop();
  if (what === "next" || what === "work") {
    if (req.method !== "GET" && req.method !== "POST") throw new HttpError(405, "Use GET");
    const want = { ...Object.fromEntries(url.searchParams), ...(req.method === "POST" ? await req.json().catch(() => ({})) : {}) };
    return json(await (what === "next" ? research.nextItems : research.workList)(env, s, want, now()));
  }
  if (req.method !== "POST") throw new HttpError(405, "Use POST");
  if (!s.enabled) throw new HttpError(423, "Paused by the owner");
  if (Number(req.headers.get("content-length") || 0) > 400_000) throw new HttpError(413, "Send fewer results at once");
  const body = await req.json().catch(() => null);
  if (!body) throw new HttpError(400, "Send JSON");
  if (what === "searches") return json(await research.startSearches(env, s, body, now()));
  if (what === "known") return json(await research.known(env, body));
  return json(await research.submit(env, body, now()));
}
// The Google Sheet that Meta AI works in: one address, its own key.
async function sheetApi(req, env) {
  const s = await research.authorized(env, req.headers.get("authorization"), "sheet_hash");
  if (!s) throw new HttpError(401, "Wrong or replaced key");
  if (Number(req.headers.get("content-length") || 0) > 400_000) throw new HttpError(413, "Too many rows at once");
  const body = await req.json().catch(() => null);
  if (!body) throw new HttpError(400, "Send JSON");
  return json(await sheet.sync(env, s, body, now()));
}
async function startResearchRun(env, force) {
  if (!env.GH_RUN_TOKEN || !(force || await research.dueForRun(env, now()))) return false;
  if ((await listRuns(env, 5)).some((r) => r.status !== "completed")) { if (force) throw new HttpError(409, "Another cloud run is busy. Try again when it is done."); return false; }
  const job = await activeJob(env);
  if (job && job.kind === "verify") { if (force) throw new HttpError(409, "An email check is running on the PC. Try again when it is done."); return false; }
  await research.markDispatched(env, now());
  await syncRunner(env);
  await gh(env.GH_RUN_TOKEN, `/repos/${env.RUN_REPO}/actions/workflows/research.yml/dispatches`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ ref: env.RUN_BRANCH }),
  });
  await addEvent(env, "Research run started: merge results, find register contacts, refill the work list");
  return true;
}

// ---------------------------------------------------------------- auth
async function sha256(s) { return new Uint8Array(await crypto.subtle.digest("SHA-256", te.encode(s))); }
async function safeEqual(a, b) {
  const [x, y] = await Promise.all([sha256(String(a)), sha256(String(b))]);
  return crypto.subtle.timingSafeEqual(x, y);
}
async function hmac(key, msg) {
  const k = await crypto.subtle.importKey("raw", te.encode(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", k, te.encode(msg)));
  return btoa(String.fromCharCode(...sig)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
const sessionKey = (env) => `${env.SESSION_SECRET}|${env.DASH_PASSWORD}`;   // new password = all sessions end

async function authed(req, env) {
  if (!env.DASH_PASSWORD || !env.SESSION_SECRET) return false;
  const m = (req.headers.get("cookie") || "").match(/(?:^|;\s*)lf_s=([0-9]+)\.([A-Za-z0-9_-]+)/);
  if (!m || Number(m[1]) < now()) return false;
  return safeEqual(m[2], await hmac(sessionKey(env), m[1]));
}

async function login(req, env) {
  if (req.method !== "POST") throw new HttpError(405, "POST only");
  if (!env.DASH_PASSWORD || !env.SESSION_SECRET) throw new HttpError(503, "The dashboard password is not set up yet.");
  const ip = req.headers.get("cf-connecting-ip") || "unknown";
  const t = now();
  await env.DB.prepare("DELETE FROM login_fail WHERE ts < ?").bind(t - 3600).run();
  const { n } = await env.DB.prepare("SELECT COUNT(*) AS n FROM login_fail WHERE ip = ? AND ts > ?").bind(ip, t - 900).first();
  if (n >= 8) throw new HttpError(429, "Too many wrong passwords. Try again in 15 minutes.");
  const body = await req.json().catch(() => ({}));
  if (!(await safeEqual(String(body.password || ""), env.DASH_PASSWORD))) {
    await env.DB.prepare("INSERT INTO login_fail (ip, ts) VALUES (?, ?)").bind(ip, t).run();
    throw new HttpError(401, "Wrong password");
  }
  const exp = t + SESSION_S;
  const cookie = `lf_s=${exp}.${await hmac(sessionKey(env), String(exp))}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=${SESSION_S}`;
  return json({ ok: true }, 200, { "set-cookie": cookie });
}

// ---------------------------------------------------------------- storage
async function kvGet(env, k) {
  const r = await env.DB.prepare("SELECT v FROM kv WHERE k = ?").bind(k).first();
  return r ? JSON.parse(r.v) : null;
}
async function kvPut(env, k, v) {
  await env.DB.prepare("INSERT INTO kv (k, v, updated) VALUES (?, ?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v, updated = excluded.updated")
    .bind(k, JSON.stringify(v), now()).run();
}
async function addEvent(env, text) {
  await env.DB.prepare("INSERT INTO events (ts, text) VALUES (?, ?)").bind(now(), String(text).slice(0, 300)).run();
}
async function learned(env) { return { ...DEFAULTS, ...((await kvGet(env, "learn")) || {}) }; }

// ---------------------------------------------------------------- GitHub
async function gh(token, path, init = {}, allow404 = false) {
  if (!token) throw new HttpError(503, "GitHub access is not set up yet.");
  const r = await fetch(GH + path, {
    ...init,
    headers: {
      authorization: `Bearer ${token}`, accept: "application/vnd.github+json",
      "x-github-api-version": "2022-11-28", "user-agent": "leadforge-dashboard", ...(init.headers || {}),
    },
  });
  if (r.status === 404 && allow404) return null;
  if (!r.ok) {
    let msg = "";
    try { msg = (await r.json()).message || ""; } catch { /* not json */ }
    throw new HttpError(502, `GitHub ${r.status}${msg ? ": " + msg : ""}`);
  }
  return r;
}
const wfPath = (env) => `/repos/${env.RUN_REPO}/actions/workflows/${env.WORKFLOW_FILE}`;

async function dataHead(env) {
  const r = await gh(env.GH_DATA_TOKEN, `/repos/${env.DATA_REPO}/commits/${env.DATA_BRANCH}`,
    { headers: { accept: "application/vnd.github.sha" } });
  return (await r.text()).trim();
}
async function dataRaw(env, path, ref) {
  const r = await gh(env.GH_DATA_TOKEN, `/repos/${env.DATA_REPO}/contents/${path}?ref=${encodeURIComponent(ref)}`,
    { headers: { accept: "application/vnd.github.raw" } }, true);
  return r ? r.text() : null;
}

const slimRun = (r) => ({
  id: r.id, number: r.run_number, status: r.status, conclusion: r.conclusion, event: r.event,
  created: iso(r.created_at), started: iso(r.run_started_at || r.created_at), updated: iso(r.updated_at), url: r.html_url,
});
async function listRuns(env, n = 8) {
  const r = await gh(env.GH_RUN_TOKEN, `${wfPath(env)}/runs?per_page=${n}`);
  return (await r.json()).workflow_runs.map(slimRun);
}
async function runJobs(env, id) {
  const r = await gh(env.GH_RUN_TOKEN, `/repos/${env.RUN_REPO}/actions/runs/${id}/jobs?per_page=100`);
  return (await r.json()).jobs.map((j) => ({
    name: j.name, status: j.status, conclusion: j.conclusion, started: iso(j.started_at), completed: iso(j.completed_at),
    steps: (j.steps || []).map((s) => ({ name: s.name, status: s.status, conclusion: s.conclusion, started: iso(s.started_at), completed: iso(s.completed_at) })),
  }));
}

// ---------------------------------------------------------------- CSV + data stats
function parseLine(l) {
  const out = []; let f = ""; let q = false;
  for (let i = 0; i < l.length; i++) {
    const c = l[i];
    if (q) {
      if (c === '"') { if (l[i + 1] === '"') { f += '"'; i++; } else q = false; } else f += c;
    } else if (c === '"') q = true;
    else if (c === ",") { out.push(f); f = ""; } else f += c;
  }
  out.push(f);
  return out;
}
function parseCSV(text) {
  const rows = [];
  for (let line of (text || "").split("\n")) {
    if (line.endsWith("\r")) line = line.slice(0, -1);
    if (line) rows.push(line.includes('"') ? parseLine(line) : line.split(","));
  }
  return rows;
}
const DOMAIN_RE = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$/;
function normDomain(raw) {
  let s = raw.split("#")[0].trim().toLowerCase();
  if (!s) return null;
  s = s.replace(/^[a-z][a-z0-9+.-]*:\/\//, "").split("/")[0].split("?")[0].split(":")[0].replace(/\.+$/, "");
  if (s.startsWith("www.")) s = s.slice(4);
  return DOMAIN_RE.test(s) ? s : null;
}
function parseDomains(text) {
  const set = new Set(); let invalid = 0;
  for (const l of (text || "").split("\n")) {
    if (!l.split("#")[0].trim()) continue;
    const d = normDomain(l);
    if (d) set.add(d); else invalid++;
  }
  return { set, invalid };
}
const countRows = (t) => (t ? Math.max(0, t.split("\n").filter((l) => l.trim()).length - 1) : 0);

let headMemo = { sha: null, at: 0 };
async function dataStats(env, force = false) {
  const cached = await kvGet(env, "stats");
  let sha = headMemo.sha;
  if (force || !sha || Date.now() - headMemo.at > 8000) { sha = await dataHead(env); headMemo = { sha, at: Date.now() }; }
  if (!force && cached && cached.sha === sha && cached.v === 5) return cached;

  const names = ["domains.txt", "out/done.txt", "out/people.csv", "out/valid.csv", "out/catchall.csv", "out/review.csv", "out/new-leads.csv",
    "out/company.csv", "out/unbound.csv", "out/company-info.csv", "out/published.csv", "out/register.csv"];
  const [domainsTxt, doneTxt, people, valid, catchall, review, newLeads, company, unbound, companyInfo, published, register] = await Promise.all(names.map((p) => dataRaw(env, p, sha)));
  const { set: domains, invalid } = parseDomains(domainsTxt);
  const done = new Set((doneTxt || "").split("\n").map((s) => s.trim().toLowerCase()).filter(Boolean));
  let pending = 0;
  for (const d of domains) if (!done.has(d)) pending++;

  const rows = parseCSV(people);
  const h = rows[0] || [];
  const [si, vi, ei, di, tri] = ["status", "verified_at", "email", "domain", "tier"].map((k) => h.indexOf(k));
  const [fi, li, tti, sri, cpi] = ["first", "last", "title", "source", "company_phone_e164"].map((k) => h.indexOf(k));
  const byStatus = {}; let toVerify = 0; let tried = 0; const vdom = new Set(); const tiers = {};
  const sources = {}; let useful = 0; let companyPhones = 0;
  for (let i = 1; i < rows.length; i++) {
    const r = rows[i]; const st = r[si] || "";
    byStatus[st] = (byStatus[st] || 0) + 1;
    // "useful" = a named person with a job title and an email address
    const isUseful = !!(r[ei] && r[fi] && r[li] && !r[li].includes("*") && r[tti]);
    if (isUseful) useful++;
    const s = sources[sourceOf(r[sri])] ||= { people: 0, email: 0, valid: 0, useful: 0 };
    s.people++; if (r[ei]) s.email++; if (st === "valid") s.valid++; if (isUseful) s.useful++;
    if (tri >= 0 && r[tri]) tiers[r[tri]] = (tiers[r[tri]] || 0) + 1;
    if (cpi >= 0 && r[cpi]) companyPhones++;
    if (st === "unverified" && r[ei] && r[di]) {
      if (r[vi]) tried++; else { toVerify++; vdom.add(r[di].toLowerCase()); }
    }
  }
  const cr = await gh(env.GH_DATA_TOKEN, `/repos/${env.DATA_REPO}/commits?sha=${env.DATA_BRANCH}&per_page=6`);
  const commits = (await cr.json()).map((c) => ({ sha: c.sha.slice(0, 7), msg: c.commit.message.split("\n")[0].slice(0, 90), ts: iso(c.commit.committer.date) }));

  const stats = {
    v: 5, sha, at: now(), domains: domains.size, invalid_lines: invalid, done: done.size, pending_domains: pending,
    people_status: byStatus, to_verify_rows: toVerify, to_verify_domains: vdom.size, tried_inconclusive: tried,
    files: { "people.csv": Math.max(0, rows.length - 1), "valid.csv": countRows(valid), "catchall.csv": countRows(catchall),
      "review.csv": countRows(review), "new-leads.csv": countRows(newLeads),
      "company.csv": countRows(company), "unbound.csv": countRows(unbound), "company-info.csv": countRows(companyInfo),
      "published.csv": countRows(published), "register.csv": countRows(register) },
    phone_tiers: tiers, company_phone_rows: companyPhones,
    sources, useful,
    commits,
  };
  await kvPut(env, "stats", stats);
  return stats;
}

// Which tool found a row, from its `source` column (earliest provider tag wins; none = the website crawl).
const SOURCE_TAGS = ["hunter:", "getprospect:", "lusha:", "apollo-web:", "contactout-web:", "apollo:"];
function sourceOf(s) {
  s = (s || "").toLowerCase();
  let best = "website", at = Infinity;
  for (const tag of SOURCE_TAGS) {
    const re = new RegExp(`(^|[;\\s])${tag.replace("-", "\\-")}`);
    const m = re.exec(s);
    if (m && m.index < at) { at = m.index; best = tag.slice(0, -1); }
  }
  return best;
}

// ---------------------------------------------------------------- tool limits (sent by the PC agent)
const QUOTA_STATUS = ["ready", "exhausted", "paused", "no_key", "paid_plan", "chrome_closed", "error"];
function cleanQuota(q) {
  const n = (v) => (Number.isFinite(Number(v)) && v !== null && v !== "" ? Math.round(Number(v)) : null);
  const s = (v, k = 80) => String(v ?? "").slice(0, k);
  const cleanAcct = (a) => ({
    id: s(a && a.id, 16), label: s(a && a.label, 20), used: n(a && a.used), cap: n(a && a.cap), left: n(a && a.left),
    status: QUOTA_STATUS.includes(a && a.status) ? a.status : "error", note: s(a && a.note, 160),
    searches_today: n(a && a.searches_today), searches_month: n(a && a.searches_month),
  });
  const tools = (Array.isArray(q && q.tools) ? q.tools : []).slice(0, 12).map((t) => ({
    name: s(t.name, 30), label: s(t.label, 40), kind: t.kind === "browser" ? "browser" : "api", unit: s(t.unit, 20),
    status: QUOTA_STATUS.includes(t.status) ? t.status : "error", used: n(t.used), cap: n(t.cap), left: n(t.left),
    resets: s(t.resets, 10), note: s(t.note, 160), searches_today: n(t.searches_today), searches_day_cap: n(t.searches_day_cap),
    searches_month: n(t.searches_month), searches_month_cap: n(t.searches_month_cap),
    keys_count: n(t.keys_count), keys_ready: n(t.keys_ready),
    accounts: Array.isArray(t.accounts) ? t.accounts.slice(0, 50).map(cleanAcct) : [],
  }));
  return { checked: s(q && q.checked, 25), month: s(q && q.month, 7), tools };
}
async function requestQuota(env) {
  const q = (await kvGet(env, "quota")) || {};
  const req = (await kvGet(env, "quota_req")) || 0;
  if (req > (q.at || 0) && now() - req < 120) return { queued: true };     // already asked, not answered yet
  if (q.at && now() - q.at < 60) return { fresh: true };                  // just checked
  await kvPut(env, "quota_req", now());
  return { queued: true };
}

// ---------------------------------------------------------------- estimates
function harvestPlan(n, batchSize, L) {
  const batches = Math.max(1, Math.ceil(n / batchSize));
  const per = Math.ceil(n / batches);
  const batchDur = Math.min(L.job_setup + Math.max(60, per * L.harvest_spd), 90 * 60);
  const waves = Math.ceil(batches / MAX_PARALLEL);
  return { n, batches, per, batch_s: Math.round(batchDur), total_s: Math.round(L.job_test + L.job_prepare + waves * batchDur + L.job_publish) };
}
const jobKind = (name) => (name === "test" ? "test" : name === "prepare" ? "prepare" : name === "publish" ? "publish" : /^run\b/.test(name) ? "run" : "other");

function harvestProgress(jobs, meta, L) {
  const t = now();
  const plan = meta ? harvestPlan(meta.n, meta.batch_size, L) : null;
  const batchDur = plan ? plan.batch_s : L.job_setup + 30 * L.harvest_spd;
  const left = (j, dur) => (!j ? dur : j.status === "completed" ? 0 : j.status === "in_progress" && j.started ? Math.max(15, dur - (t - j.started)) : dur);
  const find = (k) => jobs.find((j) => jobKind(j.name) === k);
  const test = find("test"); const prep = find("prepare"); const pub = find("publish");
  const runs = jobs.filter((j) => jobKind(j.name) === "run");
  let eta = left(test, L.job_test) + left(prep, L.job_prepare);
  if (runs.length) {
    const active = runs.filter((j) => j.status === "in_progress").map((j) => left(j, batchDur));
    const queued = runs.filter((j) => j.status !== "in_progress" && j.status !== "completed").length;
    eta += (active.length ? Math.max(...active) : 0) + Math.ceil(queued / MAX_PARALLEL) * batchDur;
  } else if (!(prep && prep.status === "completed")) {
    eta += plan ? Math.ceil(plan.batches / MAX_PARALLEL) * batchDur : batchDur;
  }
  eta += left(pub, L.job_publish);

  let stage = "Waiting for a GitHub runner";
  if (pub && pub.status === "in_progress") stage = "Saving results to the private repo";
  else if (runs.some((j) => j.status === "in_progress" || j.status === "queued")) {
    const doneN = runs.filter((j) => j.status === "completed").length;
    stage = `Harvesting websites (${doneN}/${runs.length} batches done)`;
  } else if (prep && prep.status === "in_progress") stage = "Planning batches";
  else if (test && test.status === "in_progress") stage = "Running safety tests";
  const batches = { total: runs.length, done: runs.filter((j) => j.status === "completed").length, failed: runs.filter((j) => j.conclusion === "failure").length };
  return { eta_s: Math.round(eta), stage, batches, jobs: jobs.map((j) => ({ name: j.name, status: j.status, conclusion: j.conclusion })) };
}

function verifyEstimate(stats, L, opts = {}) {
  if (!stats) return null;
  // retry also re-checks "tried, inconclusive" rows; assume ~2 rows per domain for those
  const domains = stats.to_verify_domains + (opts.retry ? Math.ceil(stats.tried_inconclusive / 2) : 0);
  const s = 30 + domains * L.verify_spd;
  const budget = (opts.budget_minutes || 60) * 60 + 30;
  return Math.round(Math.min(s, budget));
}
function verifyEta(job, L, stats) {
  const p = job.progress ? JSON.parse(job.progress) : {};
  const opts = job.options ? JSON.parse(job.options) : {};
  const t = now();
  if (job.kind === "selftest") return job.status === "queued" || job.status === "running" ? 20 : null;
  if (job.status === "queued") return verifyEstimate(stats, L, opts);
  if (job.status !== "running") return null;
  let eta;
  if (p.total == null) eta = verifyEstimate(stats, L, opts);
  else {
    const start = p.check_started || job.started;
    const rate = p.done > 0 ? (t - start) / p.done : L.verify_spd;
    eta = (p.total - p.done) * rate + 20;
  }
  if (job.kind === "verify") eta = Math.min(eta, job.started + (opts.budget_minutes || 60) * 60 + 60 - t);
  return Math.max(5, Math.round(eta));
}

// ---------------------------------------------------------------- learning
async function learnFromRun(env, run) {
  if (run.status !== "completed" || (await kvGet(env, `learned:${run.id}`))) return;
  await kvPut(env, `learned:${run.id}`, 1);
  const dur = run.updated - run.started;
  await addEvent(env, `Harvest run #${run.number} finished: ${run.conclusion} (${Math.round(dur / 60)} min)`);
  if (run.conclusion !== "success") return;
  const jobs = await runJobs(env, run.id);
  const meta = await kvGet(env, `run_meta:${run.id}`);
  const L = (await kvGet(env, "learn")) || {};
  for (const k of ["test", "prepare", "publish"]) {
    const j = jobs.find((x) => x.name === k && x.conclusion === "success");
    if (j && j.started && j.completed) L[`job_${k}`] = Math.round(ema(L[`job_${k}`], j.completed - j.started));
  }
  const runs = jobs.filter((j) => jobKind(j.name) === "run" && j.conclusion === "success" && j.started && j.completed);
  if (meta && meta.n > 0 && runs.length) {
    const per = meta.n / runs.length;
    const harvest = []; const setup = [];
    for (const j of runs) {
      const s = j.steps.find((x) => /harvest/i.test(x.name) && x.started && x.completed);
      if (!s) continue;
      harvest.push(s.completed - s.started);
      setup.push(j.completed - j.started - (s.completed - s.started));
    }
    if (harvest.length) {
      // The slowest batch decides when the run ends, so learn from it (seconds per domain, sites crawled in parallel).
      L.harvest_spd = Math.max(2, Math.round(ema(L.harvest_spd, Math.max(...harvest) / per) * 10) / 10);
      L.job_setup = Math.round(ema(L.job_setup, avg(setup)));
    }
  }
  await kvPut(env, "learn", L);
}

// ---------------------------------------------------------------- actions
async function activeJob(env) {
  return env.DB.prepare("SELECT * FROM jobs WHERE status IN ('queued','running') ORDER BY id LIMIT 1").first();
}

// True while a live PC agent is checking emails. It and a cloud run write the same files,
// so a cloud run that starts meanwhile would make the PC's results impossible to save.
async function pcChecking(env) {
  const job = await env.DB.prepare("SELECT id FROM jobs WHERE status = 'running' AND kind = 'verify' LIMIT 1").first();
  if (!job) return false;
  const agent = await kvGet(env, "agent");
  return !!agent && now() - agent.last_seen < AGENT_LOST_S;
}

// The runner repo is a fork of the code repo. Bring it up to date before each run so code
// changes reach GitHub Actions without a manual "Sync fork". Best effort: a run still starts if this fails.
async function syncRunner(env) {
  try {
    const r = await fetch(`https://api.github.com/repos/${env.RUN_REPO}/merge-upstream`, {
      method: "POST", body: JSON.stringify({ branch: env.RUN_BRANCH || "main" }),
      headers: { authorization: `Bearer ${env.GH_RUN_TOKEN}`, accept: "application/vnd.github+json", "user-agent": "leadforge-dashboard", "content-type": "application/json" },
    });
    const j = await r.json().catch(() => ({}));
    if (r.ok) {
      if (j.merge_type && j.merge_type !== "none") await addEvent(env, "Runner code updated to the latest version before the run");
      await kvPut(env, "runner_sync", { ts: now(), ok: true, merge_type: j.merge_type || "none" });
      return true;
    }
    await kvPut(env, "runner_sync", { ts: now(), ok: false, status: r.status });
    await addEvent(env, `Could not update the runner code automatically (GitHub said ${r.status}). Use "Sync fork" on the runner repo if code changed.`);
  } catch (e) {
    await kvPut(env, "runner_sync", { ts: now(), ok: false, status: "network" });
  }
  return false;
}

async function dispatchPostroomSync(env) {
  if (!env.GH_RUN_TOKEN) return;
  try {
    await syncRunner(env);
    await gh(env.GH_RUN_TOKEN, `/repos/${env.RUN_REPO}/actions/workflows/sync-postroom.yml/dispatches`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ ref: env.RUN_BRANCH }),
    });
    await addEvent(env, "Postroom CRM sync started");
  } catch (e) {
    await addEvent(env, `Postroom CRM sync skipped: ${String((e && e.message) || e).slice(0, 120)}`);
  }
}

async function startHarvest(env, opts) {
  const max = clampInt(opts.max_domains, 1, 5000, 300);
  const bs = clampInt(opts.batch_size, 5, 200, 30);
  const runs = await listRuns(env, 5);
  if (runs.some((r) => r.status !== "completed")) throw new HttpError(409, "A harvest run is already in progress.");
  const job = await activeJob(env);
  if (job && job.kind === "verify") throw new HttpError(409, "An email check is queued or running. Wait for it or cancel it first.");
  const stats = await dataStats(env, true);
  const n = Math.min(max, stats.pending_domains);
  if (n === 0) throw new HttpError(409, "No new domains to harvest. Add domains first.");
  await syncRunner(env);
  const t = now();
  const path = `${wfPath(env)}/dispatches`;
  const payload = { ref: env.RUN_BRANCH, inputs: { max_domains: String(max), batch_size: String(bs) } };
  let r;
  try {
    r = await gh(env.GH_RUN_TOKEN, path, { method: "POST", body: JSON.stringify({ ...payload, return_run_details: true }) });
  } catch (e) {
    if (!(e instanceof HttpError) || !/422/.test(e.message)) throw e;
    r = await gh(env.GH_RUN_TOKEN, path, { method: "POST", body: JSON.stringify(payload) });
  }
  let runId = null;
  if (r.status === 200) { try { runId = (await r.json()).workflow_run_id || null; } catch { /* 204 style */ } }
  const meta = { n, batch_size: bs, max };
  await kvPut(env, "pending_dispatch", { ts: t, ...meta, run_id: runId });
  if (runId) await kvPut(env, `run_meta:${runId}`, meta);
  await addEvent(env, `Harvest started for ${n} domain(s)`);
  return { run_id: runId, n, estimate: harvestPlan(n, bs, await learned(env)) };
}

async function resolvePendingDispatch(env, runs) {
  const pd = await kvGet(env, "pending_dispatch");
  if (!pd || pd.run_id) return pd;
  const hit = runs.filter((r) => r.event === "workflow_dispatch" && r.created >= pd.ts - 20).sort((a, b) => a.created - b.created)[0];
  if (!hit) return pd;
  pd.run_id = hit.id;
  await kvPut(env, "pending_dispatch", pd);
  await kvPut(env, `run_meta:${hit.id}`, { n: pd.n, batch_size: pd.batch_size, max: pd.max });
  await env.DB.prepare("UPDATE flows SET run_id = ?, updated = ? WHERE stage = 'harvesting' AND run_id IS NULL").bind(hit.id, now()).run();
  return pd;
}

async function enqueueJob(env, kind, opts, flowId = null) {
  if (await activeJob(env)) throw new HttpError(409, "A job is already queued or running on the PC.");
  const o = kind === "verify" ? {
    budget_minutes: clampInt(opts.budget_minutes, 5, 600, 60),
    retry: !!opts.retry,
    enrich: opts.enrich !== false,
    sync_postroom: opts.sync_postroom !== false,
  } : {};
  const r = await env.DB.prepare("INSERT INTO jobs (kind, status, options, created, flow_id) VALUES (?, 'queued', ?, ?, ?)")
    .bind(kind, JSON.stringify(o), now(), flowId).run();
  await addEvent(env, kind === "verify" ? "Email check queued for this PC" : "Port 25 test queued for this PC");
  return r.meta.last_row_id;
}

async function startVerify(env, opts) {
  const runs = await listRuns(env, 3);
  if (runs.some((r) => r.status !== "completed")) throw new HttpError(409, "A harvest run is in progress. Check emails after it finishes (or use Run full flow).");
  return { job_id: await enqueueJob(env, "verify", opts) };
}

async function cancelJob(env) {
  const job = await activeJob(env);
  if (!job) throw new HttpError(409, "Nothing to cancel.");
  if (job.status === "queued") {
    await env.DB.prepare("UPDATE jobs SET status = 'cancelled', finished = ? WHERE id = ?").bind(now(), job.id).run();
  } else {
    await env.DB.prepare("UPDATE jobs SET cancel = 1 WHERE id = ?").bind(job.id).run();
  }
  await addEvent(env, "Email check cancel requested");
  return { ok: true };
}

async function cancelRun(env) {
  const runs = await listRuns(env, 5);
  const active = runs.find((r) => r.status !== "completed");
  if (!active) throw new HttpError(409, "No harvest run is in progress.");
  await gh(env.GH_RUN_TOKEN, `/repos/${env.RUN_REPO}/actions/runs/${active.id}/cancel`, { method: "POST" });
  await addEvent(env, `Harvest run #${active.number} cancel requested`);
  return { ok: true };
}

// Full flow: harvest -> (on success) email check -> done. Advanced lazily on every status/agent call.
async function activeFlow(env) {
  return env.DB.prepare("SELECT * FROM flows WHERE stage IN ('harvesting','verifying') ORDER BY id DESC LIMIT 1").first();
}
async function setFlow(env, id, stage, message = null) {
  const fin = ["done", "failed", "cancelled"].includes(stage) ? now() : null;
  await env.DB.prepare("UPDATE flows SET stage = ?, message = ?, updated = ?, finished = ? WHERE id = ?").bind(stage, message, now(), fin, id).run();
}
async function startFlow(env, opts) {
  if (await activeFlow(env)) throw new HttpError(409, "A full flow is already running.");
  const o = {
    max_domains: clampInt(opts.max_domains, 1, 5000, 300), batch_size: clampInt(opts.batch_size, 5, 200, 30),
    budget_minutes: clampInt(opts.budget_minutes, 5, 600, 60), retry: !!opts.retry, enrich: opts.enrich !== false,
  };
  const t = now();
  const r = await env.DB.prepare("INSERT INTO flows (stage, options, created, updated) VALUES ('harvesting', ?, ?, ?)")
    .bind(JSON.stringify(o), t, t).run();
  const id = r.meta.last_row_id;
  try {
    const h = await startHarvest(env, o);
    if (h.run_id) await env.DB.prepare("UPDATE flows SET run_id = ? WHERE id = ?").bind(h.run_id, id).run();
    await addEvent(env, "Full flow started");
    return { flow_id: id, ...h };
  } catch (e) {
    await setFlow(env, id, "failed", e.message);
    throw e;
  }
}
async function advanceFlow(env, runs = null) {
  const f = await activeFlow(env);
  if (!f) return;
  const o = JSON.parse(f.options || "{}");
  if (f.stage === "harvesting") {
    if (!f.run_id) {
      if (now() - f.created > 300) await setFlow(env, f.id, "failed", "The harvest run did not appear on GitHub within 5 minutes.");
      return;
    }
    let run = (runs || []).find((r) => r.id === f.run_id);
    if (!run) run = slimRun(await (await gh(env.GH_RUN_TOKEN, `/repos/${env.RUN_REPO}/actions/runs/${f.run_id}`)).json());
    if (run.status !== "completed") return;
    if (run.conclusion !== "success") { await setFlow(env, f.id, run.conclusion === "cancelled" ? "cancelled" : "failed", `Harvest ${run.conclusion}`); return; }
    if (await activeJob(env)) return;          // wait for a running PC job to end
    const jobId = await enqueueJob(env, "verify", o, f.id);
    await env.DB.prepare("UPDATE flows SET stage = 'verifying', job_id = ?, updated = ? WHERE id = ?").bind(jobId, now(), f.id).run();
  } else if (f.stage === "verifying") {
    const j = await env.DB.prepare("SELECT status, summary FROM jobs WHERE id = ?").bind(f.job_id).first();
    if (!j) { await setFlow(env, f.id, "failed", "Email check job missing"); return; }
    if (j.status === "done") { await setFlow(env, f.id, "done", j.summary || "Finished"); await addEvent(env, "Full flow finished"); }
    else if (j.status === "failed" || j.status === "cancelled") await setFlow(env, f.id, j.status, j.summary || `Email check ${j.status}`);
  }
}
async function cancelFlow(env) {
  const f = await activeFlow(env);
  if (!f) throw new HttpError(409, "No full flow is running.");
  if (f.stage === "harvesting") { try { await cancelRun(env); } catch { /* run may not exist yet */ } }
  if (f.stage === "verifying") { try { await cancelJob(env); } catch { /* already finished */ } }
  await setFlow(env, f.id, "cancelled", "Cancelled from the dashboard");
  await addEvent(env, "Full flow cancelled");
  return { ok: true };
}

// ---------------------------------------------------------------- domains + results
async function getDomains(env) {
  const r = await gh(env.GH_DATA_TOKEN, `/repos/${env.DATA_REPO}/contents/domains.txt?ref=${env.DATA_BRANCH}`, {}, true);
  if (!r) return { text: "", sha: null };
  const j = await r.json();
  const bin = atob(j.content.replace(/\n/g, ""));
  return { text: new TextDecoder().decode(Uint8Array.from(bin, (c) => c.charCodeAt(0))), sha: j.sha };
}
async function putDomains(env, body) {
  let text = String(body.text || "").replace(/\r\n/g, "\n");
  if (text.length > 400_000) throw new HttpError(413, "domains.txt is too large (max ~400 KB).");
  if (text && !text.endsWith("\n")) text += "\n";
  const { set, invalid } = parseDomains(text);
  const bytes = te.encode(text);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  const payload = { message: `dashboard: update domains.txt (${set.size} domains)`, content: btoa(bin), branch: env.DATA_BRANCH };
  if (body.sha) payload.sha = body.sha;
  try {
    await gh(env.GH_DATA_TOKEN, `/repos/${env.DATA_REPO}/contents/domains.txt`, { method: "PUT", body: JSON.stringify(payload) });
  } catch (e) {
    if (/409|422/.test(e.message)) throw new HttpError(409, "domains.txt changed elsewhere. Reload, then save again.");
    throw e;
  }
  headMemo = { sha: null, at: 0 };
  await addEvent(env, `Domain list saved: ${set.size} domain(s)${invalid ? `, ${invalid} line(s) ignored` : ""}`);
  return { ok: true, domains: set.size, invalid };
}

function checkFile(name) {
  if (!RESULT_FILES.includes(name)) throw new HttpError(400, "Unknown file");
  return name;
}
const DM_RE = /\b(chief|ciso|cio|cto|cso|ceo|coo|cfo|founder|co-founder|owner|president|vp|vice president|head of|director|partner|principal)\b/i;
async function leads(env, url) {
  const file = checkFile(url.searchParams.get("file") || "valid.csv");
  const limit = clampInt(url.searchParams.get("limit"), 1, 500, 200);
  const q = (url.searchParams.get("q") || "").trim().toLowerCase();
  const seg = clampInt(url.searchParams.get("seg"), 0, 1e9, 0);
  const dmOnly = url.searchParams.get("dm") === "1";
  const mobileOnly = url.searchParams.get("mobile") === "1";
  const sizes = (url.searchParams.get("size") || "").split(",").filter((x) => SIZE_BANDS.includes(x));
  const sha = (await dataStats(env)).sha;
  const rows = parseCSV(await dataRaw(env, `out/${file}`, sha));
  const header = rows.shift() || [];
  const di = header.indexOf("domain"); const ti = header.indexOf("title");
  let hit = q ? rows.filter((r) => r.join(" ").toLowerCase().includes(q)) : rows;
  if (seg && di >= 0) {
    const set = new Set((await env.DB.prepare("SELECT domain FROM prospects WHERE search_id = ?").bind(seg).all()).results.map((x) => x.domain));
    hit = hit.filter((r) => set.has((r[di] || "").toLowerCase()));
  }
  if (sizes.length && di >= 0) {
    const set = new Set((await env.DB.prepare(`SELECT domain FROM prospects WHERE size IN (${sizes.map(() => "?").join(",")})`).bind(...sizes).all()).results.map((x) => x.domain));
    hit = hit.filter((r) => set.has((r[di] || "").toLowerCase()));
  }
  const titles = await targetTitles(env, seg || null);
  const isDm = (t) => !!t && (DM_RE.test(t) || titles.some((x) => t.toLowerCase().includes(x)));
  if (dmOnly && ti >= 0) hit = hit.filter((r) => isDm(r[ti]));
  // "Has a mobile": a person-grade mobile (tier A or B), never a switchboard or an unknown US line.
  const tri = header.indexOf("tier");
  if (mobileOnly) hit = tri >= 0 ? hit.filter((r) => r[tri] === "A" || r[tri] === "B") : [];
  const page = hit.slice(0, limit);
  const doms = [...new Set(page.map((r) => (r[di] || "").toLowerCase()).filter(Boolean))];
  const segments = {};
  for (let i = 0; i < doms.length; i += 90) {
    const part = doms.slice(i, i + 90);
    const r = await env.DB.prepare(`SELECT domain, industry, region, search_id, size FROM prospects WHERE domain IN (${part.map(() => "?").join(",")})`).bind(...part).all();
    for (const x of r.results) segments[x.domain] = { industry: x.industry, region: x.region, search_id: x.search_id, size: x.size };
  }
  const dm = ti >= 0 ? page.map((r) => isDm(r[ti])) : [];
  return { file, header, total: rows.length, matched: hit.length, rows: page, segments, dm };
}
async function download(env, url) {
  const file = checkFile(url.searchParams.get("file") || "");
  const r = await gh(env.GH_DATA_TOKEN, `/repos/${env.DATA_REPO}/contents/out/${file}?ref=${env.DATA_BRANCH}`,
    { headers: { accept: "application/vnd.github.raw" } }, true);
  if (!r) throw new HttpError(404, "File not found yet");
  return new Response(r.body, {
    headers: { "content-type": "text/csv; charset=utf-8", "content-disposition": `attachment; filename="leadforge-${file}"`, "cache-control": "no-store" },
  });
}

// ---------------------------------------------------------------- status
const slimJob = (j) => j && ({
  id: j.id, kind: j.kind, status: j.status, created: j.created, started: j.started, finished: j.finished,
  options: j.options ? JSON.parse(j.options) : {}, progress: j.progress ? JSON.parse(j.progress) : {},
  log: j.log || "", summary: j.summary || "", cancel: !!j.cancel, flow_id: j.flow_id,
});

async function status(env) {
  const L = await learned(env);
  const out = { now: now(), learn: L, errors: {},
    config: { data_repo: env.DATA_REPO, run_repo: env.RUN_REPO, data_token: !!env.GH_DATA_TOKEN, run_token: !!env.GH_RUN_TOKEN, agent_token: !!env.AGENT_TOKEN } };
  try { out.data = await dataStats(env); } catch (e) { out.errors.data = e.message; }

  let runs = null;
  try {
    runs = await listRuns(env, 8);
    await resolvePendingDispatch(env, runs);
    out.harvest = { runs: runs.slice(0, 6) };
    const active = runs.find((r) => r.status !== "completed");
    if (active) {
      const meta = await kvGet(env, `run_meta:${active.id}`);
      out.harvest.active = { ...active, meta, ...harvestProgress(await runJobs(env, active.id), meta, L) };
    }
    for (const r of runs.filter((x) => x.status === "completed").slice(0, 2)) await learnFromRun(env, r);
  } catch (e) { out.errors.harvest = e.message; }

  // PC agent + jobs
  const agent = await kvGet(env, "agent");
  const online = !!agent && now() - agent.last_seen < AGENT_ONLINE_S;
  const running = await env.DB.prepare("SELECT * FROM jobs WHERE status = 'running' LIMIT 1").first();
  if (running && (!agent || now() - agent.last_seen > AGENT_LOST_S)) {
    await env.DB.prepare("UPDATE jobs SET status = 'failed', finished = ?, summary = ? WHERE id = ?")
      .bind(now(), "The PC agent stopped responding during this job.", running.id).run();
    await addEvent(env, "Email check failed: the PC agent went offline");
  }
  const job = await env.DB.prepare("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").first();
  out.verify = {
    agent: agent ? { ...agent, online } : { online: false },
    job: slimJob(job), eta_s: job ? verifyEta(job, L, out.data) : null,
    estimate_s: verifyEstimate(out.data, L),
  };

  try { await advanceFlow(env, runs); } catch (e) { out.errors.flow = e.message; }
  const flow = await env.DB.prepare("SELECT * FROM flows ORDER BY id DESC LIMIT 1").first();
  if (flow) {
    flow.options = JSON.parse(flow.options || "{}");
    if (flow.stage === "verifying" && flow.job_id) {
      const fj = await env.DB.prepare("SELECT * FROM jobs WHERE id = ?").bind(flow.job_id).first();
      flow.eta_s = fj ? verifyEta(fj, L, out.data) : null;
    } else if (flow.stage === "harvesting") {
      // harvest time left + email check of (already pending + ~70% of the new domains), capped by its budget
      const h = out.harvest && out.harvest.active;
      const n = (h && h.meta && h.meta.n) || 0;
      const harvestLeft = h ? h.eta_s : harvestPlan(Math.max(1, n), flow.options.batch_size || 30, L).total_s;
      const verifyDomains = ((out.data && out.data.to_verify_domains) || 0) + n * 0.7;
      const verifyS = Math.min(30 + verifyDomains * L.verify_spd, (flow.options.budget_minutes || 60) * 60 + 60);
      flow.eta_s = Math.round(harvestLeft + verifyS);
    }
  }
  out.flow = flow;
  out.quota = (await kvGet(env, "quota")) || null;
  out.quota_req = (await kvGet(env, "quota_req")) || 0;
  try { out.finder = await lastSearch(env); } catch (e) { out.errors.finder = e.message; }
  out.ai = !!env.AI;
  try { out.database = await usageToday(env.DB); } catch { /* the table comes with the next update */ }
  out.schedule = normalizeSettings((await kvGet(env, "schedule")) || defaultSettings());
  out.events = (await env.DB.prepare("SELECT ts, text FROM events ORDER BY id DESC LIMIT 30").all()).results;
  return out;
}

// ---------------------------------------------------------------- router
const helpers = { HttpError, json, kvGet, kvPut, addEvent, dataHead, dataRaw, normDomain, parseDomains, getDomains, putDomains };

async function saveSchedule(env, body) {
  const prev = await kvGet(env, "schedule");
  const next = normalizeSettings(body, prev);
  await kvPut(env, "schedule", next);
  await addEvent(env, `Schedule settings saved (${next.runs.filter((r) => r.enabled).length} active run(s))`);
  return next;
}

async function runScheduleNow(env, body) {
  const raw = await kvGet(env, "schedule");
  const settings = normalizeSettings(raw || defaultSettings(), raw);
  const id = String((body && body.id) || "");
  const run = settings.runs.find((r) => r.id === id);
  if (!run) throw new HttpError(404, "Scheduled run not found.");
  if (run.mode !== "verify_pc_sync" && (await pcChecking(env))) {
    throw new HttpError(409, "The PC is checking emails right now. Start this run when it has finished.");
  }
  run.last_triggered = now();
  run.last_status = await dispatchRun(run, env, { gh, wfPath, syncRunner, enqueueJob, activeJob, addEvent });
  await kvPut(env, "schedule", settings);
  return { ok: true, status: run.last_status, schedule: settings };
}

async function api(req, env, url) {
  const p = url.pathname; const m = req.method;
  if (p === "/api/finder" || p.startsWith("/api/finder/")) return finderApi(req, env, url, helpers);
  const body = m === "POST" || m === "PUT" || m === "PATCH" ? await req.json().catch(() => ({})) : {};
  if (p === "/api/status" && m === "GET") return json(await status(env));
  if (p === "/api/keys" && m === "GET") {
    return json({ providers: KEY_PROVIDERS, keys: await listKeysMasked(env, kvGet) });
  }
  if (p === "/api/keys" && m === "POST") {
    const res = await addKeys(env, { kvGet, kvPut, HttpError }, body);
    if (res.added > 0) await addEvent(env, `Added ${res.added} ${res.provider} API key(s)`);
    return json(res);
  }
  const keyMatch = p.match(/^\/api\/keys\/(k-[a-f0-9]+)$/);
  if (keyMatch && m === "PATCH") {
    const res = await updateKey(env, { kvGet, kvPut, HttpError }, keyMatch[1], body);
    await addEvent(env, `Updated ${res.key.provider} API key (${res.key.enabled ? "enabled" : "disabled"})`);
    return json(res);
  }
  if (keyMatch && m === "DELETE") {
    const res = await deleteKey(env, { kvGet, kvPut, HttpError }, keyMatch[1]);
    await addEvent(env, "Removed an API key from Settings");
    return json(res);
  }
  if (p === "/api/schedule" && m === "GET") {
    return json({ schedule: normalizeSettings((await kvGet(env, "schedule")) || defaultSettings()), presets: { us: US_HEALTH_REGIONS, india: IN_HEALTH_REGIONS } });
  }
  if (p === "/api/schedule" && m === "PUT") return json({ schedule: await saveSchedule(env, body) });
  if (p === "/api/schedule/run" && m === "POST") return json(await runScheduleNow(env, body));
  if (p === "/api/refresh" && m === "POST") { headMemo = { sha: null, at: 0 }; return json(await dataStats(env, true)); }
  if (p === "/api/domains" && m === "GET") return json(await getDomains(env));
  if (p === "/api/domains" && m === "PUT") return json(await putDomains(env, body));
  if (p === "/api/harvest" && m === "POST") return json(await startHarvest(env, body));
  if (p === "/api/harvest/cancel" && m === "POST") return json(await cancelRun(env));
  if (p === "/api/verify" && m === "POST") return json(await startVerify(env, body));
  if (p === "/api/verify/cancel" && m === "POST") return json(await cancelJob(env));
  if (p === "/api/agent-install" && m === "POST") {
    if (!env.AGENT_TOKEN) throw new HttpError(503, "The PC agent token is not set up yet (AGENT_TOKEN).");
    const res = await createInstall(env, url.origin, now());
    await addEvent(env, "PC agent install code created (works once, 15 minutes)");
    return json(res);
  }
  if (p === "/api/selftest" && m === "POST") return json({ job_id: await enqueueJob(env, "selftest", {}) });
  if (p === "/api/flow" && m === "POST") return json(await startFlow(env, body));
  if (p === "/api/flow/cancel" && m === "POST") return json(await cancelFlow(env));
  if (p === "/api/leads" && m === "GET") return json(await leads(env, url));
  if (p === "/api/research" && m === "GET") return json(await research.overview(env, now()));
  if (p === "/api/research" && m === "PUT") return json(await research.update(env, body, now()));
  if (p === "/api/research/key" && m === "POST") {
    const k = await research.createKey(env, now());
    await addEvent(env, "New research assistant key created; the old one stopped working");
    return json(k);
  }
  if (p === "/api/research/sheet-key" && m === "POST") {
    const k = await sheet.createSheetKey(env, now());
    await addEvent(env, "New key for the Meta AI sheet created; the old one stopped working");
    return json(k);
  }
  if (p === "/api/research/run" && m === "POST") return json({ started: await startResearchRun(env, true) });
  if (p === "/api/quota/refresh" && m === "POST") return json(await requestQuota(env));
  if (p === "/api/download" && m === "GET") return download(env, url);
  throw new HttpError(404, "Not found");
}

// ---------------------------------------------------------------- PC agent API
// Called by install-agent.ps1 with a one-time code instead of a session.
async function enrollAgent(req, env, url) {
  if (req.method !== "POST") throw new HttpError(405, "POST only");
  const body = await req.json().catch(() => ({}));
  if (!env.AGENT_TOKEN || !(await redeemInstall(env, body.code, now()))) {
    throw new HttpError(401, "This install code is wrong, used or expired.");
  }
  await addEvent(env, `PC agent set up on ${String(body.host || "a PC").replace(/[^\w .-]/g, "").slice(0, 40)}`);
  return { url: url.origin, token: env.AGENT_TOKEN, code_repo: env.CODE_REPO, data_repo: env.DATA_REPO };
}

async function agentApi(req, env, url) {
  const auth = req.headers.get("authorization") || "";
  if (req.method !== "POST" || !env.AGENT_TOKEN || !auth.startsWith("Bearer ") || !(await safeEqual(auth.slice(7), env.AGENT_TOKEN))) {
    throw new HttpError(401, "Unauthorized");
  }
  const body = await req.json().catch(() => ({}));
  const t = now();
  const prevAgent = (await kvGet(env, "agent")) || {};
  const agent = { host: String(body.host || prevAgent.host || "").slice(0, 80), version: String(body.version || prevAgent.version || "").slice(0, 20), last_seen: t,
    launch: body.launch == null ? !!prevAgent.launch : !!body.launch };          // its start link is registered
  // It checks in every few seconds; once a minute is enough to know that it is there.
  const same = ["host", "version", "launch"].every((k) => prevAgent[k] === agent[k]);
  if (!same || t - (prevAgent.last_seen || 0) >= 60) await kvPut(env, "agent", agent);

  if (url.pathname === "/api/agent/keys") {
    return json({ keys: await exportEnabledKeys(env, kvGet, HttpError) });
  }

  if (url.pathname === "/api/agent/poll") {
    // The agent only polls when idle, so a job still marked running was orphaned by a restart.
    const orphan = await env.DB.prepare("SELECT id FROM jobs WHERE status = 'running'").all();
    for (const o of orphan.results) {
      await env.DB.prepare("UPDATE jobs SET status = 'failed', finished = ?, summary = ? WHERE id = ?")
        .bind(t, "The PC agent restarted during this job.", o.id).run();
    }
    try { await advanceFlow(env); } catch (e) { console.error("advanceFlow", e.message); }
    const job = await env.DB.prepare("SELECT * FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1").first();
    if (!job) {
      const q = (await kvGet(env, "quota")) || {};
      const req = (await kvGet(env, "quota_req")) || 0;
      return json(req > (q.at || 0) ? { quota_refresh: true } : {});
    }
    if (job.kind === "verify") {
      try {
        const runs = await listRuns(env, 3);
        if (runs.some((r) => r.status !== "completed")) return json({});   // never write while a harvest publishes
      } catch { return json({}); }
    }
    await env.DB.prepare("UPDATE jobs SET status = 'running', started = ?, progress = ? WHERE id = ?")
      .bind(t, JSON.stringify({ phase: "Starting" }), job.id).run();
    await addEvent(env, `${job.kind === "verify" ? "Email check" : "Port 25 test"} started on ${agent.host || "the PC"}`);
    return json({ job: { id: job.id, kind: job.kind, options: JSON.parse(job.options || "{}") } });
  }

  if (url.pathname === "/api/agent/quota") {
    const prev = (await kvGet(env, "quota")) || {};
    if (body.quota) await kvPut(env, "quota", { at: t, report: cleanQuota(body.quota), error: null });
    else await kvPut(env, "quota", { ...prev, at: t, error: String(body.error || "limits check failed").slice(0, 160) });
    return json({ ok: true });
  }

  if (url.pathname === "/api/agent/progress") {
    const job = await env.DB.prepare("SELECT * FROM jobs WHERE id = ?").bind(Number(body.job_id) || 0).first();
    if (!job || job.status !== "running") return json({ cancel: true });
    const prev = job.progress ? JSON.parse(job.progress) : {};
    const num = (v) => (Number.isFinite(Number(v)) && v !== null ? Number(v) : null);
    const p = {
      phase: String(body.phase || prev.phase || "").slice(0, 120), done: num(body.done) || 0, total: num(body.total), rows: num(body.rows),
      check_started: prev.check_started || (num(body.total) != null ? t : null),
    };
    const summary = String(body.summary || "").slice(0, 300);
    const final = ["done", "failed", "cancelled"].includes(body.status) ? body.status : null;
    await env.DB.prepare("UPDATE jobs SET progress = ?, log = ?, summary = ?, status = ?, finished = ? WHERE id = ?")
      .bind(JSON.stringify(p), String(body.log || "").slice(-20000), summary, final || "running", final ? t : null, job.id).run();
    if (final) {
      if (job.kind === "verify" && final === "done" && p.total > 0 && p.done >= p.total && p.check_started) {
        const L = (await kvGet(env, "learn")) || {};
        L.verify_spd = Math.max(1, Math.round(ema(L.verify_spd, (t - p.check_started) / p.total) * 10) / 10);
        await kvPut(env, "learn", L);
      }
      await addEvent(env, `${job.kind === "verify" ? "Email check" : "Port 25 test"} ${final}${summary ? ": " + summary : ""}`);
      const jobOpts = job.options ? JSON.parse(job.options) : {};
      if (job.kind === "verify" && final === "done" && jobOpts.sync_postroom !== false) await dispatchPostroomSync(env);
      headMemo = { sha: null, at: 0 };
      try { await advanceFlow(env); } catch (e) { console.error("advanceFlow", e.message); }
    }
    return json({ cancel: !!job.cancel });
  }
  throw new HttpError(404, "Not found");
}

