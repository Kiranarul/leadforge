"use strict";
// LeadForge dashboard UI. All data is rendered with textContent (lead and company data comes from the web).

const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const FILES = [["valid.csv", "Valid"], ["new-leads.csv", "New this run"], ["catchall.csv", "Catch-all"], ["people.csv", "Everyone"], ["review.csv", "Review"],
  ["published.csv", "Published"], ["register.csv", "US register"], ["company.csv", "Company lines"], ["unbound.csv", "Unbound numbers"], ["company-info.csv", "Company details"]];
const INFO_COLS = ["domain", "name", "industry", "employees", "founded", "revenue", "city", "country", "phone", "linkedin", "website"];
const REG_COLS = ["found_at", "first", "last", "title", "company", "phone", "type", "city", "state", "sites", "source_url"];
const SHOW_COLS = ["email", "first", "last", "title", "company", "domain", "status", "confidence", "phone", "company_phone", "tier", "line_type", "whatsapp", "linkedin"];
const MAX_PARALLEL = 10;
const VIEWS = { overview: ["Overview", "Run and watch the whole pipeline"], find: ["Find companies", "Describe who you sell to; get real company domains, without duplicates"],
  domains: ["Domains", "The list the harvester works through"], leads: ["Leads", "People and emails found so far"],
  activity: ["Activity", "What happened and when"], settings: ["Settings", "Configure scheduled runs, lead filters, and default limits"] };
let S = null, timer = null, leadsFile = "valid.csv", leadsSha = null, domainsLoaded = false, defaultsApplied = false, busy = false;

// ------------------------------------------------------------------ icons
const ICONS = {
  home: '<path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/>', search: '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>',
  globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 010 18M12 3a14 14 0 000 18"/>',
  users: '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0113 0"/><path d="M16 4.5a3.5 3.5 0 010 7M18 14.5a6 6 0 013.5 5.5"/>',
  pulse: '<path d="M3 12h4l3-8 4 16 3-8h4"/>', refresh: '<path d="M20 11a8 8 0 10-2.3 5.7"/><path d="M20 4v7h-7"/>',
  logout: '<path d="M15 4h4v16h-4"/><path d="M10 8l-4 4 4 4M6 12h10"/>', monitor: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>', play: '<path d="M7 4l13 8-13 8z"/>',
  cloud: '<path d="M7 18a5 5 0 01-.6-10A6 6 0 0118 9.5 4.3 4.3 0 0117.5 18z"/>', mail: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/>',
  sliders: '<path d="M4 6h10M18 6h2M4 18h4M12 18h8M4 12h2M10 12h10"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="18" r="2"/><circle cx="8" cy="12" r="2"/>',
  target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
  plus: '<path d="M12 5v14M5 12h14"/>', save: '<path d="M5 3h11l3 3v15H5z"/><path d="M8 3v5h7M8 21v-7h8v7"/>',
  key: '<circle cx="8" cy="14" r="4"/><path d="M11 11l9-9M17 5l3 3M14 8l2 2"/>',
  download: '<path d="M12 4v12M7 11l5 5 5-5M5 20h14"/>', git: '<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="9" r="2.5"/><path d="M6 8.5v7M18 11.5c0 4-6 3-11 5"/>',
};
function icon(name) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("class", "ic");
  s.innerHTML = ICONS[name] || "";
  return s;
}
const hydrateIcons = () => $$("i[data-icon]").forEach((i) => { if (!i.firstChild) i.append(icon(i.dataset.icon)); });

// ------------------------------------------------------------------ helpers
function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v; else if (k === "text") e.textContent = v; else if (v != null && v !== false) e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids) if (k != null) e.append(k instanceof Node ? k : document.createTextNode(String(k)));
  return e;
}
const fill = (node, ...kids) => { node.replaceChildren(...kids.filter((k) => k != null)); };
function fmtDur(s) {
  if (s == null || !isFinite(s)) return "—";
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
}
const nowS = () => Math.floor(Date.now() / 1000);
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const when = (ts) => {
  if (!ts) return "";
  const d = nowS() - ts;
  if (d < 60) return "just now";
  if (d < 3600) return `${Math.round(d / 60)} min ago`;
  if (d < 86400) return `${Math.round(d / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString();
};
const etaText = (eta) => (eta == null ? "" : `about ${fmtDur(eta)} left · done around ${clock(nowS() + eta)}`);
const num = (n) => (n == null ? "—" : Number(n).toLocaleString());

async function call(path, opts = {}) {
  const r = await fetch(path, {
    method: opts.method || "GET", credentials: "same-origin",
    headers: { "content-type": "application/json", "x-lf": "1" },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (r.status === 401 && path !== "/api/login") { showLogin(); throw new Error("Please sign in again."); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || `Request failed (${r.status})`);
  return j;
}
function toast(msg, bad = false) {
  const t = el("div", { class: "toast" + (bad ? " bad" : ""), text: msg });
  $("#toasts").append(t);
  setTimeout(() => t.remove(), bad ? 9000 : 6000);
}
function opts() {
  return { max_domains: +$("#maxDomains").value || 300, batch_size: +$("#batchSize").value || 30, budget_minutes: +$("#budget").value || 60, retry: $("#retry").checked, enrich: $("#enrich").checked };
}
function harvestPlan(n, bs, L) {
  const batches = Math.max(1, Math.ceil(n / bs)), per = Math.ceil(n / batches);
  const batchDur = Math.min(L.job_setup + Math.max(60, per * L.harvest_spd), 5400);
  return { n, batches, total_s: L.job_test + L.job_prepare + Math.ceil(batches / MAX_PARALLEL) * batchDur + L.job_publish };
}

// ------------------------------------------------------------------ views
function setView() {
  const v = (location.hash || "#overview").slice(1);
  const name = VIEWS[v] ? v : "overview";
  for (const k of Object.keys(VIEWS)) $(`#view-${k}`).classList.toggle("hidden", k !== name);
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === name));
  $("#viewTitle").textContent = VIEWS[name][0];
  $("#viewSub").textContent = VIEWS[name][1];
  if (name === "find") loadFinder();
  if (name === "domains") loadDomains();
  if (name === "leads") loadLeads(true);
  if (name === "settings") { loadSettings(); loadResearch(); }
}
window.addEventListener("hashchange", setView);

// ------------------------------------------------------------------ login
function showLogin() {
  clearTimeout(timer);
  $("#app").classList.add("hidden");
  $("#login").classList.remove("hidden");
  $("#password").focus();
}
$("#loginForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("#loginErr").textContent = "";
  try {
    await call("/api/login", { method: "POST", body: { password: $("#password").value } });
    $("#password").value = "";
    start();
  } catch (e) { $("#loginErr").textContent = e.message; }
});
$("#logoutBtn").addEventListener("click", async () => { await call("/api/logout", { method: "POST" }).catch(() => {}); showLogin(); });

// ------------------------------------------------------------------ pipeline actions
async function act(btn, fn, okMsg) {
  if (busy) return;
  busy = true; btn.disabled = true;
  try { await fn(); if (okMsg) toast(okMsg); await load(); }
  catch (e) { toast(e.message, true); }
  finally { busy = false; btn.disabled = false; if (S) render(); }
}
$("#flowBtn").addEventListener("click", (e) => act(e.currentTarget, () => call("/api/flow", { method: "POST", body: opts() }), "Full flow started: harvest first, then the email check on this PC."));
$("#flowCancelBtn").addEventListener("click", (e) => confirm("Cancel the full flow?") && act(e.currentTarget, () => call("/api/flow/cancel", { method: "POST" }), "Flow cancelled."));
$("#harvestBtn").addEventListener("click", (e) => act(e.currentTarget, () => call("/api/harvest", { method: "POST", body: opts() }), "Harvest started on GitHub."));
$("#harvestCancelBtn").addEventListener("click", (e) => confirm("Cancel the GitHub run?") && act(e.currentTarget, () => call("/api/harvest/cancel", { method: "POST" }), "Cancel requested."));
$("#verifyBtn").addEventListener("click", (e) => act(e.currentTarget, () => call("/api/verify", { method: "POST", body: opts() }), "Email check queued for this PC."));
$("#verifyCancelBtn").addEventListener("click", (e) => act(e.currentTarget, () => call("/api/verify/cancel", { method: "POST" }), "Cancel requested."));
$("#selftestBtn").addEventListener("click", (e) => act(e.currentTarget, () => call("/api/selftest", { method: "POST" }), "Port 25 test queued for this PC."));
$("#refreshBtn").addEventListener("click", (e) => act(e.currentTarget, () => call("/api/refresh", { method: "POST" })));
$("#quotaBtn").addEventListener("click", (e) => act(e.currentTarget, async () => {
  const r = await call("/api/quota/refresh", { method: "POST" });
  toast(r.fresh ? "Limits were checked less than a minute ago." :
    S && S.verify.agent.online ? "Asked the PC agent to check the limits. This takes under a minute." : "The PC agent is offline. Limits will update when it is back.");
}));
$("#saveDomainsBtn").addEventListener("click", (e) => act(e.currentTarget, async () => {
  const r = await call("/api/domains", { method: "PUT", body: { text: $("#domainsText").value, sha: $("#domainsText").dataset.sha || null } });
  $("#domainsMsg").textContent = `Saved ${r.domains} domain(s)${r.invalid ? `, ${r.invalid} line(s) ignored (not a domain)` : ""}.`;
  await loadDomains(true);
}, "Domain list saved."));
["#maxDomains", "#batchSize", "#budget", "#retry"].forEach((s) => $(s).addEventListener("input", () => { if (S) { renderPipeline(); renderPcQueue(); } }));
$("#search").addEventListener("input", () => { clearTimeout($("#search").t); $("#search").t = setTimeout(() => loadLeads(true), 350); });
$("#segSel").addEventListener("change", () => loadLeads(true));
$("#dmOnly").addEventListener("change", () => loadLeads(true));
$("#mobileOnly").addEventListener("change", () => loadLeads(true));
$("#sizeSel").addEventListener("change", () => loadLeads(true));
$("#downloadBtn").addEventListener("click", () => { window.location.href = `/api/download?file=${encodeURIComponent(leadsFile)}`; });

// ------------------------------------------------------------------ PC agent: waiting work, start, install
// This page runs in the cloud and cannot reach a PC that is offline. The start button opens the
// leadforge-agent: link instead, which agent-setup.ps1 registered on the PC; Windows then starts the agent.
const ON_WINDOWS = /Windows/.test(navigator.userAgent);
const START_WAIT_S = 45;
let startAsked = 0, install = null;
function startAgent() {                       // call it directly in the click: browsers block it later
  startAsked = nowS();
  const a = el("a", { href: "leadforge-agent://start", class: "hidden" });
  document.body.append(a); a.click(); a.remove();
}
const starting = () => !S.verify.agent.online && startAsked && nowS() - startAsked < START_WAIT_S;

// What waits for the PC and what the button should do about it (null = nothing waits).
function pcQueue() {
  const v = S.verify, d = S.data, job = v.job, a = v.agent;
  if (job && job.status === "running") return null;
  const queued = !!job && job.status === "queued";
  const emails = d ? d.to_verify_rows : 0;
  if (!queued && !emails) return null;
  const cloud = !!(S.harvest && S.harvest.active);
  const what = queued && job.kind !== "verify" ? "A port 25 test is waiting" : emails ? `${num(emails)} email${emails === 1 ? " is" : "s are"} waiting to be checked` : "An email check is waiting";
  const o = opts(), need = d ? 30 + d.to_verify_domains * S.learn.verify_spd : 0, cap = o.budget_minutes * 60 + 30;
  const time = !d || !emails ? "" : need > cap ? `The first ${fmtDur(o.budget_minutes * 60)} now, the rest stays in the queue.` : `Takes about ${fmtDur(need)}.`;
  const q = { title: what, text: "", btn: null, queueJob: !queued && !cloud, start: !a.online && ON_WINDOWS && !!a.launch, setup: !a.online };
  if (a.online) {
    if (cloud) q.text = queued ? "The PC starts when the GitHub run has finished." : "You can start the check when the GitHub run has finished.";
    else if (queued) q.text = `${a.host || "The PC"} picks it up within a few seconds.`;
    else { q.text = `${a.host || "The PC"} is ready. ${time}`; q.btn = "Check them now"; }
    return q;
  }
  const seen = a.last_seen ? `The PC agent is offline (last seen ${when(a.last_seen)}).` : "No PC agent is connected yet.";
  if (!a.launch) {                            // never installed, or an old copy without the start link
    q.text = `${seen} Set it up once; after that this button can start it.`;
    return q;
  }
  if (starting()) { q.text = "Starting the PC agent. If the browser asks, allow it to open."; q.busy = true; q.btn = "Starting…"; }
  else if (!ON_WINDOWS) {
    q.text = `${seen} Open this page on ${a.host || "your Windows PC"} to start it.`;
    if (q.queueJob) q.btn = "Queue for when the PC is back";
  } else {
    q.text = startAsked && nowS() - startAsked < 600 ? `The agent did not come online. ${a.host ? `The button works only on ${a.host}. ` : ""}If this is that PC, set the agent up again.`
      : `${seen} ${queued ? "" : time}`;
    q.btn = queued || cloud ? "Start PC agent" : "Start PC agent & check now";
  }
  return q;
}
function renderPcQueue() {
  const q = pcQueue();
  $("#pcQueue").classList.toggle("hidden", !q);
  if (!q) return;
  $("#pcQueue").classList.toggle("off", !S.verify.agent.online);
  $("#pcqTitle").textContent = q.title;
  $("#pcqText").textContent = q.text;
  $("#pcqBtn").classList.toggle("hidden", !q.btn);
  $("#pcqBtn span").textContent = q.btn || "";
  $("#pcqBtn").disabled = busy || !!q.busy;
  $("#pcqSetup").classList.toggle("hidden", !q.setup);
  $("#pcqSetup").classList.toggle("primary", !q.btn);
  $("#pcqSetup").classList.toggle("ghost", !!q.btn);
}
$("#pcqBtn").addEventListener("click", (e) => {
  const q = pcQueue();
  if (!q || busy) return;
  if (q.start) startAgent();
  act(e.currentTarget, async () => { if (q.queueJob) await call("/api/verify", { method: "POST", body: opts() }); },
    q.start ? "Starting the PC agent." : S.verify.agent.online ? "The PC starts checking within a few seconds." : "Queued. The check starts when the PC is back online.");
});
function renderPcAgent() {
  const a = S.verify.agent;
  $("#pcaState").textContent = a.online ? `Online${a.host ? " on " + a.host : ""} · version ${a.version || "?"}` : starting() ? "Starting…" :
    a.last_seen ? `Offline${a.host ? " on " + a.host : ""} · last seen ${when(a.last_seen)}` : "Not installed yet.";
  $("#pcaStart").classList.toggle("hidden", a.online || !a.launch || !ON_WINDOWS);
  $("#pcaStart").disabled = !!starting();
  $("#pcaInstall").lastChild.textContent = a.last_seen ? "Install or repair on this PC" : "Install on this PC";
  if (install && nowS() >= install.expires) install = null;
  $("#pcaSteps").classList.toggle("hidden", !install);
  if (install) $("#pcaExpiry").textContent = `Works once, until ${clock(install.expires)}.`;
}
$("#pcaStart").addEventListener("click", () => { startAgent(); render(); load(); });
$("#pcaInstall").addEventListener("click", (e) => {
  if (!ON_WINDOWS) return toast("The PC agent runs on Windows. Open this page on the PC you want to use.", true);
  act(e.currentTarget, async () => { install = await call("/api/agent-install", { method: "POST" }); });
});
$("#pcaDownload").addEventListener("click", () => {
  if (!install) return;
  const text = ["@echo off", "title LeadForge PC agent setup", install.command, "echo.", "pause", ""].join("\r\n");
  const url = URL.createObjectURL(new Blob([text], { type: "application/octet-stream" }));
  const a = el("a", { href: url, download: "LeadForge-Agent-Setup.cmd", class: "hidden" });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
});
$("#pcaCopy").addEventListener("click", async () => {
  if (!install) return;
  try { await navigator.clipboard.writeText(install.command); toast("Copied. Paste it into the Start menu's Run box, Terminal or PowerShell on the PC."); }
  catch { toast("The browser blocked copying. Use the setup file instead.", true); }
});

// ------------------------------------------------------------------ research assistant
let RS = null, resKey = "";
const RES_TYPES = { check_person: "Check a contact", find_person: "Find the IT head", find_email_style: "Find staff emails", find_website: "Find the website", register_contact: "Register contact", find_companies: "New companies" };
const RES_VERDICT = { waiting: "waiting to be merged", added: "added", updated: "updated", known: "already verified", refused: "refused: not on the page", nothing: "nothing found", look: "needs your look", unproven: "not proven, second look" };
let shKey = "";
async function loadResearch() {
  try { RS = await call("/api/research"); renderResearch(); } catch (e) { $("#resState").textContent = e.message; }
}
function renderResearch() {
  if (!RS) return;
  const left = Object.values(RS.waiting).reduce((a, b) => a + b, 0);
  $("#resState").textContent = !RS.has_key ? "Not connected yet. Create a key to start." :
    `${RS.enabled ? "On" : "Paused"} · ${RS.last_seen ? "last seen " + when(RS.last_seen) : "has not connected yet"} · ${num(RS.given_today)} items handed out today · ${num(left)} waiting`;
  $("#resToggle").textContent = RS.enabled ? "Pause" : "Turn on";
  $("#resToggle").classList.toggle("hidden", !RS.has_key);
  $("#resKey span").textContent = RS.has_key ? "Replace key" : "Create key";
  $("#resNew").classList.toggle("hidden", !resKey);
  for (const [id, v] of [["#resDaily", RS.daily], ["#resAfter", RS.after]]) if (document.activeElement !== $(id)) $(id).value = v;
  const sh = RS.sheet, wk = sh.week;
  $("#shState").textContent = !sh.has_key ? "Not set up yet." : `${sh.on ? "On" : "Paused"} · ${sh.last_seen ? "last contact " + when(sh.last_seen) : "has not connected yet"} · ${num(sh.in_sheet)} tasks in the Sheet · ${num(sh.for_muse)} waiting for the main assistant`;
  $("#shToggle").textContent = sh.on ? "Pause" : "Turn on"; $("#shToggle").classList.toggle("hidden", !sh.has_key);
  $("#shKey span").textContent = sh.has_key ? "Replace sheet key" : "Create sheet key"; $("#shNew").classList.toggle("hidden", !shKey);
  $("#shSteps").classList.toggle("hidden", !!sh.last_seen);
  for (const [id, v] of [["#shOpen", sh.open], ["#shFocus", RS.focus]]) if (document.activeElement !== $(id)) $(id).value = v;
  fill($("#shCounts"), ...(sh.last_seen ? [kpi((wk["done:found"] || 0) + (wk["done:partial"] || 0), "found by Meta AI, 7 days", "#34d399"), kpi((wk["merged:added"] || 0) + (wk["merged:updated"] || 0) + (wk["merged:known"] || 0), "proven by LeadForge", "#22d3ee"),
    kpi((wk["merged:refused"] || 0) + (wk["merged:unproven"] || 0), "did not hold up", "#f87171"), kpi(wk["done:not_found"] || 0, "not found", "#64748b")] : []));
  $("#resWaiting").textContent = left ? "Waiting: " + Object.entries(RS.waiting).map(([k, n]) => `${RES_TYPES[k] || k} ${num(n)}`).join(" · ") : "";
  const o = RS.outcomes, v = RS.verdicts;
  fill($("#resCounts"), kpi((o.found || 0) + (o.partial || 0), "found, last 7 days", "#34d399"), kpi(v.added || 0, "added after checking", "#22d3ee"),
    kpi(v.refused || 0, "refused", "#f87171"), kpi(v.look || 0, "need your look", "#f59e0b"), kpi(o.not_found || 0, "not public", "#64748b"), kpi(v.waiting || 0, "waiting to be merged", "#818cf8"));
  fill($("#resList"), ...RS.recent.map((x) => el("li", {},
    el("span", { text: `${x.organisation || "?"}: ${x.people.length ? x.people.map((p) => [p.name, p.title, p.email].filter(Boolean).join(", ")).join(" · ") : x.note || "nothing found"}` }),
    el("span", { class: "muted small", text: `${x.by === "meta" ? "Meta AI · " : ""}${RES_TYPES[x.type] || x.type} · ${RES_VERDICT[x.verdict] || x.verdict} · ${when(x.created)}` }))));
  if (!RS.recent.length) fill($("#resList"), el("li", { class: "muted", text: "No results yet." }));
}
const copyText = async (t, msg) => { try { await navigator.clipboard.writeText(t); toast(msg); } catch { toast("The browser blocked copying.", true); } };
const resSetup = () => [`Please create a custom connector named "LeadForge" for my own app.`, `Its description is an OpenAPI file: ${location.origin}/research-api.json`, `Its base address is ${location.origin}`,
  "It has five actions: see the work list, get work items, submit results, start your own company searches, and check which websites are already known.", "Sign-in is an API key sent as \"Authorization: Bearer <key>\". Ask me for the key with your secure credential prompt. Never ask for it in this chat.",
  "When it is connected, test it by asking for 1 item, tell me what you see, and wait for my job message."].join("\n");
$("#resKey").addEventListener("click", (e) => {
  if (RS && RS.has_key && !confirm("The current key stops working at once. Create a new one?")) return;
  act(e.currentTarget, async () => { resKey = (await call("/api/research/key", { method: "POST" })).key; await loadResearch(); });
});
$("#resHide").addEventListener("click", () => { resKey = ""; renderResearch(); });
$("#resCopyKey").addEventListener("click", () => copyText(resKey, "Key copied. Paste it into the assistant's secure prompt."));
$("#resCopySetup").addEventListener("click", () => copyText(resSetup(), "Copied. Paste it into the assistant's chat."));
$("#resJob").addEventListener("click", async () => {
  try { const r = await fetch("/research-job.txt"); if (!r.ok) throw new Error(); await copyText(await r.text(), "Copied. Paste it into the assistant's chat once it is connected."); } catch { toast("Could not load the job message.", true); }
});
$("#resToggle").addEventListener("click", (e) => act(e.currentTarget, async () => { RS = await call("/api/research", { method: "PUT", body: { enabled: !RS.enabled } }); renderResearch(); }));
$("#resSave").addEventListener("click", (e) => act(e.currentTarget, async () => { RS = await call("/api/research", { method: "PUT", body: { daily: Number($("#resDaily").value), after: $("#resAfter").value } }); renderResearch(); }, "Saved."));
$("#shKey").addEventListener("click", (e) => {
  if (RS && RS.sheet.has_key && !confirm("The current sheet key stops working at once. Create a new one?")) return;
  act(e.currentTarget, async () => { shKey = (await call("/api/research/sheet-key", { method: "POST" })).key; await loadResearch(); });
});
$("#shHide").addEventListener("click", () => { shKey = ""; renderResearch(); });
$("#shCopyKey").addEventListener("click", () => copyText(shKey, "Sheet key copied. In the Sheet, choose LeadForge, Connect."));
$("#shScript").addEventListener("click", async () => {
  try { const r = await fetch("/sheet-script.txt"); if (!r.ok) throw new Error(); await copyText((await r.text()).replace("__LEADFORGE__", location.origin), "Copied. In the Sheet, open Extensions, Apps Script, and paste it there."); } catch { toast("Could not load the script.", true); }
});
for (const [id, body] of [["#shOpen", (v) => ({ sheet_open: Number(v) })], ["#shFocus", (v) => ({ focus: v })]]) {
  $(id).addEventListener("change", (e) => { const v = e.target.value; e.target.blur(); act(e.target, async () => { RS = await call("/api/research", { method: "PUT", body: body(v) }); renderResearch(); }, "Saved."); });
}
$("#shToggle").addEventListener("click", (e) => act(e.currentTarget, async () => { RS = await call("/api/research", { method: "PUT", body: { sheet_on: !RS.sheet.on } }); renderResearch(); }));
$("#resRun").addEventListener("click", (e) => act(e.currentTarget, async () => { await call("/api/research/run", { method: "POST" }); }, "Started. It takes a few minutes."));

// ------------------------------------------------------------------ loading
async function load() {
  clearTimeout(timer);
  try {
    S = await call("/api/status");
    $("#app").classList.remove("hidden");
    $("#login").classList.add("hidden");
    render();
    if (S.data && S.data.sha !== leadsSha && !$("#view-leads").classList.contains("hidden")) loadLeads();
  } catch (e) {
    if (!$("#app").classList.contains("hidden")) toast(e.message, true);
  }
  const active = S && ((S.harvest && S.harvest.active) || (S.verify.job && ["queued", "running"].includes(S.verify.job.status)) ||
    (S.flow && ["harvesting", "verifying"].includes(S.flow.stage)) || quotaPending() || starting());
  if (!$("#app").classList.contains("hidden") && !document.hidden) timer = setTimeout(load, active ? 5000 : 30000);
}
// A tab nobody looks at asks nothing; it catches up when it is opened again.
document.addEventListener("visibilitychange", () => { if (!document.hidden && !$("#app").classList.contains("hidden")) load(); });
async function loadDomains(force = false) {
  if (domainsLoaded && !force) return;
  try {
    const d = await call("/api/domains");
    $("#domainsText").value = d.text;
    $("#domainsText").dataset.sha = d.sha || "";
    domainsLoaded = true;
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ render: overview
function render() {
  renderBanner();
  const a = S.verify.agent;
  setPill("#agentPill", a.online ? "on" : "off", a.online ? `PC agent online${a.host ? " · " + a.host : ""}` : `PC agent offline${a.last_seen ? " · " + when(a.last_seen) : ""}`);
  setPill("#ghPill", S.errors.harvest ? "off" : "on", S.errors.harvest ? "GitHub: problem" : "GitHub connected");
  setPill("#aiPill", S.ai ? "on" : "mid", S.ai ? "Workers AI ready" : "AI not connected");
  $("#updated").textContent = "Updated " + clock(S.now);
  const d = S.data;
  $("#navDomains").textContent = d && d.pending_domains ? String(d.pending_domains) : "";
  $("#navLeads").textContent = d && d.files["valid.csv"] ? String(d.files["valid.csv"]) : "";
  applyDefaults();
  renderScheduleSummary();
  renderPcQueue(); renderPcAgent();
  renderKpis(); renderPipeline(); renderQuota(); renderDomainStats(); renderHarvest(); renderVerify(); renderEvents(); renderCounts();
}

// ------------------------------------------------------------------ lead sources & free limits
function quotaPending() {
  if (!S || !S.quota_req) return false;
  const at = (S.quota && S.quota.at) || 0;
  return S.quota_req > at && nowS() - S.quota_req < 180;
}
const Q_STATUS = {
  ready: ["ok", "Ready"], exhausted: ["bad", "Used up, skipped"], paused: ["warn", "Paused for today"], no_key: ["", "No key"],
  paid_plan: ["warn", "Needs paid plan"], chrome_closed: ["", "Chrome not open"], error: ["bad", "Problem"],
};
function renderQuota() {
  const q = S.quota, rep = q && q.report, src = (S.data && S.data.sources) || {};
  const pend = quotaPending();
  $("#quotaBtn").disabled = busy || pend;
  $("#quotaState").textContent = pend ? "Checking the limits on the PC…" :
    q && q.at ? `Checked ${when(q.at)} by the PC agent${q.error ? " · last check failed: " + q.error : ""}` :
    "Not checked yet. The PC agent checks at start, after every run and every 6 hours.";
  const head = el("tr", {}, ...["Source", "Status", "Used (month, or today for daily limits)", "Left", "Leads found", "With email", "Useful", "Notes"].map((h) => el("th", { text: h })));
  const leadCells = (key) => {
    const s = src[key] || {};
    return [el("td", { text: num(s.people || 0) }), el("td", { text: num(s.email || 0) }), el("td", {}, el("b", { text: num(s.useful || 0) }))];
  };
  const rows = [el("tr", {}, el("td", { text: "Company websites (crawl)" }), el("td", {}, el("span", { class: "chip ok", text: "Always on" })),
    el("td", { text: "no limit" }), el("td", { text: "—" }), ...leadCells("website"),
    el("td", { class: "muted small", text: "Names and emails the company publishes on its own site." }))];
  if (S.database) {
    const d = S.database, pct = d.share < 0.01 ? "under 1%" : Math.round(d.share * 100) + "%";
    rows.push(el("tr", {}, el("td", { text: "Cloudflare database" }), el("td", {}, el("span", { class: "chip " + (d.paused ? "bad" : d.share >= 0.5 ? "warn" : "ok"), text: d.paused ? "Paused for today" : "Ready" })),
      el("td", { text: `${num(d.read)} / ${num(d.read_limit)} read · ${num(d.written)} / ${num(d.write_limit)} written` }), el("td", { text: `${pct} used` }),
      el("td", { text: "—" }), el("td", { text: "—" }), el("td", { text: "—" }),
      el("td", { class: "muted small", text: `Free daily limit, starts again at ${new Date(d.resets_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}. From 80% on, the research assistant waits so the dashboard keeps working.` })));
  }
  for (const t of (rep && rep.tools) || []) {
    const [cls, label] = Q_STATUS[t.status] || ["", t.status];
    let used = t.cap != null ? `${num(t.used)} / ${num(t.cap)} ${t.unit || ""}` : t.used ? num(t.used) : "—";
    if (t.searches_month_cap != null) used += ` · searches ${num(t.searches_month)} / ${num(t.searches_month_cap)}`;
    if (t.searches_day_cap != null) used += ` · today ${num(t.searches_today)} / ${num(t.searches_day_cap)}`;
    const back = t.status === "paused" ? " Back tomorrow." : t.status === "exhausted" && t.resets ? ` Back on ${t.resets}.` : "";
    const keyTag = t.keys_count > 1 ? ` (${t.keys_ready ?? 0}/${t.keys_count} keys ready)` : "";
    const acctNote = Array.isArray(t.accounts) && t.accounts.length > 1
      ? " · " + t.accounts.map((a) => `${a.label || ""} ${(Q_STATUS[a.status] || ["", a.status])[1].toLowerCase()}`.trim()).join(", ")
      : "";
    rows.push(el("tr", {}, el("td", { text: (t.label || t.name) + keyTag }), el("td", {}, el("span", { class: "chip " + cls, text: label })),
      el("td", { text: used }), el("td", { text: t.left != null ? num(t.left) : "—" }), ...leadCells(t.name),
      el("td", { class: "muted small", text: (t.note || "") + acctNote + back })));
  }
  fill($("#quotaTable"), el("thead", {}, head), el("tbody", {}, ...rows));
}
function setPill(sel, cls, text) { const p = $(sel); p.className = "pill " + cls; p.textContent = text; p.title = text; }
function renderBanner() {
  const msgs = [];
  const c = S.config;
  if (!c.data_token) msgs.push("GitHub access to the private data repo is not set up yet (GH_DATA_TOKEN).");
  if (!c.run_token) msgs.push("GitHub access to the harvest repo is not set up yet (GH_RUN_TOKEN).");
  if (!c.agent_token) msgs.push("The PC agent token is not set up yet (AGENT_TOKEN).");
  for (const [k, v] of Object.entries(S.errors || {})) msgs.push(`${k}: ${v}`);
  $("#banner").textContent = msgs.join("\n");
  $("#banner").classList.toggle("hidden", !msgs.length);
}
function kpi(v, label, color) {
  const k = el("div", { class: "kpi" }, el("b", { text: num(v) }), el("span", { text: label }));
  if (color) k.style.setProperty("--c", color);
  return k;
}
function renderKpis() {
  const d = S.data;
  if (!d) return fill($("#kpis"));
  fill($("#kpis"), kpi(d.domains, "domains in list", "#6366f1"), kpi(d.pending_domains, "waiting to harvest", "#fbbf24"),
    kpi(d.done, "domains harvested", "#818cf8"), kpi(d.files["people.csv"], "people found", "#22d3ee"),
    kpi(d.useful, "useful leads (name, title, email)", "#a78bfa"),
    kpi(d.files["valid.csv"], "valid emails", "#34d399"), kpi(d.files["catchall.csv"], "catch-all emails", "#f59e0b"));
}
function setStep(id, cls, status, detail, pct) {
  const s = $(id);
  s.className = "step " + (cls || "");
  s.querySelector(".step-s").textContent = status;
  s.querySelector(".step-d").textContent = detail || "";
  const bar = s.querySelector(".bar i");
  if (bar) { bar.parentElement.classList.toggle("hidden", pct == null); bar.style.width = `${Math.round(Math.min(1, pct || 0) * 100)}%`; }
}
function renderPipeline() {
  const d = S.data, L = S.learn, o = opts();
  const h = S.harvest || {}, act = h.active, v = S.verify, job = v.job, f = S.flow, fs = S.finder;
  // 0 find
  if (finder.running) setStep("#st-find", "run", "Searching…", finder.etaText || "");
  else if (fs) {
    const c = fs.counts || {};
    setStep("#st-find", fs.added ? "ok" : (c.new ? "warn" : ""), `#${fs.id}: ${fs.added || 0} added · ${c.new || 0} ready`, fs.label);
  } else setStep("#st-find", "", "No searches yet", "Describe who you sell to");
  // 1 domains
  if (d) setStep("#st-domains", d.pending_domains ? "ok" : "warn", `${num(d.domains)} in list · ${num(d.pending_domains)} new`,
    d.pending_domains ? "Ready to harvest" : "Add domains to start");
  else setStep("#st-domains", "bad", "Not reachable", S.errors.data || "");
  // 2 harvest
  const n = d ? Math.min(o.max_domains, d.pending_domains) : 0;
  const plan = n ? harvestPlan(n, o.batch_size, L) : null;
  if (act) {
    const elapsed = S.now - act.started, pct = elapsed / (elapsed + act.eta_s);
    setStep("#st-harvest", "run", act.stage, etaText(act.eta_s), pct);
  } else if (h.runs && h.runs[0]) {
    const r = h.runs[0];
    setStep("#st-harvest", r.conclusion === "success" ? "ok" : "bad", `Last run ${r.conclusion} · ${when(r.updated)}`,
      plan ? `Next: ${n} domains, about ${fmtDur(plan.total_s)}` : "Nothing new to harvest", null);
  } else setStep("#st-harvest", "", "No runs yet", plan ? `Next: ${n} domains, about ${fmtDur(plan.total_s)}` : "", null);
  // 3 verify
  const jobActive = job && ["queued", "running"].includes(job.status);
  if (jobActive) {
    const p = job.progress || {};
    const pct = p.total ? p.done / p.total : job.status === "running" ? 0.03 : 0;
    const label = job.status === "queued" ? (v.agent.online ? "Queued, starting soon" : "Waiting for the PC agent") :
      p.total != null ? `Checked ${p.done}/${p.total} domains` : (p.phase || "Starting");
    setStep("#st-verify", job.status === "queued" && !v.agent.online ? "warn" : "run", label, etaText(v.eta_s), pct);
  } else {
    const est = d ? Math.min(30 + (d.to_verify_domains + (o.retry ? Math.ceil(d.tried_inconclusive / 2) : 0)) * L.verify_spd, o.budget_minutes * 60 + 30) : null;
    const last = job ? `Last ${job.kind === "verify" ? "check" : "port test"} ${job.status} · ${when(job.finished || job.created)}` : "Not run yet";
    setStep("#st-verify", !v.agent.online ? "warn" : job && job.status === "failed" ? "bad" : job ? "ok" : "",
      last, d ? `${d.to_verify_rows} emails waiting${d.to_verify_rows ? `, about ${fmtDur(est)}` : ""}${!v.agent.online ? " · PC agent offline" : ""}` : "", null);
  }
  // 4 leads
  if (d) setStep("#st-leads", d.files["valid.csv"] ? "ok" : "", `${num(d.files["valid.csv"])} valid · ${num(d.files["new-leads.csv"])} new`,
    `${num(d.files["catchall.csv"])} catch-all · ${num(d.people_status.unverified || 0)} unverified`);
  // flow
  const running = f && ["harvesting", "verifying"].includes(f.stage);
  $("#flowCancelBtn").classList.toggle("hidden", !running);
  $("#flowBtn").disabled = busy || !!running || !!act || !!jobActive || !n;
  $("#flowBtn").title = !n ? "No new domains to harvest. Find companies or add domains first." : "";
  if (running) $("#flowState").textContent = `Full flow #${f.id}: ${f.stage === "harvesting" ? "harvesting on GitHub" : "checking emails on this PC"} · ${etaText(f.eta_s)}`;
  else if (f) $("#flowState").textContent = `Last full flow #${f.id}: ${f.stage}${f.message ? " · " + f.message : ""} · ${when(f.finished || f.updated)}`;
  else $("#flowState").textContent = "Harvest websites on GitHub, then check emails on this PC.";
  const vEst = Math.min(30 + ((d ? d.to_verify_domains : 0) + n * 0.7) * L.verify_spd, o.budget_minutes * 60 + 60);
  $("#flowEst").textContent = running ? "" : plan ? `Next full run: ${n} domains · about ${fmtDur(plan.total_s + vEst)} in total (harvest ${fmtDur(plan.total_s)} + email check ${fmtDur(vEst)})` : "";
}
function renderDomainStats() {
  const d = S.data;
  if (!d) return fill($("#domainStats"));
  fill($("#domainStats"), kpi(d.domains, "in list", "#6366f1"), kpi(d.domains - d.pending_domains, "already harvested", "#818cf8"),
    kpi(d.pending_domains, "new", "#34d399"), d.invalid_lines ? kpi(d.invalid_lines, "lines ignored", "#f87171") : null);
}
function chipFor(j) {
  const cls = j.status !== "completed" ? (j.status === "in_progress" ? "run" : "") : j.conclusion === "success" ? "ok" : j.conclusion === "skipped" ? "" : "bad";
  return el("span", { class: "chip " + cls, text: `${j.name}: ${j.status === "completed" ? j.conclusion : j.status.replace("_", " ")}` });
}
function renderHarvest() {
  const h = S.harvest || {}, a = h.active;
  $("#harvestCancelBtn").classList.toggle("hidden", !a);
  const d = S.data, n = d ? Math.min(opts().max_domains, d.pending_domains) : 0;
  $("#harvestBtn").disabled = !!a || !n;
  if (a) {
    fill($("#harvestNow"),
      el("div", { class: "big-line", text: `Run #${a.number}: ${a.stage}` }),
      el("div", { class: "muted", text: `${a.meta ? a.meta.n + " domains · " : ""}started ${when(a.started)} · ${etaText(a.eta_s)}` }),
      el("div", { class: "chips" }, ...a.jobs.map(chipFor)),
      el("a", { href: a.url, target: "_blank", rel: "noopener", text: "Open on GitHub ↗" }));
  } else {
    const plan = n ? harvestPlan(n, opts().batch_size, S.learn) : null;
    fill($("#harvestNow"), el("div", { class: "muted", text: plan
      ? `Ready: ${n} new domain(s) in ${plan.batches} batch(es), about ${fmtDur(plan.total_s)}.`
      : "Nothing new to harvest. Find companies or add domains first." }));
  }
  fill($("#runs"), ...(h.runs || []).map((r) => el("li", {},
    el("a", { href: r.url, target: "_blank", rel: "noopener", text: `Run #${r.number}` }),
    el("span", { class: "chip " + (r.conclusion === "success" ? "ok" : r.status !== "completed" ? "run" : "bad"), text: r.status === "completed" ? r.conclusion : r.status.replace("_", " ") }),
    el("span", { class: "muted small", text: `${when(r.created)} · ${fmtDur((r.status === "completed" ? r.updated : S.now) - r.started)}` }))));
  if (!(h.runs || []).length) fill($("#runs"), el("li", { class: "muted", text: "No runs yet." }));
}
function renderVerify() {
  const v = S.verify, job = v.job;
  const active = job && ["queued", "running"].includes(job.status);
  $("#verifyCancelBtn").classList.toggle("hidden", !active);
  $("#verifyBtn").disabled = !!active || !!(S.harvest && S.harvest.active);
  $("#selftestBtn").disabled = !!active;
  const parts = [];
  if (!v.agent.online) parts.push(el("div", { class: "banner", text: "The PC agent is offline. Start it with the button at the top of this page, or set it up in Settings." }));
  if (job) {
    const p = job.progress || {};
    parts.push(el("div", { class: "big-line", text: `${job.kind === "verify" ? "Email check" : "Port 25 test"} #${job.id}: ${job.status}${job.cancel && active ? " (cancelling)" : ""}` }));
    if (active) {
      parts.push(el("div", { class: "muted", text: `${p.phase || ""}${p.total != null ? ` · ${p.done}/${p.total} domains (${p.rows ?? "?"} emails)` : ""} · ${etaText(v.eta_s)}` }));
      if (p.total) { const b = el("div", { class: "bar" }, el("i")); b.firstChild.style.width = `${Math.round((p.done / p.total) * 100)}%`; parts.push(b); }
    }
    if (job.summary) parts.push(el("div", { class: "muted", text: job.summary }));
  } else parts.push(el("div", { class: "muted", text: "No email checks yet." }));
  fill($("#verifyNow"), ...parts);
  const log = $("#log");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = job && job.log ? job.log : "(no output yet)";
  if (atBottom) log.scrollTop = log.scrollHeight;
}
function renderEvents() {
  fill($("#events"), ...(S.events || []).map((e) => el("li", {}, el("span", { text: e.text }), el("span", { class: "muted small", text: when(e.ts) }))));
  if (!(S.events || []).length) fill($("#events"), el("li", { class: "muted", text: "Nothing yet." }));
  const cm = (S.data && S.data.commits) || [];
  fill($("#commits"), ...cm.map((c) => el("li", {}, el("span", { text: c.msg }), el("span", { class: "muted small", text: `${c.sha} · ${when(c.ts)}` }))));
  if (!cm.length) fill($("#commits"), el("li", { class: "muted", text: "Nothing yet." }));
}

// ------------------------------------------------------------------ leads
function renderCounts() {
  const d = S.data;
  fill($("#tabs"), ...FILES.map(([f, label]) => {
    const b = el("button", { class: f === leadsFile ? "active" : "", text: `${label}${d ? " · " + num(d.files[f]) : ""}` });
    b.addEventListener("click", () => { leadsFile = f; renderCounts(); loadLeads(true); });
    return b;
  }));
  if (!d) return fill($("#leadCounts"));
  const st = d.people_status;
  fill($("#leadCounts"), kpi(d.files["valid.csv"], "valid emails", "#34d399"), kpi(d.files["catchall.csv"], "catch-all", "#f59e0b"),
    kpi(st.unverified || 0, "unverified", "#818cf8"), kpi(d.tried_inconclusive, "tried, inconclusive", "#64748b"),
    kpi(st.role || 0, "role addresses", "#22d3ee"), kpi(st.name_only || 0, "names, no email", "#a78bfa"), kpi(d.files["review.csv"], "for review", "#f87171"),
    kpi(((d.phone_tiers || {}).A || 0) + ((d.phone_tiers || {}).B || 0), "person mobiles (A+B)", "#2dd4bf"),
    kpi(d.company_phone_rows || 0, "leads with a company phone", "#4ade80"),
    kpi(d.files["company.csv"] || 0, "company lines (C)", "#94a3b8"), kpi(d.files["company-info.csv"] || 0, "companies with details", "#fbbf24"));
}
async function loadLeads(force = false) {
  if (!S || !S.data) return;
  if (!force && leadsSha === S.data.sha) return;
  const q = $("#search").value.trim();
  try {
    const r = await call(`/api/leads?file=${encodeURIComponent(leadsFile)}&limit=300&q=${encodeURIComponent(q)}&seg=${encodeURIComponent($("#segSel").value)}&dm=${$("#dmOnly").checked ? 1 : 0}&mobile=${$("#mobileOnly").checked ? 1 : 0}&size=${encodeURIComponent($("#sizeSel").value)}`);
    leadsSha = S.data.sha;
    renderLeads(r);
  } catch (e) { $("#leadsMeta").textContent = e.message; }
}
function renderLeads(r) {
  const idx = (r.file === "company-info.csv" ? INFO_COLS : r.file === "register.csv" ? REG_COLS : SHOW_COLS).map((c) => r.header.indexOf(c)).filter((i) => i >= 0);
  const cols = idx.length ? idx : r.header.map((_, i) => i);
  const si = r.header.indexOf("status"), di = r.header.indexOf("domain"), ti = r.header.indexOf("title");
  const thead = el("thead", {}, el("tr", {}, ...cols.map((i) => el("th", { text: r.header[i] })), el("th", { text: "segment" })));
  const tbody = el("tbody", {}, ...r.rows.map((row, n) => {
    const seg = di >= 0 ? r.segments[(row[di] || "").toLowerCase()] : null;
    return el("tr", {}, ...cols.map((i) => {
      const td = el("td", { class: i === si ? "s-" + row[i] : "", title: row[i] || "" });
      if (i === ti && r.dm[n]) td.append(el("span", { class: "star", title: "Decision maker", text: "★" }));
      td.append(row[i] || "");
      return td;
    }), el("td", { class: "segtag", text: seg ? [seg.industry, seg.region, seg.size ? `${SIZE_TEXT[seg.size] || seg.size} staff` : ""].filter(Boolean).join(" · ") : "" }));
  }));
  fill($("#leadsTable"), thead, tbody);
  $("#leadsMeta").textContent = r.total ? `Showing ${r.rows.length} of ${r.matched}${r.matched !== r.total ? ` matches (${r.total} rows)` : " rows"}. ★ = decision maker. Download for the full file.` : "No rows in this file yet.";
}

// ------------------------------------------------------------------ finder
const finder = { running: false, steps: [], search: null, cands: [], sel: new Set(), filter: "new", etaText: "", sizes: new Set(), sizeUnknown: true };
const SIZE_BANDS = ["1-10", "11-50", "51-200", "201-1000", "1001+"];
const SIZE_TEXT = { "1-10": "1–10", "11-50": "11–50", "51-200": "51–200", "201-1000": "201–1,000", "1001+": "1,000+" };
const formSizes = new Set();
function sizePicks(box, set, onChange) {
  fill(box, ...SIZE_BANDS.map((k) => {
    const b = el("button", { type: "button", class: "pick" + (set.has(k) ? " on" : ""), text: SIZE_TEXT[k] });
    b.addEventListener("click", () => { set.has(k) ? set.delete(k) : set.add(k); b.classList.toggle("on", set.has(k)); onChange && onChange(); });
    return b;
  }));
}
sizePicks($("#fSizes"), formSizes);
// A company passes the team-size filter when its band is picked, or its size is unknown and unknowns are kept.
const sizeOk = (x) => !finder.sizes.size || (x.size ? finder.sizes.has(x.size) : finder.sizeUnknown);
function sizeEl(x) {
  if (!x.size) return el("span", { class: "muted", title: x.size_src === "none" ? "AI could not tell" : "Not estimated yet", text: "?" });
  const t = SIZE_TEXT[x.size] || x.size;
  return el("span", { class: "size", title: x.size_src === "count" && x.employees ? `${num(x.employees)} employees (Wikidata)` : "AI estimate" },
    x.size_src === "count" && x.employees ? num(x.employees) : t, x.size_src === "ai" ? el("span", { class: "est", text: "est." }) : null);
}
const FSTEPS = [
  { k: "plan", label: "Understand the brief", est: 8 },
  { k: "map", label: "OpenStreetMap places", est: 40 },
  { k: "wikidata", label: "Wikidata organisations", est: 10 },
  { k: "ai", label: "AI suggestions", est: 15 },
  { k: "check", label: "Remove duplicates, check mail servers", est: 10 },
  { k: "score", label: "Rank by fit and team size (AI)", est: 15 },
];
let finderLoaded = false;
async function loadFinder() {
  try {
    const r = await call("/api/finder");
    if (!finderLoaded) {
      if (r.profile.seller && !$("#fSeller").value) $("#fSeller").value = r.profile.seller;
      if (r.profile.offering && !$("#fOffering").value) $("#fOffering").value = r.profile.offering;
      if (!r.ai) { $("#sAi").checked = false; $("#sAi").disabled = true; $("#oScore").checked = false; $("#oScore").disabled = true; }
      finderLoaded = true;
    }
    renderSearches(r.searches);
    fillSegments(r.searches);
    if (!finder.search && !finder.running && r.searches[0]) openSearch(r.searches[0].id, false);
  } catch (e) { toast(e.message, true); }
}
function fillSegments(searches) {
  const sel = $("#segSel"), cur = sel.value;
  fill(sel, el("option", { value: "", text: "All segments" }), ...searches.filter((s) => s.added).map((s) => el("option", { value: String(s.id), text: `#${s.id} ${s.label}` })));
  sel.value = cur;
}
function renderSearches(list) {
  fill($("#searches"), ...list.map((s) => {
    const c = s.counts || {};
    const open = el("button", { class: "btn ghost sm", text: "Open" });
    open.addEventListener("click", () => openSearch(s.id, true));
    return el("li", {}, el("span", {}, el("b", { text: `#${s.id} ` }), s.label, el("div", { class: "muted small", text: `${when(s.created)} · ${c.new || 0} new · ${s.added || 0} added · ${(c.in_list || 0) + (c.harvested || 0)} already had` })), open);
  }));
  if (!list.length) fill($("#searches"), el("li", { class: "muted", text: "No searches yet." }));
}
function stepState(k, st, msg) {
  const s = finder.steps.find((x) => x.k === k);
  if (!s) return;
  if (st === "run" && s.st !== "run") s.t0 = Date.now();
  if (["ok", "bad", "skip"].includes(st)) s.t1 = Date.now();
  s.st = st; if (msg != null) s.msg = msg;
  renderFinderSteps();
}
function renderFinderSteps() {
  const done = finder.steps.filter((s) => ["ok", "bad", "skip"].includes(s.st));
  let left = 0;
  for (const s of finder.steps) {
    if (["ok", "bad", "skip"].includes(s.st)) continue;
    const est = s.est();
    left += s.st === "run" ? Math.max(2, est - (Date.now() - s.t0) / 1000) : est;
  }
  const total = finder.steps.reduce((a, s) => a + (s.t1 && s.t0 ? (s.t1 - s.t0) / 1000 : 0), 0) + left;
  const pct = finder.steps.length ? (finder.running ? Math.min(0.97, (total - left) / Math.max(1, total)) : done.length === finder.steps.length ? 1 : 0) : 0;
  $("#findBar").style.width = `${Math.round(pct * 100)}%`;
  finder.etaText = finder.running ? `about ${fmtDur(left)} left` : "";
  $("#findEta").textContent = finder.running ? finder.etaText : finder.steps.length ? "Finished" : "";
  fill($("#findSteps"), ...finder.steps.map((s) => el("li", { class: s.st || "" },
    el("span", { class: "dot", text: s.st === "ok" ? "✓" : s.st === "bad" ? "!" : s.st === "skip" ? "–" : "" }),
    el("div", {}, el("b", { text: s.label }), el("div", { class: "m", text: s.msg || (s.st ? "" : "Waiting") })),
    el("span", { class: "muted small", text: s.t1 && s.t0 ? fmtDur((s.t1 - s.t0) / 1000) : s.st === "run" ? `~${fmtDur(s.est())}` : "" }))));
  if (S) renderPipeline();
}
function renderPlan(s) {
  const p = s.plan || {};
  const box = $("#planBox");
  box.classList.remove("hidden");
  fill(box,
    el("div", {}, el("div", { class: "lbl", text: "Target" }), `${p.industry_label || s.params.industry} · ${s.region.display || s.region.name || s.params.region}`),
    p.pitch ? el("div", {}, el("div", { class: "lbl", text: "Why they buy" }), p.pitch) : null,
    el("div", {}, el("div", { class: "lbl", text: "Decision makers to look for" }), el("div", { class: "chips" }, ...(p.target_titles || []).map((t) => el("span", { class: "chip ai", text: t })))),
    el("div", { class: "muted small", text: `Map categories: ${(p.osm_tags || []).map((t) => t.join("=")).join(", ") || "none"} · Wikidata: ${(p.wikidata_terms || []).join(", ") || "none"}${p.ai_error ? " · AI note: " + p.ai_error : ""}` }));
}

$("#findForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  if (finder.running) return;
  const body = {
    seller: $("#fSeller").value, offering: $("#fOffering").value, industry: $("#fIndustry").value, region: $("#fRegion").value, count: +$("#fCount").value,
    sources: { map: $("#sMap").checked, wikidata: $("#sWiki").checked, ai: $("#sAi").checked },
    skip_chains: $("#oChains").checked, skip_gov: $("#oGov").checked, score: $("#oScore").checked,
    sizes: [...formSizes], size_unknown: $("#oSizeUnknown").checked,
  };
  if (!body.sources.map && !body.sources.wikidata && !body.sources.ai) return toast("Pick at least one source.", true);
  if (body.sizes.length && !body.score && !$("#oScore").disabled) { body.score = true; $("#oScore").checked = true; toast("Team size is estimated during AI ranking, so ranking was switched on."); }
  runFinder(body);
});

// overpass-api.de refuses Cloudflare's servers but answers normal browsers, so when the
// Worker cannot reach any map server the page asks them itself and hands the answer back.
// These hosts are allowed in connect-src (public/_headers).
const OVERPASS_BROWSER = ["https://overpass-api.de/api/interpreter", "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
  "https://overpass.kumi.systems/api/interpreter", "https://overpass.private.coffee/api/interpreter"];
async function osmFromBrowser(id) {
  const { query } = await call("/api/finder/osm-query", { method: "POST", body: { id } });
  if (!query) return null;
  const fails = [];
  for (const u of OVERPASS_BROWSER) {
    const host = new URL(u).hostname;
    try {
      const r = await fetch(u, { method: "POST", body: new URLSearchParams({ data: query }), credentials: "omit", signal: AbortSignal.timeout(45000) });
      const t = await r.text();
      if (r.ok && !t.startsWith("<") && !/runtime error|rate_limited/i.test(t.slice(0, 1500))) {
        return await call("/api/finder/osm-text", { method: "POST", body: { id, text: t } });
      }
      fails.push(`${host}: ${r.ok ? "server error" : r.status}`);
    } catch (e) { fails.push(`${host}: ${e.name === "TimeoutError" ? "no answer" : "unreachable"}`); }
  }
  throw new Error(fails.join("; "));
}

async function runFinder(body) {
  finder.running = true; finder.search = null; finder.cands = []; finder.sel = new Set();
  $("#findBtn").disabled = true;
  $("#resultsCard").classList.add("hidden");
  $("#planBox").classList.add("hidden");
  let checkTotal = 0, checkLeft = null, scoreLeft = null;
  finder.steps = FSTEPS.map((s) => ({ ...s, st: "", msg: "", est: () => s.est }));
  const chk = finder.steps.find((s) => s.k === "check"), sc = finder.steps.find((s) => s.k === "score");
  chk.est = () => (checkLeft == null ? 12 : Math.ceil(checkLeft / 40) * 3 + 1);
  sc.est = () => (scoreLeft == null ? 10 : Math.ceil(scoreLeft / 40) * 2);
  renderFinderSteps();
  const tick = setInterval(renderFinderSteps, 1000);
  try {
    stepState("plan", "run", "Reading your brief and finding the region");
    const pl = await call("/api/finder/plan", { method: "POST", body });
    const s = pl.search;
    finder.search = s;
    renderPlan(s);
    stepState("plan", "ok", `${s.plan.industry_label} in ${pl.region.display}`);
    for (const k of ["map", "wikidata", "ai"]) {
      if (!s.params.sources[k]) { stepState(k, "skip", k === "ai" && body.sources.ai ? "AI unavailable right now" : "Not selected"); continue; }
      // Public map and Wikidata servers are often busy for a moment, so each source gets up to 3 tries.
      for (let attempt = 1; attempt <= 3; attempt++) {
        stepState(k, "run", attempt === 1 ? "Searching…" : `Searching again (try ${attempt} of 3)…`);
        try {
          const r = await call("/api/finder/source", { method: "POST", body: { id: s.id, source: k } });
          stepState(k, "ok", r.message);
          break;
        } catch (e) {
          if (k === "map" && !/allowance|not connected/i.test(e.message)) {
            stepState(k, "run", "Cloud servers refused, asking OpenStreetMap from this browser…");
            const r = await osmFromBrowser(s.id).catch((e2) => ({ fail: e2.message }));
            if (r && !r.fail) { stepState(k, "ok", r.message + " (fetched by this browser)"); break; }
            if (attempt === 3) { stepState(k, "bad", `${e.message} This browser could not reach them either (${r ? r.fail : "no query"}).`); break; }
          }
          if (attempt === 3 || /allowance|not connected/i.test(e.message)) { stepState(k, "bad", e.message); break; }
          const wait = attempt * (k === "map" ? 15 : 10);
          stepState(k, "run", `Server busy, trying again in ${wait} s`);
          await new Promise((res) => setTimeout(res, wait * 1000));
        }
      }
    }
    stepState("check", "run", "Comparing with your lists…");
    for (let i = 0; i < 100; i++) {
      const r = await call("/api/finder/check", { method: "POST", body: { id: s.id } });
      checkLeft = r.remaining;
      const c = r.counts; checkTotal = Object.values(c).reduce((a, b) => a + b, 0);
      stepState("check", "run", `Checked ${checkTotal - r.remaining} of ${checkTotal} · ${c.new || 0} new, ${(c.in_list || 0) + (c.harvested || 0)} already had, ${c.no_mail || 0} no mail server`);
      if (!r.remaining) { stepState("check", "ok"); break; }
    }
    if (s.params.score && S && S.ai) {
      stepState("score", "run", "Scoring…");
      let scored = 0;
      for (let i = 0; i < 15; i++) {
        const r = await call("/api/finder/score", { method: "POST", body: { id: s.id } });
        if (r.error) { stepState("score", "bad", r.error); break; }
        scored += r.scored; scoreLeft = r.remaining;
        stepState("score", "run", `Scored and sized ${scored}${r.remaining ? `, ${r.remaining} to go` : ""}`);
        if (!r.remaining) { stepState("score", "ok", `Scored ${scored} companies`); break; }
      }
      if (finder.steps.find((x) => x.k === "score").st === "run") stepState("score", "ok", `Scored the top ${scored}; the rest are unscored`);
    } else stepState("score", "skip", "Not selected");
    const fin = await call("/api/finder/finish", { method: "POST", body: { id: s.id } });
    toast(`Found ${fin.counts.new || 0} new companies. Pick the ones to add.`);
    await openSearch(s.id, false);
    loadFinder(); load();
  } catch (e) {
    const run = finder.steps.find((x) => x.st === "run");
    if (run) stepState(run.k, "bad", e.message);
    toast(e.message, true);
  } finally {
    clearInterval(tick);
    finder.running = false;
    $("#findBtn").disabled = false;
    renderFinderSteps();
  }
}

async function openSearch(id, scroll) {
  try {
    const r = await call(`/api/finder/search?id=${id}`);
    finder.search = r.search; finder.cands = r.candidates;
    // Pre-select the best matches, up to the number asked for (the list is already sorted by fit).
    const prm = r.search.params || {};
    finder.sizes = new Set((prm.sizes || []).filter((k) => SIZE_BANDS.includes(k)));
    finder.sizeUnknown = prm.size_unknown !== false;
    $("#resUnknown").checked = finder.sizeUnknown;
    finder.sel = new Set(r.candidates.filter((c) => c.status === "new" && sizeOk(c)).slice(0, prm.count || 100).map((c) => c.domain));
    finder.filter = r.candidates.some((c) => c.status === "new") ? "new" : "all";
    if (!finder.running && !finder.steps.length) renderPlan(r.search);
    renderResults();
    if (scroll) $("#resultsCard").scrollIntoView({ behavior: "smooth" });
  } catch (e) { toast(e.message, true); }
}
const FILTERS = [["new", "New"], ["have", "Already have"], ["added", "Added"], ["no_mail", "No mail server"], ["skipped", "Skipped"], ["all", "All"]];
const inFilter = (c, f) => f === "all" || (f === "have" ? ["in_list", "harvested"].includes(c.status) : c.status === f);
const STATUS_TXT = { new: "New", added: "Added", in_list: "In your list", harvested: "Already harvested", no_mail: "No mail server", skipped: "Skipped", pending: "Not checked" };
function fitEl(f) {
  if (!f) return el("span", { class: "muted", text: "—" });
  return el("span", { class: "fit", title: `${f} of 5` }, "★".repeat(f), el("span", { class: "off", text: "★".repeat(5 - f) }));
}
function renderResults() {
  const s = finder.search, all = finder.cands;
  $("#resultsCard").classList.remove("hidden");
  $("#resTitle").textContent = `#${s.id} · ${s.label}`;
  const c = s.counts || {};
  $("#resSub").textContent = `${all.length} companies found · ${c.new || 0} new · ${(c.in_list || 0) + (c.harvested || 0)} already in your lists (duplicates removed) · ${s.added || 0} added · best ${(s.params && s.params.count) || 100} pre-selected`;
  sizePicks($("#resSizes"), finder.sizes, sizeChanged);
  const unsized = all.filter((x) => ["new", "added"].includes(x.status) && !x.size_src).length;
  $("#sizeBtn").classList.toggle("hidden", !unsized || !(S && S.ai) || finder.running);
  const hiddenBySize = all.filter((x) => inFilter(x, finder.filter) && !sizeOk(x)).length;
  $("#sizeMsg").textContent = [unsized ? `${unsized} without a size estimate` : "", hiddenBySize ? `${hiddenBySize} hidden by team size` : ""].filter(Boolean).join(" · ");
  fill($("#resTabs"), ...FILTERS.map(([k, label]) => {
    const n = all.filter((x) => inFilter(x, k) && sizeOk(x)).length;
    const b = el("button", { class: finder.filter === k ? "active" : "", text: `${label} · ${n}` });
    b.addEventListener("click", () => { finder.filter = k; renderResults(); });
    return b;
  }));
  const q = $("#resSearch").value.trim().toLowerCase();
  const rows = all.filter((x) => inFilter(x, finder.filter) && sizeOk(x) && (!q || `${x.domain} ${x.name || ""} ${x.category || ""} ${x.city || ""}`.toLowerCase().includes(q)));
  const shown = rows.slice(0, 1000);
  const selectable = (x) => x.status === "new";
  const allBox = el("input", { type: "checkbox", title: "Select all shown" });
  allBox.checked = shown.some(selectable) && shown.filter(selectable).every((x) => finder.sel.has(x.domain));
  allBox.addEventListener("change", () => { for (const x of shown.filter(selectable)) allBox.checked ? finder.sel.add(x.domain) : finder.sel.delete(x.domain); renderResults(); });
  const thead = el("thead", {}, el("tr", {}, el("th", {}, allBox), ...["Company", "Domain", "Fit", "Team size", "Why", "Type", "Where", "Found by", "Mail", "Status"].map((h) => el("th", { text: h }))));
  const tbody = el("tbody", {}, ...shown.map((x) => {
    const box = el("input", { type: "checkbox", disabled: !selectable(x) });
    box.checked = finder.sel.has(x.domain);
    box.addEventListener("change", () => { box.checked ? finder.sel.add(x.domain) : finder.sel.delete(x.domain); tr.classList.toggle("sel", box.checked); updateSel(); });
    const tr = el("tr", { class: box.checked ? "sel" : "" },
      el("td", {}, box),
      el("td", { title: x.name || "", text: x.name || "" }),
      el("td", {}, el("a", { href: `https://${x.domain}`, target: "_blank", rel: "noopener noreferrer", text: x.domain })),
      el("td", {}, fitEl(x.fit)),
      el("td", {}, sizeEl(x)),
      el("td", { class: "muted", title: x.fit_reason || "", text: x.fit_reason || "" }),
      el("td", { text: x.category || "" }),
      el("td", { text: [x.city, x.locations > 1 ? `${x.locations} locations` : ""].filter(Boolean).join(" · ") }),
      el("td", {}, ...(x.sources || "").split(",").filter(Boolean).map((src) => el("span", { class: "chip" + (src === "ai" ? " ai" : ""), text: src === "map" ? "Map" : src === "wikidata" ? "Wikidata" : "AI" }))),
      el("td", { class: "muted", text: x.mail || "" }),
      el("td", {}, el("span", { class: "st " + x.status, title: x.reason || "", text: STATUS_TXT[x.status] || x.status })));
    return tr;
  }));
  fill($("#resTable"), thead, tbody);
  $("#resMeta").textContent = rows.length > shown.length ? `Showing the first ${shown.length} of ${rows.length}. Use the filter box to narrow down.` : `${rows.length} shown. Hover a status to see why.`;
  updateSel();
}
function updateSel() {
  const n = finder.sel.size;
  $("#selCount").textContent = n ? `${n} selected` : "Nothing selected";
  $("#addBtn").disabled = !n || busy;
  $("#addRunBtn").disabled = !n || busy;
}
$("#resSearch").addEventListener("input", () => { clearTimeout($("#resSearch").t); $("#resSearch").t = setTimeout(renderResults, 200); });
$("#selNew").addEventListener("click", () => { finder.sel = new Set(finder.cands.filter((c) => c.status === "new" && sizeOk(c)).map((c) => c.domain)); renderResults(); });
$("#selFit").addEventListener("click", () => { finder.sel = new Set(finder.cands.filter((c) => c.status === "new" && c.fit >= 4 && sizeOk(c)).map((c) => c.domain)); renderResults(); });
// Changing the team-size filter also unticks companies it now hides, so "Add selected" adds only what you see.
function sizeChanged() {
  for (const c of finder.cands) if (finder.sel.has(c.domain) && !sizeOk(c)) finder.sel.delete(c.domain);
  renderResults();
}
$("#resUnknown").addEventListener("change", () => { finder.sizeUnknown = $("#resUnknown").checked; sizeChanged(); });
// Older searches (or ones run without AI ranking) have no size estimates yet: fill them in on request.
$("#sizeBtn").addEventListener("click", async () => {
  if (!finder.search || finder.running) return;
  const btn = $("#sizeBtn"); btn.disabled = true;
  try {
    let done = 0;
    for (let i = 0; i < 20; i++) {
      $("#sizeMsg").textContent = `Estimating team sizes… ${done} done`;
      const r = await call("/api/finder/score", { method: "POST", body: { id: finder.search.id } });
      if (r.error) throw new Error(r.error);
      done += r.scored;
      if (!r.remaining || !r.scored) break;
    }
    toast(`Estimated team size for ${done} companies.`);
    const keepSizes = new Set(finder.sizes), keepUnknown = finder.sizeUnknown, keepSel = finder.sel;
    await openSearch(finder.search.id, false);
    finder.sizes = keepSizes; finder.sizeUnknown = keepUnknown; $("#resUnknown").checked = keepUnknown;
    finder.sel = new Set([...keepSel].filter((d) => finder.cands.some((c) => c.domain === d && c.status === "new")));
    renderResults();
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; }
});
$("#selNone").addEventListener("click", () => { finder.sel = new Set(); renderResults(); });
async function addSelected(thenRun) {
  if (busy || !finder.search) return;
  const domains = [...finder.sel];
  if (thenRun && !confirm(`Add ${domains.length} companies and start the full flow now?`)) return;
  busy = true; updateSel();
  try {
    const r = await call("/api/finder/add", { method: "POST", body: { id: finder.search.id, domains } });
    toast(r.added ? `Added ${r.added} new domain(s) to your list${r.skipped ? `; ${r.skipped} were already there` : ""}.` : r.message);
    domainsLoaded = false;
    await openSearch(finder.search.id, false);
    if (thenRun && r.added) {
      await call("/api/refresh", { method: "POST" });
      await call("/api/flow", { method: "POST", body: opts() });
      toast("Full flow started. Follow it on the Overview page.");
      location.hash = "#overview";
    }
  } catch (e) { toast(e.message, true); }
  finally { busy = false; updateSel(); load(); loadFinder(); }
}
$("#addBtn").addEventListener("click", () => addSelected(false));
$("#addRunBtn").addEventListener("click", () => addSelected(true));

// ------------------------------------------------------------------ schedule & settings
const DAY_OPTS = [["mon", "Mon"], ["tue", "Tue"], ["wed", "Wed"], ["thu", "Thu"], ["fri", "Fri"], ["sat", "Sat"], ["sun", "Sun"]];
const MODE_OPTS = [
  ["discover_harvest_sync", "Full pipeline (Discover + Harvest + Enrich + API Verify + Postroom)"],
  ["harvest_sync", "Harvest queued domains (+ Enrich + API Verify + Postroom)"],
  ["verify_api_sync", "Cloud email check only (QuickEmailVerification + Postroom)"],
  ["verify_pc_sync", "Laptop PC email check (Port 25 + Enrich + Postroom)"],
];
const REGION_MODE_OPTS = [
  ["pair_us_india", "Pair 1 US + 1 non-US region each run"],
  ["rotate", "Rotate N regions in order each run"],
  ["all", "Run up to N regions until company target is met"],
];
const TIME_OPTS = [];
for (let h = 0; h < 24; h++) for (const m of ["00", "30"]) TIME_OPTS.push(`${String(h).padStart(2, "0")}:${m}`);
const LOCAL_TZ = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch { return ""; } })();
const TZ_OPTS = [...new Set([LOCAL_TZ, "Asia/Kolkata", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "Europe/London", "Asia/Singapore", "UTC"].filter(Boolean))];
let schedState = null, schedPresets = { us: [], india: [] };

function applyDefaults() {
  if (defaultsApplied || !S || !S.schedule || !S.schedule.defaults) return;
  const df = S.schedule.defaults;
  $("#maxDomains").value = df.max_domains ?? 150;
  $("#batchSize").value = df.batch_size ?? 30;
  $("#budget").value = df.budget_minutes ?? 60;
  $("#retry").checked = !!df.retry;
  $("#enrich").checked = df.enrich !== false;
  defaultsApplied = true;
}

function renderScheduleSummary() {
  const box = $("#schedSummary");
  if (!box || !S || !S.schedule) return;
  const active = (S.schedule.runs || []).filter((r) => r.enabled);
  box.textContent = active.length
    ? `Scheduled: ${active.map((r) => `${r.name} (${r.time} ${r.timezone})`).join(" · ")}`
    : "Scheduled automation: paused (enable a run in Settings)";
}

function makeSelect(options, current, onChange) {
  const sel = el("select", {});
  for (const [val, label] of options) sel.append(el("option", { value: val, text: label }));
  sel.value = current;
  sel.addEventListener("change", () => onChange(sel.value));
  return sel;
}

function newBlankRun(n) {
  const us = schedPresets.us.length ? schedPresets.us : ["New York City, United States", "Boston, United States"];
  return {
    id: `run-${Date.now().toString(36)}-${n}`,
    name: `US Scheduled Run ${n}`,
    enabled: true,
    time: "09:00",
    timezone: LOCAL_TZ || "Asia/Kolkata",
    days: ["mon", "tue", "wed", "thu", "fri"],
    mode: "discover_harvest_sync",
    seller: ($("#fSeller") && $("#fSeller").value) || "Infinitesol",
    offering: ($("#fOffering") && $("#fOffering").value) || "Vulnerability assessment and penetration testing (VAPT)",
    industry: "Healthcare",
    regions: [...us],
    region_mode: "rotate",
    regions_per_run: 2,
    sizes: ["11-50", "51-200", "201-1000", "1001+"],
    size_unknown: true,
    min_fit: 4,
    sources: { map: true, wikidata: true, ai: true },
    skip_chains: true,
    skip_gov: true,
    daily_companies: 150,
    max_domains: 150,
    batch_size: 30,
    enrich: true,
    verify_api: true,
    sync_postroom: true,
    max_age_days: 0,
    budget_minutes: 60,
    retry: false,
  };
}

async function loadSettings() {
  try {
    const r = await call("/api/schedule");
    schedState = structuredClone(r.schedule);
    schedPresets = r.presets || schedPresets;
    renderSettings();
  } catch (e) { toast(e.message, true); }
  loadApiKeys();
}

const KEY_PROV_LABEL = {
  hunter: "Hunter",
  getprospect: "GetProspect",
  lusha: "Lusha",
  apollo: "Apollo (company details)",
  quickemailverification: "QuickEmailVerification",
};
let savedApiKeys = [];

async function loadApiKeys() {
  try {
    const r = await call("/api/keys");
    savedApiKeys = Array.isArray(r.keys) ? r.keys : [];
    renderApiKeys();
  } catch (e) { toast(e.message, true); }
}

function renderApiKeys() {
  const box = $("#savedKeysList");
  if (!box) return;
  if (!savedApiKeys.length) {
    fill(box, el("div", { class: "muted small", text: "No extra keys saved in the dashboard yet. GitHub Secrets and local PC key files keep working too." }));
    return;
  }
  const byProv = new Map();
  for (const k of savedApiKeys) {
    if (!byProv.has(k.provider)) byProv.set(k.provider, []);
    byProv.get(k.provider).push(k);
  }
  const groups = [];
  for (const [prov, items] of byProv.entries()) {
    const ready = items.filter((x) => x.enabled).length;
    const rows = items.map((item, idx) => {
      const toggle = el("input", { type: "checkbox" });
      toggle.checked = !!item.enabled;
      toggle.addEventListener("change", async () => {
        toggle.disabled = true;
        try {
          const r = await call(`/api/keys/${encodeURIComponent(item.id)}`, { method: "PATCH", body: { enabled: toggle.checked } });
          savedApiKeys = r.keys || [];
          renderApiKeys();
          toast(`${KEY_PROV_LABEL[prov] || prov} key #${idx + 1} ${toggle.checked ? "enabled" : "disabled"}.`);
        } catch (e) { toggle.checked = !toggle.checked; toast(e.message, true); }
        finally { toggle.disabled = false; }
      });
      const delBtn = el("button", { type: "button", class: "btn danger sm", text: "Remove" });
      delBtn.addEventListener("click", async () => {
        if (!confirm(`Remove ${KEY_PROV_LABEL[prov] || prov} key ${item.hint}?`)) return;
        delBtn.disabled = true;
        try {
          const r = await call(`/api/keys/${encodeURIComponent(item.id)}`, { method: "DELETE" });
          savedApiKeys = r.keys || [];
          renderApiKeys();
          toast("API key removed.");
        } catch (e) { toast(e.message, true); delBtn.disabled = false; }
      });
      return el("div", { class: "key-row" + (item.enabled ? "" : " off") },
        el("div", { class: "key-main" },
          el("span", { class: "chip" + (item.enabled ? " ok" : ""), text: `#${idx + 1}` }),
          el("code", { class: "key-hint", text: item.hint || "••••" }),
          el("span", { text: item.label || "No label" }),
          item.added_at ? el("span", { class: "muted small", text: `Added ${when(item.added_at)}` }) : null),
        el("div", { class: "row gap wrap" },
          el("label", { class: "chk small" }, toggle, item.enabled ? "Active" : "Paused"),
          delBtn));
    });
    groups.push(el("div", { class: "sched-box" },
      el("div", { class: "subh", text: `${KEY_PROV_LABEL[prov] || prov} · ${ready}/${items.length} active` }),
      ...rows));
  }
  fill(box, ...groups);
}

$("#apiKeysForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const raw = $("#keyValue").value.trim();
  if (!raw) return toast("Paste at least one API key.", true);
  const btn = $("#addKeysBtn");
  btn.disabled = true;
  try {
    const r = await call("/api/keys", {
      method: "POST",
      body: { provider: $("#keyProvider").value, label: $("#keyLabel").value.trim(), keys: raw },
    });
    $("#keyValue").value = "";
    $("#keyLabel").value = "";
    savedApiKeys = r.keys || [];
    renderApiKeys();
    const msg = `Saved ${r.added} key(s)${r.skipped ? `, ${r.skipped} duplicate(s) skipped` : ""}. They are used automatically on the next run.`;
    toast(msg);
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; }
});

function readDefaultsForm() {
  return {
    max_domains: +$("#defMaxDomains").value || 150,
    batch_size: +$("#defBatchSize").value || 30,
    budget_minutes: +$("#defBudget").value || 60,
    retry: $("#defRetry").checked,
    enrich: $("#defEnrich").checked,
  };
}

function renderSettings() {
  if (!schedState) return;
  const df = schedState.defaults || {};
  $("#defMaxDomains").value = df.max_domains ?? 150;
  $("#defBatchSize").value = df.batch_size ?? 30;
  $("#defBudget").value = df.budget_minutes ?? 60;
  $("#defRetry").checked = !!df.retry;
  $("#defEnrich").checked = df.enrich !== false;

  const list = $("#schedRuns");
  const runs = schedState.runs || [];
  if (!runs.length) {
    fill(list, el("div", { class: "muted", text: "No scheduled runs yet. Click \"Add scheduled run\" to create one." }));
    return;
  }
  fill(list, ...runs.map((run, idx) => renderRunCard(run, idx)));
}

function renderRunCard(run, idx) {
  const card = el("div", { class: "sched-card" + (run.enabled ? "" : " off") });
  const enBox = el("input", { type: "checkbox" });
  enBox.checked = !!run.enabled;
  enBox.addEventListener("change", () => { run.enabled = enBox.checked; card.classList.toggle("off", !run.enabled); });

  const nameIn = el("input", { type: "text", maxlength: "80", placeholder: "Run name" });
  nameIn.value = run.name || "";
  nameIn.addEventListener("input", () => { run.name = nameIn.value; });

  const modeSel = makeSelect(MODE_OPTS, run.mode, (v) => { run.mode = v; renderSettings(); });
  const runNowBtn = el("button", { type: "button", class: "btn sm", text: "Run now" });
  runNowBtn.addEventListener("click", () => runScheduleNow(run.id, runNowBtn));
  const dupBtn = el("button", { type: "button", class: "btn ghost sm", text: "Duplicate" });
  dupBtn.addEventListener("click", () => {
    const copy = structuredClone(run);
    copy.id = `${run.id.slice(0, 24)}-copy-${Date.now().toString(36).slice(-4)}`;
    copy.name = `${run.name} (copy)`.slice(0, 80);
    delete copy.last_slot; delete copy.last_triggered; delete copy.last_status;
    schedState.runs.splice(idx + 1, 0, copy);
    renderSettings();
  });
  const delBtn = el("button", { type: "button", class: "btn danger sm", text: "Delete" });
  delBtn.addEventListener("click", () => {
    if (schedState.runs.length <= 1 && !confirm("Delete the last scheduled run?")) return;
    schedState.runs.splice(idx, 1);
    renderSettings();
  });

  const head = el("div", { class: "sched-head" },
    el("div", { class: "sched-title" },
      el("label", { class: "chk" }, enBox, "Enabled"),
      nameIn,
      modeSel),
    el("div", { class: "row gap wrap" }, runNowBtn, dupBtn, delBtn));

  const timeSel = makeSelect(TIME_OPTS.map((t) => [t, t]), run.time || "08:00", (v) => { run.time = v; });
  const tzList = TZ_OPTS.includes(run.timezone) ? TZ_OPTS : [run.timezone, ...TZ_OPTS];
  const tzSel = makeSelect(tzList.map((z) => [z, z]), run.timezone || "Asia/Kolkata", (v) => { run.timezone = v; });
  const daySet = new Set(run.days || []);
  const dayBox = el("div", { class: "sched-days" });
  const syncDays = () => { run.days = DAY_OPTS.map(([k]) => k).filter((k) => daySet.has(k)); };
  const rebuildDays = () => {
    fill(dayBox,
      ...DAY_OPTS.map(([k, label]) => {
        const b = el("button", { type: "button", class: "pick" + (daySet.has(k) ? " on" : ""), text: label });
        b.addEventListener("click", () => { daySet.has(k) ? daySet.delete(k) : daySet.add(k); syncDays(); b.classList.toggle("on", daySet.has(k)); });
        return b;
      }),
      el("button", { type: "button", class: "btn ghost sm", text: "Every day" }),
      el("button", { type: "button", class: "btn ghost sm", text: "Weekdays" }));
    dayBox.children[7].addEventListener("click", () => { DAY_OPTS.forEach(([k]) => daySet.add(k)); syncDays(); rebuildDays(); });
    dayBox.children[8].addEventListener("click", () => { daySet.clear(); ["mon", "tue", "wed", "thu", "fri"].forEach((k) => daySet.add(k)); syncDays(); rebuildDays(); });
  };
  rebuildDays();

  const lastTxt = run.last_triggered
    ? `Last triggered ${when(run.last_triggered)}${run.last_status ? " · " + run.last_status : ""}`
    : "Not triggered by schedule yet";
  const timingBox = el("div", { class: "sched-box" },
    el("div", { class: "subh", text: "Schedule time" }),
    el("div", { class: "sched-grid" },
      el("label", {}, "Run time (local to timezone)", timeSel),
      el("label", {}, "Timezone", tzSel),
      el("label", {}, "Last run status", el("div", { class: "muted small", text: lastTxt }))),
    el("div", { class: "row gap wrap" }, el("span", { class: "muted small", text: "Days" }), dayBox));

  const kids = [head, timingBox];

  if (run.mode === "discover_harvest_sync") {
    const sellerIn = el("input", { type: "text", maxlength: "80", placeholder: "Infinitesol" });
    sellerIn.value = run.seller || "";
    sellerIn.addEventListener("input", () => { run.seller = sellerIn.value; });

    const offerIn = el("input", { type: "text", maxlength: "120", placeholder: "What you sell" });
    offerIn.value = run.offering || "";
    offerIn.addEventListener("input", () => { run.offering = offerIn.value; });

    const indIn = el("input", { type: "text", maxlength: "80", list: "industries", placeholder: "Healthcare" });
    indIn.value = run.industry || "";
    indIn.addEventListener("input", () => { run.industry = indIn.value; });

    const rModeSel = makeSelect(REGION_MODE_OPTS, run.region_mode || "pair_us_india", (v) => { run.region_mode = v; });
    const rPerIn = el("input", { type: "number", min: "1", max: "10" });
    rPerIn.value = run.regions_per_run ?? 2;
    rPerIn.addEventListener("input", () => { run.regions_per_run = +rPerIn.value || 1; });

    const regArea = el("textarea", { spellcheck: "false", placeholder: "One city/region per line, e.g.\nNew York City, United States\nBoston, United States" });
    regArea.value = (run.regions || []).join("\n");
    regArea.addEventListener("input", () => { run.regions = regArea.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean); });

    const setPreset = (arr, rMode, count) => {
      run.regions = [...arr];
      regArea.value = arr.join("\n");
      run.region_mode = rMode; rModeSel.value = rMode;
      run.regions_per_run = count; rPerIn.value = count;
    };
    const pUs = el("button", { type: "button", class: "btn ghost sm", text: "Fill US metros (16)" });
    pUs.addEventListener("click", () => setPreset(schedPresets.us, "rotate", 2));
    const pIn = el("button", { type: "button", class: "btn ghost sm", text: "Fill India metros (8)" });
    pIn.addEventListener("click", () => setPreset(schedPresets.india, "rotate", 1));
    const pBoth = el("button", { type: "button", class: "btn ghost sm", text: "Fill US + India (24)" });
    pBoth.addEventListener("click", () => setPreset([...schedPresets.us, ...schedPresets.india], "pair_us_india", 2));

    const sizeSet = new Set(run.sizes || []);
    const sizeBox = el("div", { class: "chips picks" });
    sizePicks(sizeBox, sizeSet, () => { run.sizes = SIZE_BANDS.filter((k) => sizeSet.has(k)); });
    const unkBox = el("input", { type: "checkbox" });
    unkBox.checked = run.size_unknown !== false;
    unkBox.addEventListener("change", () => { run.size_unknown = unkBox.checked; });

    const fitSel = makeSelect([["4", "Fit 4–5 (Recommended)"], ["5", "Fit 5 only"], ["3", "Fit 3–5"], ["1", "Any fit (1–5)"]],
      String(run.min_fit || 4), (v) => { run.min_fit = +v || 4; });

    const sMap = el("input", { type: "checkbox" }); sMap.checked = !run.sources || run.sources.map !== false;
    const sWiki = el("input", { type: "checkbox" }); sWiki.checked = !run.sources || run.sources.wikidata !== false;
    const sAi = el("input", { type: "checkbox" }); sAi.checked = !run.sources || run.sources.ai !== false;
    const syncSrc = () => { run.sources = { map: sMap.checked, wikidata: sWiki.checked, ai: sAi.checked }; };
    [sMap, sWiki, sAi].forEach((b) => b.addEventListener("change", syncSrc));

    const cChains = el("input", { type: "checkbox" }); cChains.checked = run.skip_chains !== false;
    cChains.addEventListener("change", () => { run.skip_chains = cChains.checked; });
    const cGov = el("input", { type: "checkbox" }); cGov.checked = run.skip_gov !== false;
    cGov.addEventListener("change", () => { run.skip_gov = cGov.checked; });

    kids.push(el("div", { class: "sched-box" },
      el("div", { class: "subh", text: "What type of leads to fetch" }),
      el("div", { class: "sched-grid" },
        el("label", {}, "Your company / seller", sellerIn),
        el("label", {}, "What you sell", offerIn),
        el("label", {}, "Target industry", indIn),
        el("label", {}, "Minimum AI fit score", fitSel),
        el("label", {}, "Region selection mode", rModeSel),
        el("label", {}, "Regions searched per run", rPerIn)),
      el("div", { class: "sched-wide" },
        el("div", { class: "row gap wrap" },
          el("span", { class: "muted small", text: "Target regions (one city/country per line)" }),
          pUs, pIn, pBoth),
        regArea),
      el("div", { class: "row gap wrap" },
        el("span", { class: "muted small", text: "Company sizes" }), sizeBox,
        el("label", { class: "chk small" }, unkBox, "Keep unknown sizes")),
      el("div", { class: "controls" },
        el("label", { class: "chk" }, sMap, "OpenStreetMap"),
        el("label", { class: "chk" }, sWiki, "Wikidata"),
        el("label", { class: "chk" }, sAi, "AI suggestions"),
        el("label", { class: "chk" }, cChains, "Skip shop/pharmacy chains"),
        el("label", { class: "chk" }, cGov, "Skip government sites"))));
  }

  const limitInputs = [];
  if (run.mode === "discover_harvest_sync") {
    const dcIn = el("input", { type: "number", min: "1", max: "500" });
    dcIn.value = run.daily_companies ?? 150;
    dcIn.addEventListener("input", () => { run.daily_companies = +dcIn.value || 150; });
    limitInputs.push(el("label", {}, "Max new companies queued", dcIn));
  }
  if (run.mode === "discover_harvest_sync" || run.mode === "harvest_sync") {
    const mdIn = el("input", { type: "number", min: "1", max: "5000" });
    mdIn.value = run.max_domains ?? 150;
    mdIn.addEventListener("input", () => { run.max_domains = +mdIn.value || 150; });
    const bsIn = el("input", { type: "number", min: "5", max: "200" });
    bsIn.value = run.batch_size ?? 30;
    bsIn.addEventListener("input", () => { run.batch_size = +bsIn.value || 30; });
    limitInputs.push(el("label", {}, "Max domains to harvest", mdIn), el("label", {}, "Batch size", bsIn));
  }
  if (run.mode === "verify_pc_sync") {
    const bIn = el("input", { type: "number", min: "5", max: "600" });
    bIn.value = run.budget_minutes ?? 60;
    bIn.addEventListener("input", () => { run.budget_minutes = +bIn.value || 60; });
    limitInputs.push(el("label", {}, "PC time limit (min)", bIn));
  }
  if (run.mode !== "verify_pc_sync") {
    const ageIn = el("input", { type: "number", min: "0", max: "3650" });
    ageIn.value = run.max_age_days ?? 0;
    ageIn.addEventListener("input", () => { run.max_age_days = Math.max(0, +ageIn.value || 0); });
    limitInputs.push(el("label", { title: "0 = sync all valid leads regardless of source date" }, "Sync max lead age (days, 0 = all)", ageIn));
  }

  const stageChecks = [];
  if (run.mode !== "verify_api_sync") {
    const enrChk = el("input", { type: "checkbox" }); enrChk.checked = run.enrich !== false;
    enrChk.addEventListener("change", () => { run.enrich = enrChk.checked; });
    stageChecks.push(el("label", { class: "chk" }, enrChk, "Enrich with free APIs (Apollo, Hunter, GetProspect, Lusha)"));
  }
  if (run.mode === "discover_harvest_sync" || run.mode === "harvest_sync") {
    const vaChk = el("input", { type: "checkbox" }); vaChk.checked = run.verify_api !== false;
    vaChk.addEventListener("change", () => { run.verify_api = vaChk.checked; });
    stageChecks.push(el("label", { class: "chk" }, vaChk, "Check emails with QuickEmailVerification (100/day)"));
  }
  if (run.mode === "verify_pc_sync") {
    const rChk = el("input", { type: "checkbox" }); rChk.checked = !!run.retry;
    rChk.addEventListener("change", () => { run.retry = rChk.checked; });
    stageChecks.push(el("label", { class: "chk" }, rChk, "Re-try inconclusive emails"));
  }
  const syncChk = el("input", { type: "checkbox" }); syncChk.checked = run.sync_postroom !== false;
  syncChk.addEventListener("change", () => { run.sync_postroom = syncChk.checked; });
  stageChecks.push(el("label", { class: "chk" }, syncChk, "Sync verified leads to Postroom CRM"));

  kids.push(el("div", { class: "sched-box" },
    el("div", { class: "subh", text: "Limits & workflow steps" }),
    el("div", { class: "controls" }, ...limitInputs),
    el("div", { class: "controls" }, ...stageChecks)));

  card.replaceChildren(...kids);
  return card;
}

async function saveScheduleSettings(applyToOverview = false) {
  const payload = { defaults: readDefaultsForm(), runs: (schedState && schedState.runs) || [] };
  const r = await call("/api/schedule", { method: "PUT", body: payload });
  schedState = structuredClone(r.schedule);
  if (applyToOverview) { defaultsApplied = false; applyDefaults(); }
  renderSettings();
  return r.schedule;
}

async function runScheduleNow(id, btn) {
  if (busy) return;
  busy = true; btn.disabled = true;
  try {
    await saveScheduleSettings();
    const r = await call("/api/schedule/run", { method: "POST", body: { id } });
    schedState = structuredClone(r.schedule);
    renderSettings();
    toast(r.status || "Scheduled run started.");
    await load();
  } catch (e) { toast(e.message, true); }
  finally { busy = false; btn.disabled = false; }
}

$("#addSchedRunBtn").addEventListener("click", () => {
  if (!schedState) return;
  schedState.runs.push(newBlankRun(schedState.runs.length + 1));
  renderSettings();
});
$("#saveSchedBtn").addEventListener("click", (e) => act(e.currentTarget, () => saveScheduleSettings(true), "Schedule settings saved."));
$("#saveDefsBtn").addEventListener("click", (e) => act(e.currentTarget, () => saveScheduleSettings(true), "Manual run defaults saved."));

// ------------------------------------------------------------------ start
function start() {
  $("#login").classList.add("hidden");
  $("#app").classList.remove("hidden");
  setView();
  load();
  if (location.hash !== "#find") call("/api/finder").then((r) => fillSegments(r.searches)).catch(() => {});
}
hydrateIcons();
fetch("/api/status", { credentials: "same-origin" }).then((r) => (r.status === 401 ? showLogin() : start())).catch(showLogin);
