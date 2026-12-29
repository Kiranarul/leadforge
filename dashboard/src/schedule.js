// Scheduled lead generation & verification configuration and slot matching.

export const US_HEALTH_REGIONS = [
  "New York City, United States", "Boston, United States", "Chicago, United States",
  "Houston, United States", "Los Angeles, United States", "Philadelphia, United States",
  "Atlanta, United States", "Seattle, United States", "San Francisco, United States",
  "Dallas, United States", "Miami, United States", "Washington, D.C., United States",
  "Phoenix, United States", "Denver, United States", "Minneapolis, United States",
  "San Diego, United States",
];

export const IN_HEALTH_REGIONS = [
  "Mumbai, India", "Bengaluru, India", "Hyderabad, India", "Chennai, India",
  "Pune, India", "Delhi, India", "Ahmedabad, India", "Kolkata, India",
];

export const DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"];
export const MODES = ["discover_harvest_sync", "harvest_sync", "verify_api_sync", "verify_pc_sync"];
export const REGION_MODES = ["pair_us_india", "rotate", "all"];
export const VALID_SIZES = ["1-10", "11-50", "51-200", "201-1000", "1001+"];

const clampInt = (v, lo, hi, d) => {
  const n = parseInt(v, 10);
  return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : d;
};
const str = (v, n) => String(v == null ? "" : v).replace(/[\r\n\t]+/g, " ").trim().slice(0, n);

export function validTimeZone(tz) {
  const candidate = str(tz, 60) || "Asia/Kolkata";
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: candidate }).format(0);
    return candidate;
  } catch {
    return "UTC";
  }
}

export function normalizeSlotTime(raw) {
  const m = String(raw || "").trim().match(/^(\d{1,2}):(\d{2})$/);
  if (!m) return "08:00";
  const hh = Math.min(23, Math.max(0, parseInt(m[1], 10)));
  const mm = parseInt(m[2], 10) >= 30 ? "30" : "00";
  return `${String(hh).padStart(2, "0")}:${mm}`;
}

export function defaultRun(overrides = {}) {
  return {
    id: "daily-default",
    name: "Daily US & India Lead Run",
    enabled: true,
    time: "08:00",
    timezone: "Asia/Kolkata",
    days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    mode: "discover_harvest_sync",
    seller: "Infinitesol",
    offering: "Vulnerability assessment and penetration testing (VAPT)",
    industry: "Healthcare",
    regions: [...US_HEALTH_REGIONS, ...IN_HEALTH_REGIONS],
    region_mode: "pair_us_india",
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
    last_slot: null,
    last_triggered: null,
    last_status: "",
    ...overrides,
  };
}

export function defaultSettings() {
  return {
    v: 1,
    defaults: { max_domains: 150, batch_size: 30, budget_minutes: 60, retry: false, enrich: true },
    runs: [defaultRun()],
  };
}

function normalizeRegions(raw) {
  const arr = Array.isArray(raw)
    ? raw
    : String(raw || "").split(/\r?\n|;/).map((s) => s.trim());
  const out = [];
  const seen = new Set();
  for (const item of arr) {
    const clean = str(item, 100);
    const key = clean.toLowerCase();
    if (!clean || seen.has(key)) continue;
    seen.add(key);
    out.push(clean);
    if (out.length >= 100) break;
  }
  return out;
}

function normalizeRun(raw, idx, prevById) {
  const base = defaultRun();
  const idRaw = String((raw && raw.id) || `run-${idx + 1}`).toLowerCase().replace(/[^a-z0-9_-]+/g, "-").slice(0, 40) || `run-${idx + 1}`;
  const prev = prevById.get(idRaw) || {};
  const days = Array.isArray(raw && raw.days) ? raw.days.map((d) => String(d).toLowerCase()).filter((d) => DAYS.includes(d)) : base.days;
  const src = (raw && typeof raw.sources === "object" && raw.sources) || base.sources;
  const sources = { map: src.map !== false, wikidata: src.wikidata !== false, ai: src.ai !== false };
  if (!sources.map && !sources.wikidata && !sources.ai) sources.map = true;
  const regions = normalizeRegions(raw && raw.regions != null ? raw.regions : base.regions);
  const sizes = Array.isArray(raw && raw.sizes) ? raw.sizes.filter((s) => VALID_SIZES.includes(s)) : base.sizes;
  return {
    id: idRaw,
    name: str((raw && raw.name) || `Scheduled run ${idx + 1}`, 80) || `Scheduled run ${idx + 1}`,
    enabled: raw ? raw.enabled !== false : true,
    time: normalizeSlotTime(raw && raw.time),
    timezone: validTimeZone(raw && raw.timezone),
    days: days.length ? [...new Set(days)] : [...DAYS],
    mode: MODES.includes(raw && raw.mode) ? raw.mode : base.mode,
    seller: str((raw && raw.seller) ?? base.seller, 80),
    offering: str((raw && raw.offering) || base.offering, 120) || base.offering,
    industry: str((raw && raw.industry) || base.industry, 80) || base.industry,
    regions: regions.length ? regions : [...US_HEALTH_REGIONS],
    region_mode: REGION_MODES.includes(raw && raw.region_mode) ? raw.region_mode : base.region_mode,
    regions_per_run: clampInt(raw && raw.regions_per_run, 1, 10, base.regions_per_run),
    sizes,
    size_unknown: raw ? raw.size_unknown !== false : true,
    min_fit: clampInt(raw && raw.min_fit, 1, 5, base.min_fit),
    sources,
    skip_chains: raw ? raw.skip_chains !== false : true,
    skip_gov: raw ? raw.skip_gov !== false : true,
    daily_companies: clampInt(raw && raw.daily_companies, 1, 500, base.daily_companies),
    max_domains: clampInt(raw && raw.max_domains, 1, 5000, base.max_domains),
    batch_size: clampInt(raw && raw.batch_size, 5, 200, base.batch_size),
    enrich: raw ? raw.enrich !== false : true,
    verify_api: raw ? raw.verify_api !== false : true,
    sync_postroom: raw ? raw.sync_postroom !== false : true,
    max_age_days: clampInt(raw && raw.max_age_days, 0, 3650, 0),
    budget_minutes: clampInt(raw && raw.budget_minutes, 5, 600, base.budget_minutes),
    retry: !!(raw && raw.retry),
    deferred: !!prev.deferred,
    last_slot: prev.last_slot || null,
    last_triggered: prev.last_triggered || null,
    last_status: prev.last_status || "",
  };
}

export function normalizeSettings(input, existing = null) {
  const base = defaultSettings();
  const prevRuns = Array.isArray(existing && existing.runs) ? existing.runs : [];
  const prevById = new Map(prevRuns.map((r) => [r.id, r]));
  const rawDefaults = (input && input.defaults) || (existing && existing.defaults) || {};
  const defaults = {
    max_domains: clampInt(rawDefaults.max_domains, 1, 5000, base.defaults.max_domains),
    batch_size: clampInt(rawDefaults.batch_size, 5, 200, base.defaults.batch_size),
    budget_minutes: clampInt(rawDefaults.budget_minutes, 5, 600, base.defaults.budget_minutes),
    retry: !!rawDefaults.retry,
    enrich: rawDefaults.enrich !== false,
  };
  const rawRuns = Array.isArray(input && input.runs) ? input.runs.slice(0, 20) : (existing && Array.isArray(existing.runs) ? existing.runs : base.runs);
  const seenIds = new Set();
  const runs = rawRuns.map((r, i) => {
    const nr = normalizeRun(r, i, prevById);
    let unique = nr.id;
    let n = 2;
    while (seenIds.has(unique)) {
      unique = `${nr.id.slice(0, 34)}-${n++}`;
    }
    seenIds.add(unique);
    return { ...nr, id: unique };
  });
  return { v: 1, defaults, runs };
}

export function slotFor(ms, timeZone) {
  const tz = validTimeZone(timeZone);
  const fmt = new Intl.DateTimeFormat("en-US", {
    timeZone: tz,
    weekday: "short",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  const parts = {};
  for (const p of fmt.formatToParts(new Date(ms))) {
    if (p.type !== "literal") parts[p.type] = p.value;
  }
  const hh = parts.hour === "24" ? "00" : parts.hour.padStart(2, "0");
  const mm = parseInt(parts.minute, 10) >= 30 ? "30" : "00";
  const time = `${hh}:${mm}`;
  const date = `${parts.year}-${parts.month}-${parts.day}`;
  const day = String(parts.weekday || "").slice(0, 3).toLowerCase();
  return { date, day, time, tz, key: `${date} ${time} ${tz}` };
}

export function isRunDue(run, ms) {
  const slot = slotFor(ms, run.timezone);
  const due = !!(run.enabled && Array.isArray(run.days) && run.days.includes(slot.day) && run.time === slot.time && run.last_slot !== slot.key);
  return { due, slot };
}

// What the 30-minute timer does with a run: "run", "defer" (the PC is writing the same files; try
// again at the next tick) or null. A deferred run starts late instead of being skipped for the day.
export function nextAction(run, ms, pcBusy) {
  const { due, slot } = isRunDue(run, ms);
  if (!due && !(run.enabled && run.deferred)) return { action: null, slot };
  return { action: pcBusy && run.mode !== "verify_pc_sync" ? "defer" : "run", slot };
}

export function automationProfile(settings, scheduleId = "") {
  const norm = normalizeSettings(settings, settings);
  const target = (scheduleId || "").trim().toLowerCase();
  let run = target ? norm.runs.find((r) => r.id.toLowerCase() === target) : null;
  if (!run) run = norm.runs.find((r) => r.enabled && r.mode === "discover_harvest_sync") || norm.runs[0] || defaultRun();
  return {
    id: run.id,
    name: run.name,
    mode: run.mode,
    seller: run.seller,
    offering: run.offering,
    industry: run.industry,
    regions: run.regions,
    region_mode: run.region_mode,
    regions_per_run: run.regions_per_run,
    sizes: run.sizes,
    size_unknown: run.size_unknown,
    min_fit: run.min_fit,
    sources: run.sources,
    skip_chains: run.skip_chains,
    skip_gov: run.skip_gov,
    daily_companies: run.daily_companies,
    sync_postroom: run.sync_postroom,
    max_age_days: run.max_age_days,
  };
}

export async function dispatchRun(run, env, deps) {
  const { gh, wfPath, syncRunner, enqueueJob, activeJob, addEvent } = deps;
  if (run.mode === "verify_pc_sync") {
    if (await activeJob(env)) return "Skipped: PC agent is already busy";
    const id = await enqueueJob(env, "verify", {
      budget_minutes: run.budget_minutes, retry: run.retry, enrich: run.enrich, sync_postroom: run.sync_postroom,
    });
    return `Queued PC email check #${id}`;
  }
  await syncRunner(env);
  if (run.mode === "verify_api_sync") {
    await gh(env.GH_RUN_TOKEN, `/repos/${env.RUN_REPO}/actions/workflows/verify.yml/dispatches`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        ref: env.RUN_BRANCH,
        inputs: { sync_postroom: String(run.sync_postroom !== false), max_age_days: run.max_age_days ? String(run.max_age_days) : "" },
      }),
    });
    await addEvent(env, `Scheduled run "${run.name}" started cloud email check`);
    return "Started cloud email check";
  }
  const discover = run.mode === "discover_harvest_sync";
  await gh(env.GH_RUN_TOKEN, `${wfPath(env)}/dispatches`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      ref: env.RUN_BRANCH,
      inputs: {
        autopilot: "true",
        discover: String(discover),
        schedule_id: String(run.id),
        max_domains: String(run.max_domains || 150),
        batch_size: String(run.batch_size || 30),
        enrich: String(run.enrich !== false),
        verify_api: String(run.verify_api !== false),
        sync_postroom: String(run.sync_postroom !== false),
        max_age_days: run.max_age_days ? String(run.max_age_days) : "",
      },
    }),
  });
  await addEvent(env, `Scheduled run "${run.name}" started`);
  return discover ? "Started discover + harvest" : "Started harvest";
}
