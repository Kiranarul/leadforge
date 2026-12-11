"use strict";
// LeadForge dashboard UI. All data is rendered with textContent (lead data comes from the web).

const $ = (s) => document.querySelector(s);
const FILES = [["valid.csv", "Valid"], ["new-leads.csv", "New this run"], ["catchall.csv", "Catch-all"], ["people.csv", "All people"], ["review.csv", "Review"]];
const SHOW_COLS = ["email", "first", "last", "title", "company", "domain", "status", "confidence", "verified_at", "phone", "linkedin"];
const MAX_PARALLEL = 10;
let S = null, timer = null, leadsFile = "valid.csv", leadsSha = null, domainsLoaded = false, busy = false;

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v; else if (k === "text") e.textContent = v; else if (v != null) e.setAttribute(k, v);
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
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const when = (ts) => {
  if (!ts) return "";
  const d = Math.floor(Date.now() / 1000) - ts;
  if (d < 60) return "just now";
  if (d < 3600) return `${Math.round(d / 60)} min ago`;
  if (d < 86400) return `${Math.round(d / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString();
};
const etaText = (eta) => (eta == null ? "" : `about ${fmtDur(eta)} left · done around ${clock(Math.floor(Date.now() / 1000) + eta)}`);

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

function opts() {
  return {
    max_domains: +$("#maxDomains").value || 300, batch_size: +$("#batchSize").value || 40,
    budget_minutes: +$("#budget").value || 60, retry: $("#retry").checked,
  };
}

function harvestPlan(n, bs, L) {
  const batches = Math.max(1, Math.ceil(n / bs)), per = Math.ceil(n / batches);
  const batchDur = Math.min(L.job_setup + per * L.harvest_spd, 5400);
  return { n, batches, total_s: L.job_test + L.job_prepare + Math.ceil(batches / MAX_PARALLEL) * batchDur + L.job_publish };
}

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
    $("#login").classList.add("hidden");
    start();
  } catch (e) { $("#loginErr").textContent = e.message; }
});
$("#logoutBtn").addEventListener("click", async () => { await call("/api/logout", { method: "POST" }).catch(() => {}); showLogin(); });

// ------------------------------------------------------------------ actions
async function act(btn, fn, okMsg) {
  if (busy) return;
  busy = true; btn.disabled = true;
  try { await fn(); if (okMsg) toast(okMsg); await load(); }
  catch (e) { toast(e.message, true); }
  finally { busy = false; btn.disabled = false; }
}
function toast(msg, bad = false) {
  const b = $("#banner");
  b.textContent = msg;
  b.style.borderColor = bad ? "var(--bad)" : "var(--ok)";
  b.style.color = bad ? "var(--bad)" : "var(--ok)";
  b.classList.remove("hidden");
  clearTimeout(toast.t);
  toast.t = setTimeout(() => renderBanner(), 7000);
}

$("#flowBtn").addEventListener("click", (e) => act(e.target, () => call("/api/flow", { method: "POST", body: opts() }), "Full flow started: harvest first, then the email check on this PC."));
$("#flowCancelBtn").addEventListener("click", (e) => confirm("Cancel the full flow?") && act(e.target, () => call("/api/flow/cancel", { method: "POST" }), "Flow cancelled."));
$("#harvestBtn").addEventListener("click", (e) => act(e.target, () => call("/api/harvest", { method: "POST", body: opts() }), "Harvest started on GitHub."));
$("#harvestCancelBtn").addEventListener("click", (e) => confirm("Cancel the GitHub run?") && act(e.target, () => call("/api/harvest/cancel", { method: "POST" }), "Cancel requested."));
$("#verifyBtn").addEventListener("click", (e) => act(e.target, () => call("/api/verify", { method: "POST", body: opts() }), "Email check queued for this PC."));
$("#verifyCancelBtn").addEventListener("click", (e) => act(e.target, () => call("/api/verify/cancel", { method: "POST" }), "Cancel requested."));
$("#selftestBtn").addEventListener("click", (e) => act(e.target, () => call("/api/selftest", { method: "POST" }), "Port 25 test queued for this PC."));
$("#refreshBtn").addEventListener("click", (e) => act(e.target, () => call("/api/refresh", { method: "POST" })));
$("#saveDomainsBtn").addEventListener("click", (e) => act(e.target, async () => {
  const r = await call("/api/domains", { method: "PUT", body: { text: $("#domainsText").value, sha: $("#domainsText").dataset.sha || null } });
  $("#domainsMsg").textContent = `Saved ${r.domains} domain(s)${r.invalid ? `, ${r.invalid} line(s) ignored (not a domain)` : ""}.`;
  await loadDomains(true);
}));
["#maxDomains", "#batchSize", "#budget", "#retry"].forEach((s) => $(s).addEventListener("input", () => S && renderPipeline()));
$("#search").addEventListener("input", () => { clearTimeout($("#search").t); $("#search").t = setTimeout(() => loadLeads(true), 350); });
$("#downloadBtn").addEventListener("click", () => { window.location.href = `/api/download?file=${encodeURIComponent(leadsFile)}`; });

// ------------------------------------------------------------------ loading
async function load() {
  clearTimeout(timer);
  try {
    S = await call("/api/status");
    $("#app").classList.remove("hidden");
    render();
    if (!domainsLoaded) loadDomains();
    if (S.data && S.data.sha !== leadsSha) loadLeads();
  } catch (e) {
    if (!$("#app").classList.contains("hidden")) toast(e.message, true);
  }
  const active = S && ((S.harvest && S.harvest.active) || (S.verify.job && ["queued", "running"].includes(S.verify.job.status)) ||
    (S.flow && ["harvesting", "verifying"].includes(S.flow.stage)));
  if (!$("#app").classList.contains("hidden")) timer = setTimeout(load, active ? 5000 : 20000);
}
async function loadDomains(force = false) {
  if (domainsLoaded && !force) return;
  const d = await call("/api/domains");
  $("#domainsText").value = d.text;
  $("#domainsText").dataset.sha = d.sha || "";
  domainsLoaded = true;
}
async function loadLeads(force = false) {
  if (!S || !S.data) return;
  const q = $("#search").value.trim();
  try {
    const r = await call(`/api/leads?file=${encodeURIComponent(leadsFile)}&limit=300&q=${encodeURIComponent(q)}`);
    leadsSha = S.data.sha;
    renderLeads(r);
  } catch (e) { $("#leadsMeta").textContent = e.message; }
}

// ------------------------------------------------------------------ render
function render() {
  renderBanner();
  const a = S.verify.agent;
  const pill = $("#agentPill");
  pill.textContent = a.online ? `PC agent online${a.host ? " · " + a.host : ""}` : `PC agent offline${a.last_seen ? " · seen " + when(a.last_seen) : ""}`;
  pill.className = "pill " + (a.online ? "on" : "off");
  $("#updated").textContent = "updated " + clock(S.now);
  renderPipeline(); renderDomains(); renderHarvest(); renderVerify(); renderEvents(); renderCounts();
}

function renderBanner() {
  if (!S) return;
  const msgs = [];
  const c = S.config;
  if (!c.data_token) msgs.push("GitHub access to the private data repo is not set up yet (GH_DATA_TOKEN).");
  if (!c.run_token) msgs.push("GitHub access to the harvest repo is not set up yet (GH_RUN_TOKEN).");
  if (!c.agent_token) msgs.push("The PC agent token is not set up yet (AGENT_TOKEN).");
  for (const [k, v] of Object.entries(S.errors || {})) msgs.push(`${k}: ${v}`);
  const b = $("#banner");
  b.style.borderColor = ""; b.style.color = "";
  b.textContent = msgs.join("\n");
  b.classList.toggle("hidden", !msgs.length);
}

function setStep(id, cls, status, detail, pct) {
  const s = $(id);
  s.className = "step " + (cls || "");
  s.querySelector(".step-s").textContent = status;
  s.querySelector(".step-d").textContent = detail || "";
  const bar = s.querySelector(".bar i");
  if (bar) { bar.parentElement.classList.toggle("hidden", pct == null); bar.style.width = `${Math.round((pct || 0) * 100)}%`; }
}

function renderPipeline() {
  const d = S.data, L = S.learn, o = opts();
  const h = S.harvest || {}, act = h.active, v = S.verify, job = v.job, f = S.flow;
  // 1 domains
  if (d) setStep("#st-domains", d.pending_domains ? "ok" : "warn", `${d.domains} domains · ${d.pending_domains} new`,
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
  if (d) setStep("#st-leads", d.files["valid.csv"] ? "ok" : "", `${d.files["valid.csv"]} valid · ${d.files["new-leads.csv"]} new`,
    `${d.files["catchall.csv"]} catch-all · ${d.people_status.unverified || 0} unverified`);

  // flow
  const running = f && ["harvesting", "verifying"].includes(f.stage);
  $("#flowCancelBtn").classList.toggle("hidden", !running);
  $("#flowBtn").disabled = !!running || !!act || !!jobActive || !n;
  $("#flowBtn").title = !n ? "No new domains to harvest" : "";
  if (running) {
    $("#flowState").textContent = `Full flow #${f.id}: ${f.stage === "harvesting" ? "harvesting on GitHub" : "checking emails on this PC"} · ${etaText(f.eta_s)}`;
  } else if (f) {
    $("#flowState").textContent = `Last full flow #${f.id}: ${f.stage}${f.message ? " · " + f.message : ""} · ${when(f.finished || f.updated)}`;
  } else $("#flowState").textContent = "";
  const vEst = Math.min(30 + ((d ? d.to_verify_domains : 0) + n * 0.7) * L.verify_spd, o.budget_minutes * 60 + 60);
  $("#flowEst").textContent = running ? "" : plan ? `Estimated total: about ${fmtDur(plan.total_s + vEst)} (harvest ${fmtDur(plan.total_s)} + email check ${fmtDur(vEst)})` : "";
}

function stat(v, label) { return el("div", { class: "stat" }, el("b", { text: v ?? "—" }), el("span", { text: label })); }

function renderDomains() {
  const d = S.data;
  if (!d) return fill($("#domainStats"));
  fill($("#domainStats"), stat(d.domains, "in list"), stat(d.domains - d.pending_domains, "already harvested"), stat(d.pending_domains, "new"),
    d.invalid_lines ? stat(d.invalid_lines, "lines ignored") : null);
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
      : "Nothing new to harvest. Add domains on the left." }));
  }
  fill($("#runs"), ...(h.runs || []).map((r) => el("li", {},
    el("a", { href: r.url, target: "_blank", rel: "noopener", text: `#${r.number}` }),
    el("span", { class: r.conclusion === "success" ? "s-valid" : r.status !== "completed" ? "" : "s-invalid", text: r.status === "completed" ? r.conclusion : r.status }),
    el("span", { class: "muted", text: `${when(r.created)} · ${fmtDur((r.status === "completed" ? r.updated : S.now) - r.started)}` }))));
  if (!(h.runs || []).length) fill($("#runs"), el("li", { class: "muted", text: "No runs yet." }));
}

function renderVerify() {
  const v = S.verify, job = v.job;
  const active = job && ["queued", "running"].includes(job.status);
  $("#verifyCancelBtn").classList.toggle("hidden", !active);
  $("#verifyBtn").disabled = !!active || !!(S.harvest && S.harvest.active);
  $("#selftestBtn").disabled = !!active;
  const parts = [];
  if (!v.agent.online) parts.push(el("div", { class: "banner", text: "The PC agent is offline. On the PC, double-click start-agent.cmd in the leadforge folder and leave its window open." }));
  if (job) {
    const p = job.progress || {};
    parts.push(el("div", { class: "big-line", text: `${job.kind === "verify" ? "Email check" : "Port 25 test"} #${job.id}: ${job.status}${job.cancel && active ? " (cancelling)" : ""}` }));
    if (active) parts.push(el("div", { class: "muted", text: `${p.phase || ""}${p.total != null ? ` · ${p.done}/${p.total} domains (${p.rows ?? "?"} emails)` : ""} · ${etaText(v.eta_s)}` }));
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
}

function renderCounts() {
  const d = S.data;
  fill($("#tabs"), ...FILES.map(([f, label]) => {
    const b = el("button", { class: f === leadsFile ? "active" : "", text: `${label}${d ? " (" + d.files[f] + ")" : ""}` });
    b.addEventListener("click", () => { leadsFile = f; renderCounts(); loadLeads(true); });
    return b;
  }));
  if (!d) return fill($("#leadCounts"));
  const st = d.people_status;
  fill($("#leadCounts"), stat(d.files["valid.csv"], "valid emails"), stat(d.files["catchall.csv"], "catch-all"),
    stat(st.unverified || 0, "unverified"), stat(d.tried_inconclusive, "tried, inconclusive"), stat(st.role || 0, "role addresses"),
    stat(st.name_only || 0, "names, no email"), stat(d.files["review.csv"], "for review"));
}

function renderLeads(r) {
  const idx = SHOW_COLS.map((c) => r.header.indexOf(c)).filter((i) => i >= 0);
  const cols = idx.length ? idx : r.header.map((_, i) => i);
  const thead = el("thead", {}, el("tr", {}, ...cols.map((i) => el("th", { text: r.header[i] }))));
  const si = r.header.indexOf("status");
  const tbody = el("tbody", {}, ...r.rows.map((row) => el("tr", {}, ...cols.map((i) =>
    el("td", { class: i === si ? "s-" + row[i] : "", title: row[i] || "", text: row[i] || "" })))));
  fill($("#leadsTable"), thead, tbody);
  $("#leadsMeta").textContent = r.total ? `Showing ${r.rows.length} of ${r.matched}${r.matched !== r.total ? ` matches (${r.total} rows)` : " rows"}. Download for the full file.` : "No rows in this file yet.";
}

function start() { $("#login").classList.add("hidden"); load(); }
fetch("/api/status", { credentials: "same-origin" }).then((r) => (r.status === 401 ? showLogin() : start())).catch(showLogin);
