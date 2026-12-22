import test from "node:test";
import assert from "node:assert/strict";
import {
  parseKeysText,
  addKeys,
  listKeysMasked,
  updateKey,
  deleteKey,
  exportEnabledKeys,
} from "../src/keys.js";

function makeMemKv() {
  const map = new Map();
  return {
    kvGet: async (_env, k) => (map.has(k) ? structuredClone(map.get(k)) : null),
    kvPut: async (_env, k, v) => { map.set(k, structuredClone(v)); },
    raw: (k) => map.get(k),
  };
}

class TestErr extends Error {
  constructor(status, msg) { super(msg); this.status = status; }
}

test("parseKeysText supports lines, commas, comments, JSON arrays, and dedupes", () => {
  assert.deepEqual(parseKeysText("key-one-123\n# comment\nkey-two-456, key-one-123; key-three-789"), [
    "key-one-123",
    "key-two-456",
    "key-three-789",
  ]);
  assert.deepEqual(parseKeysText('["alpha-111111","beta-222222","alpha-111111"]'), [
    "alpha-111111",
    "beta-222222",
  ]);
});

test("encrypted vault masks keys, round-trips enabled keys, toggles, and deletes", async () => {
  const env = { SESSION_SECRET: "test-session-secret-xyz", DASH_PASSWORD: "pw-1" };
  const kv = makeMemKv();
  const deps = { ...kv, HttpError: TestErr };

  const added = await addKeys(env, deps, {
    provider: "hunter",
    label: "Sales",
    keys: "hunter-secret-aaaa1111\nhunter-secret-bbbb2222\nhunter-secret-aaaa1111",
  });
  assert.equal(added.added, 2);
  assert.equal(added.skipped, 0);
  assert.equal(added.keys.length, 2);
  assert.equal(added.keys[0].label, "Sales #1");
  assert.equal(added.keys[0].hint, "••••1111");

  const readd = await addKeys(env, deps, {
    provider: "hunter",
    keys: "hunter-secret-aaaa1111",
  });
  assert.equal(readd.added, 0);
  assert.equal(readd.skipped, 1);

  // Stored KV holds ciphertext, never plaintext.
  const storedText = JSON.stringify(kv.raw("api_keys"));
  assert.ok(!storedText.includes("hunter-secret-aaaa1111"));
  assert.ok(!storedText.includes("hunter-secret-bbbb2222"));

  // Masked UI listing never exposes ciphertext, iv, or fingerprint.
  const masked = await listKeysMasked(env, kv.kvGet);
  const maskedText = JSON.stringify(masked);
  assert.ok(!maskedText.includes("hunter-secret"));
  assert.ok(!("ct" in masked[0]) && !("iv" in masked[0]) && !("fp" in masked[0]));

  // Changing DASH_PASSWORD must NOT break decryption of saved keys.
  const rotatedEnv = { ...env, DASH_PASSWORD: "brand-new-password" };
  const exported = await exportEnabledKeys(rotatedEnv, kv.kvGet, TestErr);
  assert.deepEqual(exported.hunter, ["hunter-secret-aaaa1111", "hunter-secret-bbbb2222"]);
  assert.deepEqual(exported.lusha, []);

  // Pausing a key excludes it from exportEnabledKeys.
  await updateKey(env, deps, added.keys[0].id, { enabled: false });
  const afterPause = await exportEnabledKeys(env, kv.kvGet, TestErr);
  assert.deepEqual(afterPause.hunter, ["hunter-secret-bbbb2222"]);

  // Deleting removes it completely.
  const afterDel = await deleteKey(env, deps, added.keys[0].id);
  assert.equal(afterDel.keys.length, 1);
  await assert.rejects(() => deleteKey(env, deps, added.keys[0].id), (err) => err.status === 404);
});

test("rejects unknown provider and missing encryption secret", async () => {
  const kv = makeMemKv();
  await assert.rejects(
    () => addKeys({ SESSION_SECRET: "ok" }, { ...kv, HttpError: TestErr }, { provider: "nope", keys: "abcdef123456" }),
    (err) => err.status === 400,
  );
  await assert.rejects(
    () => addKeys({}, { ...kv, HttpError: TestErr }, { provider: "apollo", keys: "abcdef123456" }),
    (err) => err.status === 503,
  );
});
