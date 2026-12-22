// Encrypted multi-key API vault for LeadForge providers, stored in D1 kv["api_keys"].
// Keys are encrypted with AES-256-GCM derived from env.KEYS_SECRET || env.SESSION_SECRET
// (never env.DASH_PASSWORD, so changing the dashboard password does not lock saved keys).
// Plaintext keys are never returned to the browser UI; only server-to-server endpoints
// (automation / PC agent bearer tokens) decrypt enabled keys in memory.

const te = new TextEncoder();
const td = new TextDecoder();

export const KV_API_KEYS = "api_keys";

export const KEY_PROVIDERS = [
  { id: "hunter", label: "Hunter", env: "HUNTER_API_KEY" },
  { id: "getprospect", label: "GetProspect", env: "GETPROSPECT_API_KEY" },
  { id: "lusha", label: "Lusha", env: "LUSHA_API_KEY" },
  { id: "apollo", label: "Apollo (company details)", env: "APOLLO_API_KEY" },
  { id: "quickemailverification", label: "QuickEmailVerification", env: "QUICKEMAILVERIFICATION_API_KEY" },
];

const PROVIDER_MAP = new Map();
for (const p of KEY_PROVIDERS) {
  PROVIDER_MAP.set(p.id, p);
  PROVIDER_MAP.set(p.env.toLowerCase(), p);
}

class KeyStoreError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function makeErr(status, msg, ErrorClass) {
  return ErrorClass ? new ErrorClass(status, msg) : new KeyStoreError(status, msg);
}

function b64enc(bytes) {
  let s = "";
  for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
  return btoa(s);
}

function b64dec(str) {
  const bin = atob(str);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function sha256Bytes(text) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", te.encode(text)));
}

async function sha256Hex(text) {
  const buf = await sha256Bytes(text);
  return [...buf].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function randomId() {
  const b = new Uint8Array(6);
  crypto.getRandomValues(b);
  return "k-" + [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
}

function maskKey(secret) {
  return secret.length >= 12 ? `••••${secret.slice(-4)}` : "••••";
}

function normalizeProvider(raw, ErrorClass) {
  const hit = PROVIDER_MAP.get(String(raw || "").trim().toLowerCase());
  if (!hit) throw makeErr(400, "Unknown provider. Pick Hunter, GetProspect, Lusha, Apollo, or QuickEmailVerification.", ErrorClass);
  return hit;
}

export function parseKeysText(raw) {
  const text = String(raw || "").trim();
  if (!text) return [];
  let items = [];
  if (text.startsWith("[")) {
    try {
      const parsed = JSON.parse(text);
      if (Array.isArray(parsed)) {
        items = parsed.filter((x) => typeof x === "string" || typeof x === "number").map((x) => String(x).trim());
      }
    } catch {
      items = [];
    }
  }
  if (!items.length) {
    for (const line of text.split(/\r?\n/)) {
      const clean = line.trim();
      if (!clean || clean.startsWith("#")) continue;
      for (const part of clean.split(/[,;\s]+/)) {
        const tok = part.trim();
        if (tok && !tok.startsWith("#")) items.push(tok);
      }
    }
  }
  const out = [];
  const seen = new Set();
  for (const tok of items) {
    if (!tok || seen.has(tok)) continue;
    seen.add(tok);
    out.push(tok);
  }
  return out;
}

async function deriveAesKey(env, ErrorClass) {
  const secret = String((env && (env.KEYS_SECRET || env.SESSION_SECRET)) || "");
  if (!secret) throw makeErr(503, "Key encryption secret (SESSION_SECRET or KEYS_SECRET) is not configured.", ErrorClass);
  const raw = await sha256Bytes(`leadforge-api-keys-v1:${secret}`);
  return crypto.subtle.importKey("raw", raw, { name: "AES-GCM" }, false, ["encrypt", "decrypt"]);
}

async function encryptSecret(aesKey, plaintext) {
  const iv = new Uint8Array(12);
  crypto.getRandomValues(iv);
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, aesKey, te.encode(plaintext)));
  return { iv: b64enc(iv), ct: b64enc(ct) };
}

async function decryptSecret(aesKey, item) {
  const pt = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: b64dec(item.iv) },
    aesKey,
    b64dec(item.ct),
  );
  return td.decode(pt);
}

async function loadStore(env, kvGet) {
  const raw = await kvGet(env, KV_API_KEYS);
  const items = raw && Array.isArray(raw.items) ? raw.items : [];
  return { v: 1, items };
}

function toPublic(item) {
  return {
    id: item.id,
    provider: item.provider,
    label: item.label || "",
    hint: item.hint || "••••",
    enabled: item.enabled !== false,
    added_at: item.added_at || 0,
  };
}

export async function listKeysMasked(env, kvGet) {
  const store = await loadStore(env, kvGet);
  return store.items.map(toPublic);
}

export async function addKeys(env, { kvGet, kvPut, HttpError }, body) {
  const provider = normalizeProvider(body && body.provider, HttpError);
  const labelBase = String((body && body.label) || "").replace(/[\r\n\t]+/g, " ").trim().slice(0, 60);
  const rawList = Array.isArray(body && body.keys)
    ? body.keys.flatMap((x) => parseKeysText(String(x || "")))
    : parseKeysText((body && (body.keys ?? body.key)) || "");
  if (!rawList.length) throw makeErr(400, "Paste at least one API key.", HttpError);
  if (rawList.length > 200) throw makeErr(400, "Add up to 200 keys per save.", HttpError);
  for (const k of rawList) {
    if (k.length < 6 || k.length > 512) throw makeErr(400, "Each API key must be between 6 and 512 characters.", HttpError);
  }
  const aesKey = await deriveAesKey(env, HttpError);
  const store = await loadStore(env, kvGet);
  const existing = new Set(store.items.map((x) => x.fp));
  const ts = Math.floor(Date.now() / 1000);
  let added = 0;
  let skipped = 0;
  for (const secret of rawList) {
    const fp = await sha256Hex(`${provider.id}:${secret}`);
    if (existing.has(fp)) {
      skipped++;
      continue;
    }
    const { iv, ct } = await encryptSecret(aesKey, secret);
    const label = labelBase && rawList.length > 1 ? `${labelBase} #${added + 1}`.slice(0, 60) : labelBase;
    store.items.push({
      id: randomId(),
      provider: provider.id,
      label,
      hint: maskKey(secret),
      fp,
      enabled: true,
      added_at: ts,
      iv,
      ct,
    });
    existing.add(fp);
    added++;
  }
  if (added > 0) await kvPut(env, KV_API_KEYS, store);
  return { added, skipped, provider: provider.id, keys: store.items.map(toPublic) };
}

export async function updateKey(env, { kvGet, kvPut, HttpError }, id, body) {
  const store = await loadStore(env, kvGet);
  const item = store.items.find((x) => x.id === id);
  if (!item) throw makeErr(404, "API key not found.", HttpError);
  if (body && typeof body.label === "string") {
    item.label = body.label.replace(/[\r\n\t]+/g, " ").trim().slice(0, 60);
  }
  if (body && typeof body.enabled === "boolean") {
    item.enabled = body.enabled;
  }
  await kvPut(env, KV_API_KEYS, store);
  return { key: toPublic(item), keys: store.items.map(toPublic) };
}

export async function deleteKey(env, { kvGet, kvPut, HttpError }, id) {
  const store = await loadStore(env, kvGet);
  const next = store.items.filter((x) => x.id !== id);
  if (next.length === store.items.length) throw makeErr(404, "API key not found.", HttpError);
  store.items = next;
  await kvPut(env, KV_API_KEYS, store);
  return { deleted: id, keys: store.items.map(toPublic) };
}

export async function exportEnabledKeys(env, kvGet, HttpError) {
  const out = {};
  for (const p of KEY_PROVIDERS) out[p.id] = [];
  const store = await loadStore(env, kvGet);
  const active = store.items.filter((x) => x.enabled !== false && PROVIDER_MAP.has(x.provider));
  if (!active.length) return out;
  const aesKey = await deriveAesKey(env, HttpError);
  for (const item of active) {
    try {
      const secret = (await decryptSecret(aesKey, item)).trim();
      if (secret && !out[item.provider].includes(secret)) out[item.provider].push(secret);
    } catch {
      // Skip unreadable entry rather than breaking all other providers.
    }
  }
  return out;
}
