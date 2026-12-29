import test from "node:test";
import assert from "node:assert/strict";
import { createInstall, redeemInstall, INSTALL_TTL_S } from "../src/agent-install.js";

// Just enough of D1 for the kv table.
function fakeEnv() {
  const kv = new Map();
  return { kv, DB: { prepare: (sql) => ({ bind: (...a) => ({
    first: async () => (kv.has(a[0]) ? { v: kv.get(a[0]) } : null),
    run: async () => {
      if (sql.startsWith("INSERT")) { kv.set(a[0], a[1]); return { meta: { changes: 1 } }; }
      const hit = kv.get(a[0]) === a[1];
      if (hit) kv.delete(a[0]);
      return { meta: { changes: hit ? 1 : 0 } };
    },
  }) }) } };
}

test("an install code works exactly once, also when two PCs race", async () => {
  const env = fakeEnv();
  const { code } = await createInstall(env, "https://x.dev", 1000);
  const res = await Promise.all([redeemInstall(env, code, 1001), redeemInstall(env, code, 1001)]);
  assert.deepEqual(res.sort(), [false, true]);
  assert.equal(await redeemInstall(env, code, 1002), false);
});

test("wrong, expired and replaced codes are refused", async () => {
  const env = fakeEnv();
  const a = await createInstall(env, "https://x.dev", 1000);
  for (const bad of ["", null, "abc", "0".repeat(48), a.code.toUpperCase() + "0"]) assert.equal(await redeemInstall(env, bad, 1001), false);
  assert.equal(await redeemInstall(env, a.code, 1000 + INSTALL_TTL_S), false);
  const b = await createInstall(env, "https://x.dev", 1000);
  assert.equal(await redeemInstall(env, a.code, 1001), false);
  assert.equal(await redeemInstall(env, b.code, 1001), true);
});

test("the code is not stored, and the command survives cmd and PowerShell quoting", async () => {
  const env = fakeEnv();
  const { code, command } = await createInstall(env, "https://x.dev", 1000);
  assert.ok(![...env.kv.values()].join().includes(code));
  assert.equal(command.split('"').length, 3);
  assert.ok(!/[$%`]/.test(command));
});
