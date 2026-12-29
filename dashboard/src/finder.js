// Company finder: describe who you sell to (industry + region), get real company domains.
// Sources: OpenStreetMap (Overpass), Wikidata, and Workers AI suggestions. Every domain is
// deduped against the existing domain list and harvested domains, and must have a mail server.
// The browser drives the steps one call at a time, so each request stays small (CPU + subrequests).

import { remember } from "./usage.js";
const UA = "LeadForge-dashboard/1.0 (company research tool)";
const AI_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast";
// Public Overpass servers, tried in order. overpass-api.de refuses connections from Cloudflare
// (521/522 after ~20 s each), so the VK mirror goes first. A server that fails is skipped for
// a while (OVERPASS_REST_S) so one dead mirror does not add its timeout to every search.
const OVERPASS = [
  "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
  "https://overpass-api.de/api/interpreter",
  "https://overpass.kumi.systems/api/interpreter",
  "https://overpass.private.coffee/api/interpreter",
];
const OVERPASS_TIMEOUT_MS = 45000;
const OVERPASS_REST_S = 30 * 60;  // unreachable or broken server
const OVERPASS_BUSY_S = 2 * 60;   // "too busy" answer: back off briefly
const CHECK_CHUNK = 40;           // DoH lookups per request (free plan: 50 subrequests)
const SCORE_CHUNK = 40;
const MAX_PER_SOURCE = 400;
const OSM_KEYS = new Set(["amenity", "office", "healthcare", "shop", "craft", "tourism", "industrial", "man_made", "leisure"]);

// Platforms and shared hosts: a website there is not the company's own domain.
const BLOCKED = new Set([
  "facebook.com", "instagram.com", "twitter.com", "x.com", "linkedin.com", "youtube.com", "tiktok.com", "google.com",
  "goo.gl", "g.page", "yelp.com", "wix.com", "wixsite.com", "squarespace.com", "weebly.com", "wordpress.com", "blogspot.com",
  "godaddysites.com", "business.site", "linktr.ee", "tripadvisor.com", "zocdoc.com", "healthgrades.com", "opentable.com",
  "booking.com", "yellowpages.com", "mapquest.com", "apple.com", "bit.ly", "tinyurl.com", "github.io", "netlify.app",
  "vercel.app", "webflow.io", "carrd.co", "jimdosite.com", "site123.me", "wikipedia.org", "wikidata.org", "nyc.gov",
]);
const TWO_LEVEL = new Set(["co.uk", "org.uk", "ac.uk", "gov.uk", "ltd.uk", "plc.uk", "nhs.uk", "com.au", "net.au", "org.au", "edu.au",
  "gov.au", "co.in", "net.in", "org.in", "ac.in", "gov.in", "edu.in", "firm.in", "co.nz", "org.nz", "com.br", "com.sg", "com.my",
  "co.jp", "co.za", "com.mx", "com.ar", "com.tr", "com.cn", "com.hk", "co.kr", "com.ph", "com.pk", "co.id", "com.ng", "co.ke",
  "com.sa", "com.eg", "co.il", "com.vn", "com.tw", "ny.us", "ca.us", "tx.us"]);

const PRESETS = [
  { re: /health|medic|hospital|clinic|dent|physician|doctor|patient|nursing/i, label: "Healthcare",
    osm: [["amenity", "hospital"], ["amenity", "clinic"], ["amenity", "doctors"], ["amenity", "dentist"], ["healthcare", "*"]],
    wd: ["hospital", "health care", "medical clinic"] },
  { re: /bank|financ|fintech|insur|credit|lend|invest|wealth|accounting/i, label: "Financial services",
    osm: [["amenity", "bank"], ["office", "financial"], ["office", "insurance"], ["office", "accountant"], ["office", "financial_advisor"], ["office", "tax_advisor"]],
    wd: ["bank", "financial services", "insurance company"] },
  { re: /\blaw\b|legal|attorney|solicitor/i, label: "Legal", osm: [["office", "lawyer"], ["office", "notary"]], wd: ["law firm"] },
  { re: /school|educat|universit|college|academ/i, label: "Education",
    osm: [["amenity", "school"], ["amenity", "college"], ["amenity", "university"]], wd: ["university", "school", "college"] },
  { re: /software|saas|\bit\b|information tech|cyber|cloud|tech/i, label: "Technology",
    osm: [["office", "it"], ["office", "company"], ["office", "telecommunication"]], wd: ["software company", "technology company", "information technology"] },
  { re: /hotel|hospitality|travel|touris|restaurant/i, label: "Hospitality",
    osm: [["tourism", "hotel"], ["office", "travel_agent"]], wd: ["hotel", "hospitality industry"] },
  { re: /real estate|property|realty/i, label: "Real estate",
    osm: [["office", "estate_agent"], ["office", "property_management"]], wd: ["real estate company"] },
  { re: /manufactur|factory|industrial|engineering/i, label: "Manufacturing",
    osm: [["man_made", "works"], ["office", "engineer"], ["industrial", "factory"]], wd: ["manufacturer", "manufacturing"] },
  { re: /retail|e-?commerce|store|shop/i, label: "Retail",
    osm: [["shop", "department_store"], ["shop", "electronics"], ["shop", "furniture"]], wd: ["retailer", "retail"] },
  { re: /logistic|shipping|transport|freight|warehous/i, label: "Logistics",
    osm: [["office", "logistics"], ["office", "moving_company"]], wd: ["logistics", "transport company"] },
  { re: /non.?profit|\bngo\b|charit|foundation/i, label: "Nonprofit",
    osm: [["office", "ngo"], ["office", "association"], ["office", "foundation"], ["office", "charity"]], wd: ["nonprofit organization", "foundation"] },
  { re: /pharma|biotech|life science|laborator/i, label: "Pharma & biotech",
    osm: [["office", "research"], ["healthcare", "laboratory"]], wd: ["pharmaceutical company", "biotechnology company"] },
  { re: /media|marketing|advertis|agency|publish/i, label: "Media & marketing",
    osm: [["office", "advertising_agency"], ["office", "newspaper"]], wd: ["advertising agency", "media company"] },
  { re: /energy|utility|oil|gas|power|solar/i, label: "Energy",
    osm: [["office", "energy_supplier"]], wd: ["energy company", "electric utility"] },
  { re: /construct|architect|builder/i, label: "Construction",
    osm: [["office", "architect"], ["craft", "builder"], ["office", "construction_company"]], wd: ["construction company", "architecture firm"] },
];

let H;   // helpers from index.js
const now = () => Math.floor(Date.now() / 1000);
const str = (v, n) => String(v == null ? "" : v).replace(/[\r\n\t]+/g, " ").trim().slice(0, n);
const oneLine = (v, n) => str(v, n).replace(/[#]/g, "");

export function registrable(host) {
  host = String(host || "").toLowerCase().replace(/\.+$/, "");
  if (host.startsWith("www.")) host = host.slice(4);
  const p = host.split(".");
  if (p.length <= 2) return host;
  return TWO_LEVEL.has(p.slice(-2).join(".")) ? p.slice(-3).join(".") : p.slice(-2).join(".");
}
export function domainFromUrl(raw) {
  let s = String(raw || "").trim().split(/[\s;,]+/)[0];
  if (!s) return null;
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = "http://" + s;
  let host;
  try { host = new URL(s).hostname; } catch { return null; }
  const d = H.normDomain(registrable(host));
  return d && !/^\d+\.\d+\.\d+\.\d+$/.test(d) ? d : null;
}
const isGov = (d) => /\.(gov|mil)(\.[a-z]{2})?$|\.gov\.[a-z]{2,3}$|\.gc\.ca$|\.gouv\.fr$/.test(d);
const isBlocked = (d) => BLOCKED.has(d) || [...BLOCKED].some((b) => d.endsWith("." + b));

// ---------------------------------------------------------------- AI
// Reads the JSON object in a model answer. If the answer was cut off mid-list, keeps the complete items.
function parseLoose(t) {
  const i = t.indexOf("{");
  if (i < 0) return null;
  const s = t.slice(i);
  let k = s.lastIndexOf("}");
  for (let tries = 0; k > 0 && tries < 80; tries++, k = s.lastIndexOf("}", k - 1)) {
    for (const tail of ["", "]}", "}"]) { try { return JSON.parse(s.slice(0, k + 1) + tail); } catch { /* try a shorter cut */ } }
  }
  return null;
}
async function aiJSON(env, system, user, schema, maxTokens = 1500) {
  if (!env.AI) throw new H.HttpError(503, "Workers AI is not connected.");
  let r;
  try {
    r = await env.AI.run(AI_MODEL, {
      messages: [{ role: "system", content: system }, { role: "user", content: user }],
      ...(schema ? { response_format: { type: "json_schema", json_schema: schema } } : {}), max_tokens: maxTokens, temperature: 0.2,
    });
  } catch (e) {
    const m = String((e && e.message) || e);
    throw new H.HttpError(502, /4006|neurons|allocation|quota/i.test(m) ? "Today's free AI allowance is used up. Try again tomorrow." : `AI error: ${m.slice(0, 160)}`);
  }
  // JSON mode returns empty lists for array answers, so list prompts pass schema = null and get parsed from text.
  let out = r && (r.response != null ? r.response : r.choices && r.choices[0] && r.choices[0].message && r.choices[0].message.content);
  if (typeof out === "string") {
    const raw = out;
    out = parseLoose(raw);
    if (!out) console.log("ai unreadable", raw.length, raw.slice(0, 200), "...", raw.slice(-200));
  }
  if (!out || typeof out !== "object") throw new H.HttpError(502, "The AI returned an answer that could not be read.");
  return out;
}

const PLAN_SCHEMA = {
  type: "object",
  properties: {
    industry_label: { type: "string" },
    pitch: { type: "string" },
    target_titles: { type: "array", items: { type: "string" } },
    osm_tags: { type: "array", items: { type: "object", properties: { key: { type: "string" }, value: { type: "string" } }, required: ["key", "value"] } },
    wikidata_terms: { type: "array", items: { type: "string" } },
  },
  required: ["industry_label", "pitch", "target_titles", "osm_tags", "wikidata_terms"],
};

async function aiPlan(env, p) {
  const sys = "You plan B2B prospect searches. Answer only with JSON that matches the schema. Be concrete and conservative.";
  const user = `Seller: ${p.seller || "a vendor"}. They sell: ${p.offering}.
Target industry: ${p.industry}. Target region: ${p.region}.
Return:
- industry_label: short normal name of the target industry.
- pitch: one sentence on why organizations in this industry need "${p.offering}".
- target_titles: 4 to 8 job titles of the people who usually buy "${p.offering}" in this industry.
- osm_tags: 3 to 8 OpenStreetMap tags (key and value) that mark organizations of this industry. Allowed keys: amenity, office, healthcare, shop, craft, tourism, industrial, man_made. Use value "*" to mean any value of that key.
- wikidata_terms: 2 to 4 short English names of the organization type or industry as Wikidata labels them (for example "hospital", "bank", "law firm").`;
  return aiJSON(env, sys, user, PLAN_SCHEMA, 900);
}

// ---------------------------------------------------------------- region
const COUNTRY_ALIAS = { usa: "united states", us: "united states", "u.s.": "united states", "u.s.a.": "united states", america: "united states",
  uk: "united kingdom", "u.k.": "united kingdom", britain: "united kingdom", "great britain": "united kingdom", england: "united kingdom",
  uae: "united arab emirates", ksa: "saudi arabia" };
const REGION_ALIAS = { nyc: "New York City, USA", la: "Los Angeles, USA", sf: "San Francisco, USA", dc: "Washington, D.C., USA", blr: "Bengaluru, India" };
// Areas a person means by "region". Anything else (parks, shops, buildings) is ignored.
const PLACE_RANK = { city: 3, town: 3, municipality: 3, state: 2, province: 2, region: 2, country: 2, county: 2, borough: 2, state_district: 2,
  district: 1, city_district: 1, suburb: 1, village: 1, locality: 1, island: 1 };
function pickRegion(q, cands) {
  const parts = q.split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
  const first = (parts[0] || q.toLowerCase()).replace(/\b(city|metro|area|greater)\b/g, "").trim();
  const hints = parts.slice(1).flatMap((h) => [h, COUNTRY_ALIAS[h] || h]);
  let best = null; let bestScore = -Infinity;
  cands.forEach((c, i) => {
    const rank = PLACE_RANK[c.kind];
    if (!rank) return;
    const name = String(c.name || "").toLowerCase();
    let sc = rank * 0.03 - i * 0.1 + (c.osm_type === "node" ? 0 : 0.5);   // geocoder order decides ties; prefer real areas over points
    if (name && first && name === first) sc += 5; else if (name && first && first.startsWith(name)) sc += 3;
    if (hints.length && [c.country, c.state].some((x) => x && hints.includes(String(x).toLowerCase()))) sc += 3;
    if (sc > bestScore) { bestScore = sc; best = c; }
  });
  return best;
}
async function nominatimCands(q) {
  try {
    const r = await fetch(`https://nominatim.openstreetmap.org/search?format=jsonv2&limit=6&extratags=1&addressdetails=1&accept-language=en&q=${encodeURIComponent(q)}`,
      { headers: { "user-agent": UA, accept: "application/json" } });
    if (!r.ok) { console.log("nominatim", r.status); return []; }
    return (await r.json()).map((x) => ({ name: x.name, display: x.display_name, osm_type: x.osm_type, osm_id: x.osm_id, kind: x.addresstype,
      wikidata: (x.extratags || {}).wikidata || null, bbox: x.boundingbox.map(Number),   // [s, n, w, e]
      country: (x.address || {}).country, state: (x.address || {}).state }));
  } catch (e) { console.log("nominatim error", e.message); return []; }
}
async function photonCands(q) {
  const layers = "&layer=city&layer=state&layer=country&layer=county&layer=district&layer=locality";
  try {
    const r = await fetch(`https://photon.komoot.io/api/?limit=6&lang=en${layers}&q=${encodeURIComponent(q)}`, { headers: { "user-agent": UA } });
    if (!r.ok) return [];
    return ((await r.json()).features || []).filter((f) => ["place", "boundary"].includes((f.properties || {}).osm_key)).map((f) => {
      const pr = f.properties; const e = pr.extent;   // [w, n, e, s]
      const [lon, lat] = f.geometry.coordinates;
      return { name: pr.name, display: [pr.name, pr.state !== pr.name ? pr.state : null, pr.country !== pr.name ? pr.country : null].filter(Boolean).join(", "),
        osm_type: { R: "relation", W: "way", N: "node" }[pr.osm_type] || "node", osm_id: pr.osm_id, kind: pr.type, wikidata: null,
        bbox: e ? [e[3], e[1], e[0], e[2]] : [lat - 0.2, lat + 0.2, lon - 0.25, lon + 0.25], country: pr.country, state: pr.state };
    });
  } catch { return []; }
}
async function geocode(env, q) {
  const key = "geo3:" + q.toLowerCase().replace(/\s+/g, " ").trim();
  const cached = await H.kvGet(env, key);
  if (cached) return cached;
  q = REGION_ALIAS[q.trim().toLowerCase()] || q;
  const first = q.split(",")[0].trim();
  let g = pickRegion(q, await nominatimCands(q));
  if (!g) g = pickRegion(q, [...await photonCands(q), ...(first !== q.trim() ? await photonCands(first) : [])]);
  if (!g) throw new H.HttpError(400, `Couldn't find the region "${q}". Try a city, state or country, like "New York City, USA".`);
  delete g.country; delete g.state;
  if (!g.wikidata && g.osm_type === "relation") {
    try {
      const r = await fetch("https://query.wikidata.org/sparql", { method: "POST",
        body: "query=" + encodeURIComponent(`SELECT ?i WHERE { ?i wdt:P402 "${Number(g.osm_id)}" } LIMIT 1`),
        headers: { "user-agent": UA, accept: "application/sparql-results+json", "content-type": "application/x-www-form-urlencoded" } });
      const b = r.ok ? (await r.json()).results.bindings[0] : null;
      if (b) g.wikidata = b.i.value.split("/").pop();
    } catch { /* fall back to a name search */ }
  }
  if (!g.wikidata) {
    try {
      const r = await fetch(`https://www.wikidata.org/w/api.php?action=wbsearchentities&format=json&language=en&type=item&limit=1&search=${encodeURIComponent(g.name)}`, { headers: { "user-agent": UA } });
      g.wikidata = r.ok ? (((await r.json()).search || [])[0] || {}).id || null : null;
    } catch { /* no wikidata */ }
  }
  await H.kvPut(env, key, g);
  return g;
}

// ---------------------------------------------------------------- team size
// Bands by total employees. Exact counts come from Wikidata when known; otherwise the AI estimates a band.
export const SIZE_BANDS = ["1-10", "11-50", "51-200", "201-1000", "1001+"];
export const SIZE_TEXT = { "1-10": "1–10", "11-50": "11–50", "51-200": "51–200", "201-1000": "201–1,000", "1001+": "1,000+" };
export function bandOf(n) {
  n = Number(n);
  if (!Number.isFinite(n) || n <= 0) return null;
  return n <= 10 ? "1-10" : n <= 50 ? "11-50" : n <= 200 ? "51-200" : n <= 1000 ? "201-1000" : "1001+";
}
function normBand(v) {
  const t = String(v || "").toLowerCase().replace(/[\s,–—]/g, "").replace(/to/g, "-");
  if (SIZE_BANDS.includes(t)) return t;
  if (/^(1000\+|1001\+|>1000|1000plus)$/.test(t)) return "1001+";
  if (t === "201-1000" || t === "200-1000") return "201-1000";
  return null;
}

// ---------------------------------------------------------------- search records
async function getSearch(env, id) {
  const s = await env.DB.prepare("SELECT * FROM searches WHERE id = ?").bind(Number(id) || 0).first();
  if (!s) throw new H.HttpError(404, "Search not found.");
  s.params = JSON.parse(s.params || "{}"); s.plan = JSON.parse(s.plan || "{}"); s.region = JSON.parse(s.region || "{}");
  return s;
}
async function counts(env, id) {
  const r = await remember(env.DB, `counts:${id}`, 60, () => env.DB.prepare("SELECT status, COUNT(*) AS n FROM candidates WHERE search_id = ? GROUP BY status").bind(id).all());
  const c = {};
  for (const x of r.results) c[x.status] = x.n;
  return c;
}
const searchLabel = (s) => `${s.params.offering || "?"} → ${s.plan.industry_label || s.params.industry} in ${s.region.name || s.params.region}`;

async function saveCandidates(env, id, source, list) {
  const stmt = env.DB.prepare(`INSERT INTO candidates (search_id, domain, name, category, city, sources, locations, employees, chain, size, size_src)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(search_id, domain) DO UPDATE SET
      sources = CASE WHEN instr(candidates.sources, excluded.sources) > 0 THEN candidates.sources ELSE candidates.sources || ',' || excluded.sources END,
      locations = MAX(candidates.locations, excluded.locations), employees = COALESCE(candidates.employees, excluded.employees),
      size = CASE WHEN excluded.size_src = 'count' THEN excluded.size ELSE COALESCE(candidates.size, excluded.size) END,
      size_src = CASE WHEN excluded.size_src = 'count' THEN 'count' ELSE COALESCE(candidates.size_src, excluded.size_src) END,
      chain = MAX(candidates.chain, excluded.chain), name = COALESCE(candidates.name, excluded.name),
      category = CASE WHEN candidates.category IS NULL OR candidates.category = 'AI suggestion' THEN COALESCE(excluded.category, candidates.category) ELSE candidates.category END, city = COALESCE(candidates.city, excluded.city)`);
  const rows = list.slice(0, MAX_PER_SOURCE).map((c) => stmt.bind(id, c.domain, c.name || null, c.category || null, c.city || null,
    source, c.locations || 1, c.employees || null, c.chain ? 1 : 0, bandOf(c.employees), bandOf(c.employees) ? "count" : null));
  for (let i = 0; i < rows.length; i += 100) await env.DB.batch(rows.slice(i, i + 100));
  return rows.length;
}

// ---------------------------------------------------------------- sources
function overpassQuery(tags, g, limit) {
  const byKey = new Map();
  for (const [k, v] of tags) {
    if (!byKey.has(k)) byKey.set(k, new Set());
    byKey.get(k).add(v);
  }
  // A bounding box, not the exact boundary: area lookups need a separate area database that
  // the working mirrors often lack or time out on ("osm3s_areas ... timeout"). The box can
  // include a little of the next town; the region check on each candidate is unchanged.
  let scope;
  if (!Array.isArray(g.bbox) || g.bbox.length !== 4) {
    if (g.osm_type === "relation") scope = `area(${3600000000 + Number(g.osm_id)})->.a;`;
    else if (g.osm_type === "way") scope = `area(${2400000000 + Number(g.osm_id)})->.a;`;
  }
  const where = scope ? "(area.a)" : `(${g.bbox[0]},${g.bbox[2]},${g.bbox[1]},${g.bbox[3]})`;
  const parts = [];
  for (const [k, vals] of byKey) {
    const sel = vals.has("*") ? `["${k}"]` : `["${k}"~"^(${[...vals].join("|")})$"]`;
    for (const w of ["website", "contact:website"]) parts.push(`nwr${sel}["${w}"]${where};`);
  }
  const cols = '::type,name,website,"contact:website",amenity,healthcare,office,shop,craft,tourism,industrial,man_made,"addr:city","addr:suburb",brand,"brand:wikidata",operator';
  return `[out:csv(${cols};false;"\t")][timeout:40];${scope || ""}(${parts.join("")});out tags ${limit};`;
}

// Run one Overpass query on the first healthy server. Remembers failures in the kv table.
async function overpassFetch(env, q) {
  const health = (await H.kvGet(env, "overpass_health").catch(() => null)) || {};
  const t0 = Math.floor(Date.now() / 1000);
  const until = (u) => health[new URL(u).hostname] || 0;
  const resting = (u) => until(u) > t0;
  // Healthy servers first, in the listed order; resting ones last, soonest back first.
  const order = [...OVERPASS.filter((u) => !resting(u)), ...OVERPASS.filter(resting).sort((a, b) => until(a) - until(b))];
  const fails = [];
  let text = null, changed = false;
  for (const u of order) {
    const host = new URL(u).hostname;
    let why, busy = false;
    try {
      const r = await fetch(u, { method: "POST", body: "data=" + encodeURIComponent(q), signal: AbortSignal.timeout(OVERPASS_TIMEOUT_MS),
        headers: { "user-agent": UA, "content-type": "application/x-www-form-urlencoded" } });
      const t = await r.text();
      const head = t.slice(0, 1500);
      if (r.ok && !t.startsWith("<") && !/runtime error|rate_limited/i.test(head)) { text = t; }
      else {
        why = r.ok ? (/too busy|timeout/i.test(head) ? "too busy" : "database error") : String(r.status);
        busy = [429, 502, 503, 504].includes(r.status) || why === "too busy";
      }
    } catch (e) { why = e.name === "TimeoutError" ? `no answer in ${OVERPASS_TIMEOUT_MS / 1000} s` : e.message; }
    if (text != null) {
      if (health[host]) { delete health[host]; changed = true; }
      break;
    }
    fails.push(`${host}: ${why}`);
    health[host] = t0 + (busy ? OVERPASS_BUSY_S : OVERPASS_REST_S); changed = true;
  }
  if (changed) await H.kvPut(env, "overpass_health", health).catch(() => {});
  if (text == null) {
    console.log("overpass failed", fails.join("; "));
    throw new H.HttpError(502, `All OpenStreetMap servers failed (${fails.join("; ")}). Try again later; Wikidata and AI suggestions still work.`);
  }
  return text;
}

const RETAIL_AMENITY = /^(pharmacy|fast_food|restaurant|cafe|fuel|car_rental|post_office|bureau_de_change|money_transfer|atm|vending_machine|ice_cream|pub|bar)$/;
function osmQueryFor(s) {
  const tags = (s.plan.osm_tags || []).filter(([k, v]) => OSM_KEYS.has(k) && /^(\*|[a-z0-9_]{1,40})$/.test(v));
  return tags.length ? overpassQuery(tags, s.region, Math.min(900, Math.max(200, s.params.count * 4))) : null;
}

async function sourceOsm(env, s) {
  const q = osmQueryFor(s);
  if (!q) return { found: 0, message: "No map categories for this industry." };
  return saveOsm(env, s, await overpassFetch(env, q));
}

// The answer the page fetched itself (overpass-api.de refuses Cloudflare but answers browsers).
const OSM_TEXT_MAX = 600000;
function osmTextFromPage(t) {
  if (typeof t !== "string" || !t.trim()) throw new H.HttpError(400, "Empty map answer");
  if (t.length > OSM_TEXT_MAX) t = t.slice(0, t.lastIndexOf("\n", OSM_TEXT_MAX));
  if (t.startsWith("<") || /runtime error|rate_limited/i.test(t.slice(0, 1500))) throw new H.HttpError(400, "That is a map server error page, not results");
  return t;
}

async function saveOsm(env, s, text) {
  const map = new Map();
  for (const line of text.split("\n")) {
    if (!line.trim()) continue;
    const f = line.split("\t");
    const [, name, web, cweb, amenity, health, office, shop, craft, tourism, industrial, manMade, city, suburb, brand, brandWd, operator] = f;
    const domain = domainFromUrl(web || cweb);
    if (!domain) continue;
    const category = amenity || (health && `healthcare ${health}`) || (office && `${office} office`) || shop || craft || tourism || industrial || manMade || "";
    // Only consumer chains (pharmacies, shops, restaurants, tax shops) count as chains to skip. Branded banks or clinic groups stay: they are real buyers.
    const chain = !!(brand || brandWd) && (!!shop || RETAIL_AMENITY.test(amenity || "") || office === "tax_advisor");
    const c = map.get(domain);
    if (c) { c.locations++; if (chain) c.chain = true; if (operator && !c.op) { c.op = operator; } continue; }
    map.set(domain, { domain, name: str(name || brand || operator, 120), category: str(category.replace(/_/g, " "), 60),
      city: str(city || suburb, 60), locations: 1, chain, op: operator || "" });
  }
  const list = [...map.values()].map((c) => (c.locations > 2 && c.op ? { ...c, name: str(c.op, 120) } : c));
  const n = await saveCandidates(env, s.id, "map", list);
  return { found: n, message: `${n} organisations with their own website on OpenStreetMap.` };
}

async function wikidataQids(terms) {
  const bad = /family name|given name|journal|film|album|song|novel|book|scientific article|wikimedia|television|magazine/i;
  const out = [];
  for (const t of terms.slice(0, 4)) {
    const r = await fetch(`https://www.wikidata.org/w/api.php?action=wbsearchentities&format=json&language=en&type=item&limit=4&search=${encodeURIComponent(t)}`,
      { headers: { "user-agent": UA } });
    if (!r.ok) continue;
    const hit = ((await r.json()).search || []).find((x) => !bad.test(x.description || ""));
    if (hit && /^Q\d+$/.test(hit.id)) out.push(hit.id);
  }
  return [...new Set(out)];
}

async function sourceWikidata(env, s) {
  const g = s.region;
  if (!g.wikidata || !/^Q\d+$/.test(g.wikidata)) return { found: 0, message: "This region has no Wikidata entry, skipped." };
  const qids = await wikidataQids(s.plan.wikidata_terms || []);
  if (!qids.length) return { found: 0, message: "No matching Wikidata categories, skipped." };
  const vals = qids.map((q) => "wd:" + q).join(" ");
  const X = g.wikidata;
  // Two query shapes; which one Wikidata answers fast depends on the region and industry, so both run and the first good answer wins.
  const locs = g.kind === "country" ? [`?org wdt:P17 wd:${X} .`] : [
    `{ ?org wdt:P159 ?hq . ?hq wdt:P131* wd:${X} } UNION { ?org wdt:P131* wd:${X} } UNION { ?org wdt:P159 wd:${X} }`,
    `{ ?org wdt:P159 ?place } UNION { ?org wdt:P131 ?place }
  { SELECT DISTINCT ?place WHERE { { BIND(wd:${X} AS ?place) } UNION { ?place wdt:P131+ wd:${X} } } }`,
  ];
  const run = async (loc) => {
    const sparql = `SELECT ?org ?orgLabel ?site ?empl WHERE {
  VALUES ?c { ${vals} }
  { ?org wdt:P452 ?c } UNION { ?org wdt:P31 ?c }
  ${loc}
  ?org wdt:P856 ?site .
  FILTER NOT EXISTS { ?org wdt:P576 [] }
  OPTIONAL { ?org wdt:P1128 ?empl }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
} LIMIT ${Math.min(600, s.params.count * 3)}`;
    const r = await fetch("https://query.wikidata.org/sparql", { method: "POST", body: "query=" + encodeURIComponent(sparql),
      headers: { "user-agent": UA, accept: "application/sparql-results+json", "content-type": "application/x-www-form-urlencoded" } });
    if (!r.ok) throw new Error(String(r.status));
    return (await r.json()).results.bindings;
  };
  let rows;
  try { rows = await Promise.any(locs.map(run)); }
  catch (e) {
    const why = e && e.errors ? e.errors.map((x) => x.message).join("/") : String(e);
    throw new H.HttpError(502, `Wikidata didn't answer in time (${why}). The other sources still work; try again later or pick a smaller region.`);
  }
  const map = new Map();
  for (const b of rows) {
    const domain = domainFromUrl(b.site && b.site.value);
    if (!domain || map.has(domain)) continue;
    const e = b.empl ? Math.round(Number(b.empl.value)) : null;
    map.set(domain, { domain, name: str(b.orgLabel && b.orgLabel.value, 120), category: "", city: "", employees: Number.isFinite(e) ? e : null });
  }
  const n = await saveCandidates(env, s.id, "wikidata", [...map.values()]);
  return { found: n, message: `${n} organisations from Wikidata.` };
}

function sizeHint(p) {
  const b = (p.sizes || []).filter((x) => SIZE_BANDS.includes(x));
  return b.length ? `Only organizations with about ${b.map((x) => SIZE_TEXT[x]).join(" or ")} employees.` : "Prefer mid-size and large organizations.";
}

async function sourceAi(env, s) {
  const p = s.params;
  const out = await aiJSON(env, "You are a careful B2B market researcher. Only list real organizations you are sure exist. Answer only with JSON.",
    `List up to 40 real organizations in the ${s.plan.industry_label || p.industry} industry that are based in, or have a large office in, ${s.region.display || p.region}.
They are prospects for: ${p.offering}. ${sizeHint(p)} For each, give the name and its official website domain only (like example.com). Do not invent domains; skip any you are unsure of.
Answer with JSON only, in exactly this shape: {"orgs":[{"name":"Example Health","domain":"examplehealth.org"}]}`,
    null, 2000);
  const list = [];
  const seen = new Set();
  console.log("ai suggestions raw", Array.isArray(out.orgs) ? out.orgs.length : typeof out.orgs);
  for (const o of out.orgs || []) {
    const domain = domainFromUrl(o.domain);
    if (!domain || seen.has(domain)) continue;
    seen.add(domain);
    list.push({ domain, name: str(o.name, 120), category: "AI suggestion" });
  }
  const n = await saveCandidates(env, s.id, "ai", list);
  return { found: n, message: `${n} AI suggestions (each one is checked for a real mail server next).` };
}

// ---------------------------------------------------------------- checks
async function knownDomains(env) {
  const sha = await H.dataHead(env);
  const [list, done] = await Promise.all([H.dataRaw(env, "domains.txt", sha), H.dataRaw(env, "out/done.txt", sha)]);
  return { inList: H.parseDomains(list).set, done: new Set((done || "").split("\n").map((x) => x.trim().toLowerCase()).filter(Boolean)) };
}

async function mxLookup(domain) {
  try {
    const r = await fetch(`https://cloudflare-dns.com/dns-query?name=${encodeURIComponent(domain)}&type=MX`, { headers: { accept: "application/dns-json" } });
    if (!r.ok) return { ok: null };
    const j = await r.json();
    if (j.Status === 3) return { ok: false, why: "domain does not exist" };
    const mx = (j.Answer || []).filter((a) => a.type === 15).map((a) => String(a.data).split(" ").pop().toLowerCase());
    if (!mx.length || (mx.length === 1 && mx[0] === ".")) return { ok: false, why: "no mail server" };
    const all = mx.join(" ");
    const mail = /google|googlemail/.test(all) ? "Google" : /outlook\.com|microsoft/.test(all) ? "Microsoft 365"
      : /pphosted|mimecast|barracuda|proofpoint|messagelabs|iphmx|fireeyecloud/.test(all) ? "Secure gateway" : "Other";
    return { ok: true, mail };
  } catch { return { ok: null }; }
}

async function check(env, s) {
  const pend = (await env.DB.prepare("SELECT domain, chain FROM candidates WHERE search_id = ? AND status = 'pending' ORDER BY locations DESC, domain LIMIT ?")
    .bind(s.id, CHECK_CHUNK).all()).results;
  if (pend.length) {
    const known = await knownDomains(env);
    const upd = env.DB.prepare("UPDATE candidates SET status = ?, reason = ?, mail = ? WHERE search_id = ? AND domain = ?");
    const stmts = [];
    const lookups = [];
    for (const c of pend) {
      const d = c.domain;
      let st = null; let why = null;
      if (isBlocked(d)) { st = "skipped"; why = "shared platform, not the company's own site"; }
      else if (s.params.skip_gov && isGov(d)) { st = "skipped"; why = "government"; }
      else if (s.params.skip_chains && c.chain) { st = "skipped"; why = "consumer chain (pharmacy, shop or restaurant)"; }
      else if (known.done.has(d)) { st = "harvested"; why = "already harvested earlier"; }
      else if (known.inList.has(d)) { st = "in_list"; why = "already in your domain list"; }
      if (st) stmts.push(upd.bind(st, why, null, s.id, d));
      else lookups.push(d);
    }
    const res = await Promise.all(lookups.map(async (d) => [d, await mxLookup(d)]));
    for (const [d, m] of res) {
      if (m.ok === true) stmts.push(upd.bind("new", null, m.mail, s.id, d));
      else if (m.ok === false) stmts.push(upd.bind("no_mail", m.why, null, s.id, d));
      else stmts.push(upd.bind("new", "mail server not confirmed", null, s.id, d));
    }
    if (stmts.length) await env.DB.batch(stmts);
  }
  const { n } = await env.DB.prepare("SELECT COUNT(*) AS n FROM candidates WHERE search_id = ? AND status = 'pending'").bind(s.id).first();
  return { checked: pend.length, remaining: n, counts: await counts(env, s.id) };
}

async function score(env, s) {
  const rows = (await env.DB.prepare("SELECT domain, name, category, locations, employees, size_src FROM candidates WHERE search_id = ? AND status IN ('new', 'added') AND (fit IS NULL OR size_src IS NULL) ORDER BY locations DESC, domain LIMIT ?")
    .bind(s.id, SCORE_CHUNK).all()).results;
  if (!rows.length) return { scored: 0, remaining: 0 };
  const lines = rows.map((r) => `${r.domain} | ${str(r.name, 80)} | ${r.category || ""} | ${r.locations > 1 ? r.locations + " locations" : ""}${r.employees ? " | " + r.employees + " employees" : ""}`).join("\n");
  let out;
  try {
    out = await aiJSON(env, "You score B2B prospects. Answer only with JSON.",
      `Seller offer: ${s.params.offering}. Target: ${s.plan.industry_label || s.params.industry} in ${s.region.name || s.params.region}.
Why they need it: ${s.plan.pitch || ""}
Score each organization below from 1 (poor fit) to 5 (great fit) as a buyer of the offer. Larger organizations, regulated data, and many locations mean a better fit; tiny single-person practices or unrelated businesses mean a worse fit. Give a reason of at most 10 words.
Also estimate the whole organization's total number of employees as one band: "1-10", "11-50", "51-200", "201-1000" or "1001+". Use "unknown" if you have no idea.
Format of each line: domain | name | type | size
${lines}
Score every line. Answer with JSON only, in exactly this shape: {"scores":[{"domain":"example.org","fit":4,"size":"201-1000","reason":"large hospital network with patient data"}]}`, null, 3200);
  } catch (e) {
    return { scored: 0, remaining: 0, error: e.message };
  }
  const byDomain = new Map((out.scores || []).map((x) => [String(x.domain || "").toLowerCase().trim(), x]));
  // size_src: 'count' = real headcount (Wikidata), 'ai' = AI estimate, 'none' = asked, no answer (so it is not asked again)
  const upd = env.DB.prepare(`UPDATE candidates SET fit = CASE WHEN COALESCE(fit, 0) = 0 THEN ?1 ELSE fit END,
    fit_reason = CASE WHEN COALESCE(fit, 0) = 0 THEN ?2 ELSE fit_reason END,
    size = CASE WHEN size_src = 'count' THEN size ELSE ?3 END, size_src = CASE WHEN size_src = 'count' THEN 'count' ELSE ?4 END
    WHERE search_id = ?5 AND domain = ?6`);
  await env.DB.batch(rows.map((r) => {
    const x = byDomain.get(r.domain);
    const fit = x ? Math.min(5, Math.max(1, Math.round(Number(x.fit) || 3))) : 0;
    const band = x ? normBand(x.size) : null;   // added companies keep their fit; only the size is filled in
    return upd.bind(fit, x ? str(x.reason, 100) : "not scored", band, band ? "ai" : "none", s.id, r.domain);
  }));
  // Companies already added to the domain list carry their size into the Leads filter.
  await env.DB.prepare("UPDATE prospects SET size = (SELECT c.size FROM candidates c WHERE c.search_id = prospects.search_id AND c.domain = prospects.domain) WHERE search_id = ? AND size IS NULL").bind(s.id).run();
  const { n } = await env.DB.prepare("SELECT COUNT(*) AS n FROM candidates WHERE search_id = ? AND status IN ('new', 'added') AND (fit IS NULL OR size_src IS NULL)").bind(s.id).first();
  return { scored: rows.length, remaining: n };
}

// ---------------------------------------------------------------- add to domains.txt
async function addDomains(env, s, body) {
  const want = [...new Set((Array.isArray(body.domains) ? body.domains : []).slice(0, 3000).map((d) => H.normDomain(String(d))).filter(Boolean))];
  if (!want.length) throw new H.HttpError(400, "Pick at least one company to add.");
  const cur = await H.getDomains(env);
  const inList = H.parseDomains(cur.text).set;
  const sha = await H.dataHead(env);
  const done = new Set(((await H.dataRaw(env, "out/done.txt", sha)) || "").split("\n").map((x) => x.trim().toLowerCase()).filter(Boolean));
  const add = want.filter((d) => !inList.has(d) && !done.has(d));
  if (!add.length) return { added: 0, skipped: want.length, message: "All of these are already in your list or harvested." };
  const date = new Date().toISOString().slice(0, 10);
  let text = cur.text;
  if (text && !text.endsWith("\n")) text += "\n";
  text += `\n# Finder #${s.id} (${date}): ${oneLine(s.params.offering, 80)} for ${oneLine(s.plan.industry_label || s.params.industry, 60)} in ${oneLine(s.region.name || s.params.region, 60)}\n${add.join("\n")}\n`;
  const r = await H.putDomains(env, { text, sha: cur.sha });
  const t = now();
  const seg = { industry: str(s.plan.industry_label || s.params.industry, 60), region: str(s.region.name || s.params.region, 60) };
  const st = [];
  const up = env.DB.prepare("UPDATE candidates SET status = 'added' WHERE search_id = ? AND domain = ?");
  const pr = env.DB.prepare(`INSERT INTO prospects (domain, search_id, name, industry, region, added, size)
    SELECT ?, ?, name, ?, ?, ?, size FROM candidates WHERE search_id = ? AND domain = ?
    ON CONFLICT(domain) DO UPDATE SET search_id = excluded.search_id, name = excluded.name, industry = excluded.industry, region = excluded.region, added = excluded.added, size = excluded.size`);
  for (const d of add) { st.push(up.bind(s.id, d)); st.push(pr.bind(d, s.id, seg.industry, seg.region, t, s.id, d)); }
  for (let i = 0; i < st.length; i += 100) await env.DB.batch(st.slice(i, i + 100));
  await env.DB.prepare("UPDATE searches SET added = added + ? WHERE id = ?").bind(add.length, s.id).run();
  await H.addEvent(env, `Finder #${s.id}: added ${add.length} new domain(s) (${seg.industry}, ${seg.region})`);
  return { added: add.length, skipped: want.length - add.length, domains: r.domains };
}

// ---------------------------------------------------------------- plan
async function plan(env, body, automated) {
  const p = {
    seller: str(body.seller, 80), offering: str(body.offering, 120), industry: str(body.industry, 80), region: str(body.region, 100),
    count: Math.min(500, Math.max(10, parseInt(body.count, 10) || 100)),
    sources: { map: body.sources ? !!body.sources.map : true, wikidata: body.sources ? !!body.sources.wikidata : true, ai: body.sources ? !!body.sources.ai : true },
    skip_chains: body.skip_chains !== false, skip_gov: body.skip_gov !== false, score: body.score !== false,
    sizes: (Array.isArray(body.sizes) ? body.sizes : []).filter((x) => SIZE_BANDS.includes(x)),
    size_unknown: body.size_unknown !== false,
  };
  if (!p.offering || !p.industry || !p.region) throw new H.HttpError(400, "Fill in what you sell, the industry and the region.");
  if (!automated) await H.kvPut(env, "finder_profile", { seller: p.seller, offering: p.offering });
  const region = await geocode(env, p.region);
  const preset = PRESETS.find((x) => x.re.test(p.industry));
  let ai = null; let aiError = null;
  try { ai = await aiPlan(env, p); } catch (e) { aiError = e.message; }
  if (!ai && !preset) throw new H.HttpError(502, `${aiError || "AI unavailable"} Also, "${p.industry}" is not a built-in industry, so the search can't be planned. Try a common name like healthcare, finance or legal.`);
  const tags = [];
  const seen = new Set();
  for (const [k, v] of [...(preset ? preset.osm : []), ...((ai && ai.osm_tags) || []).map((t) => [String(t.key || "").trim().toLowerCase(), String(t.value || "").trim().toLowerCase()])]) {
    if (!OSM_KEYS.has(k) || !/^(\*|[a-z0-9_]{1,40})$/.test(v) || seen.has(k + "=" + v)) continue;
    if (v === "*" && !["healthcare", "industrial", "craft"].includes(k)) continue;   // too broad for amenity/office/shop
    seen.add(k + "=" + v); tags.push([k, v]);
  }
  const wd = [...new Set([...(preset ? preset.wd : []), ...((ai && ai.wikidata_terms) || []).map((t) => str(t, 40).toLowerCase())].filter(Boolean))].slice(0, 4);
  const planOut = {
    industry_label: str((ai && ai.industry_label) || (preset && preset.label) || p.industry, 60),
    pitch: str(ai && ai.pitch, 240),
    target_titles: ((ai && ai.target_titles) || ["Chief Information Officer", "Chief Information Security Officer", "IT Director", "Head of IT"])
      .map((t) => str(t, 60)).filter(Boolean).slice(0, 8),
    osm_tags: tags.slice(0, 12), wikidata_terms: wd, ai_error: aiError,
  };
  if (!env.AI || aiError) p.sources.ai = false;
  const r = await env.DB.prepare("INSERT INTO searches (created, params, plan, region, status) VALUES (?, ?, ?, ?, 'running')")
    .bind(now(), JSON.stringify(p), JSON.stringify(planOut), JSON.stringify(region)).run();
  const s = await getSearch(env, r.meta.last_row_id);
  await H.addEvent(env, `Finder #${s.id} started: ${searchLabel(s)}`);
  return { search: slimSearch(s), region };
}

const slimSearch = (s, c = null) => ({ id: s.id, created: s.created, params: s.params, plan: s.plan,
  region: { name: s.region.name, display: s.region.display, kind: s.region.kind }, status: s.status, added: s.added, note: s.note, label: searchLabel(s), counts: c });

export async function lastSearch(env) {
  const s = await env.DB.prepare("SELECT * FROM searches ORDER BY id DESC LIMIT 1").first();
  if (!s) return null;
  s.params = JSON.parse(s.params || "{}"); s.plan = JSON.parse(s.plan || "{}"); s.region = JSON.parse(s.region || "{}");
  return slimSearch(s, await counts(env, s.id));
}

export async function targetTitles(env, searchId) {
  const r = searchId
    ? await env.DB.prepare("SELECT plan FROM searches WHERE id = ?").bind(searchId).all()
    : await env.DB.prepare("SELECT plan FROM searches ORDER BY id DESC LIMIT 20").all();
  const t = new Set();
  for (const x of r.results) for (const y of (JSON.parse(x.plan || "{}").target_titles || [])) t.add(String(y).toLowerCase());
  return [...t];
}

// ---------------------------------------------------------------- router
export async function finderApi(req, env, url, helpers, { automated = false } = {}) {
  H = helpers;
  const p = url.pathname; const m = req.method;
  const body = m === "POST" ? await req.json().catch(() => ({})) : {};
  if (p === "/api/finder" && m === "GET") {
    const rows = (await env.DB.prepare("SELECT * FROM searches ORDER BY id DESC LIMIT 15").all()).results;
    const searches = [];
    for (const s of rows) {
      s.params = JSON.parse(s.params || "{}"); s.plan = JSON.parse(s.plan || "{}"); s.region = JSON.parse(s.region || "{}");
      searches.push(slimSearch(s, await counts(env, s.id)));
    }
    return H.json({ ai: !!env.AI, profile: (await H.kvGet(env, "finder_profile")) || {}, searches, sizes: SIZE_BANDS.map((k) => ({ k, label: SIZE_TEXT[k] })) });
  }
  // Companies found by earlier searches that were never added to the list, best first.
  if (p === "/api/finder/backlog" && m === "GET") {
    const minFit = Math.min(5, Math.max(1, parseInt(url.searchParams.get("min_fit"), 10) || 4));
    const r = await env.DB.prepare(`SELECT search_id, domain, size, fit, mail, status, locations FROM candidates c WHERE status = 'new' AND mail IS NOT NULL AND fit >= ?
      AND NOT EXISTS (SELECT 1 FROM prospects p WHERE p.domain = c.domain) ORDER BY fit DESC, locations DESC, domain LIMIT 1500`).bind(minFit).all();
    return H.json({ candidates: r.results });
  }
  if (p === "/api/finder/plan" && m === "POST") return H.json(await plan(env, body, automated));
  const id = Number(body.id || url.searchParams.get("id")) || 0;
  const s = await getSearch(env, id);
  if (p === "/api/finder/search" && m === "GET") {
    const c = (await env.DB.prepare("SELECT domain, name, category, city, sources, locations, employees, chain, status, reason, mail, fit, fit_reason, size, size_src FROM candidates WHERE search_id = ? ORDER BY CASE status WHEN 'new' THEN 0 WHEN 'added' THEN 1 ELSE 2 END, COALESCE(fit, 0) DESC, locations DESC, domain LIMIT 2000")
      .bind(s.id).all()).results;
    return H.json({ search: slimSearch(s, await counts(env, s.id)), candidates: c });
  }
  if (p === "/api/finder/source" && m === "POST") {
    const src = body.source;
    const fn = { map: sourceOsm, wikidata: sourceWikidata, ai: sourceAi }[src];
    if (!fn) throw new H.HttpError(400, "Unknown source");
    return H.json(await fn(env, s));
  }
  // Fallback when no map server answers Cloudflare: the page runs this query itself and posts the answer back.
  if (p === "/api/finder/osm-query" && m === "POST") return H.json({ query: osmQueryFor(s) });
  if (p === "/api/finder/osm-text" && m === "POST") return H.json(await saveOsm(env, s, osmTextFromPage(body.text)));
  if (p === "/api/finder/check" && m === "POST") return H.json(await check(env, s));
  if (p === "/api/finder/score" && m === "POST") return H.json(await score(env, s));
  if (p === "/api/finder/finish" && m === "POST") {
    const c = await counts(env, s.id);
    await env.DB.prepare("UPDATE searches SET status = 'done', note = ? WHERE id = ?").bind(str(body.note, 300), s.id).run();
    await H.addEvent(env, `Finder #${s.id} finished: ${c.new || 0} new companies ready to add`);
    return H.json({ counts: c });
  }
  if (p === "/api/finder/add" && m === "POST") return H.json(await addDomains(env, s, body));
  throw new H.HttpError(404, "Not found");
}
