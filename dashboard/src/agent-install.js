// One-time install codes for the PC agent.
//
// The signed-in dashboard creates a code; the installer on the PC trades it for the agent token.
// A code is 192 random bits, works once, ends after 15 minutes, and only its hash is stored.
// Creating a new code replaces the previous one.
const KEY = "agent_install";
export const INSTALL_TTL_S = 15 * 60;

const hex = (bytes) => [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
async function hashCode(code) {
  return hex(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(code))));
}

// No $ and no double quotes inside, so the same line works in PowerShell, cmd and the Run box.
export const installCommand = (origin, code) =>
  `powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create((irm ${origin}/install-agent.ps1))) -Url ${origin} -Code ${code}"`;

export async function createInstall(env, origin, now) {
  const code = hex(crypto.getRandomValues(new Uint8Array(24)));
  const v = JSON.stringify({ hash: await hashCode(code), expires: now + INSTALL_TTL_S });
  await env.DB.prepare("INSERT INTO kv (k, v, updated) VALUES (?, ?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v, updated = excluded.updated")
    .bind(KEY, v, now).run();
  return { code, expires: now + INSTALL_TTL_S, command: installCommand(origin, code) };
}

// Returns true once for the right code; false for a wrong, used or expired one.
export async function redeemInstall(env, code, now) {
  if (!/^[0-9a-f]{48}$/.test(String(code || ""))) return false;
  const row = await env.DB.prepare("SELECT v FROM kv WHERE k = ?").bind(KEY).first();
  if (!row) return false;
  const saved = JSON.parse(row.v);
  if (now >= saved.expires || (await hashCode(code)) !== saved.hash) return false;
  // Two requests with the same code: only the one that deletes the row wins.
  const r = await env.DB.prepare("DELETE FROM kv WHERE k = ? AND v = ?").bind(KEY, row.v).run();
  return r.meta.changes === 1;
}
