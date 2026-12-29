import test from "node:test";
import assert from "node:assert/strict";
import {
  defaultSettings,
  normalizeSettings,
  slotFor,
  isRunDue,
  nextAction,
  automationProfile,
  dispatchRun,
} from "../src/schedule.js";

test("slotFor snaps to 30-min intervals in target timezone", () => {
  // 2026-12-18T02:32:00Z is 08:02 in Asia/Kolkata (UTC+05:30), Friday
  const ms = Date.parse("2026-12-18T02:32:00Z");
  const ist = slotFor(ms, "Asia/Kolkata");
  assert.equal(ist.date, "2026-12-18");
  assert.equal(ist.day, "fri");
  assert.equal(ist.time, "08:00");
  assert.equal(ist.key, "2026-12-18 08:00 Asia/Kolkata");

  // Same instant in America/New_York (EST UTC-5) is 2026-12-17 21:32 -> 21:30 thu
  const ny = slotFor(ms, "America/New_York");
  assert.equal(ny.date, "2026-12-17");
  assert.equal(ny.day, "thu");
  assert.equal(ny.time, "21:30");
});

test("isRunDue matches day, time, enabled flag, and prevents duplicate slot firing", () => {
  const s = defaultSettings();
  const run = s.runs[0]; // 08:00 Asia/Kolkata daily
  const dueMs = Date.parse("2026-12-18T02:30:00Z");
  const res1 = isRunDue(run, dueMs);
  assert.equal(res1.due, true);

  run.last_slot = res1.slot.key;
  assert.equal(isRunDue(run, dueMs).due, false);

  run.last_slot = null;
  run.days = ["mon"];
  assert.equal(isRunDue(run, dueMs).due, false); // 2026-12-18 is Friday
});

test("normalizeSettings preserves runtime status and validates fields", () => {
  const prev = defaultSettings();
  prev.runs[0].last_slot = "2026-12-18 08:00 Asia/Kolkata";
  prev.runs[0].last_triggered = 123456;
  prev.runs[0].last_status = "Started discover + harvest";

  const updated = normalizeSettings({
    defaults: { max_domains: 250, batch_size: 25, budget_minutes: 90, retry: true, enrich: false },
    runs: [{
      id: "daily-default",
      name: "US SaaS",
      time: "09:42",
      timezone: "Invalid/Zone",
      days: ["mon", "wed", "bogus"],
      mode: "discover_harvest_sync",
      industry: "Technology / SaaS",
      regions: "Austin, United States\nSeattle, United States\naustin, united states",
      sources: { map: false, wikidata: false, ai: false },
      daily_companies: 9999,
      min_fit: 5,
    }],
  }, prev);

  assert.equal(updated.defaults.max_domains, 250);
  assert.equal(updated.defaults.retry, true);
  assert.equal(updated.runs[0].time, "09:30");
  assert.equal(updated.runs[0].timezone, "UTC");
  assert.deepEqual(updated.runs[0].days, ["mon", "wed"]);
  assert.deepEqual(updated.runs[0].regions, ["Austin, United States", "Seattle, United States"]);
  assert.equal(updated.runs[0].sources.map, true); // fallback when all unchecked
  assert.equal(updated.runs[0].daily_companies, 500);
  assert.equal(updated.runs[0].last_slot, "2026-12-18 08:00 Asia/Kolkata");
  assert.equal(updated.runs[0].last_triggered, 123456);
});

test("automationProfile selects requested run id or active discover fallback", () => {
  const s = normalizeSettings({
    runs: [
      { id: "verify-only", mode: "verify_api_sync", enabled: true },
      { id: "us-tech", mode: "discover_harvest_sync", industry: "Technology", enabled: true },
    ],
  });
  assert.equal(automationProfile(s, "us-tech").industry, "Technology");
  assert.equal(automationProfile(s, "").id, "us-tech");
});

test("dispatchRun routes all 4 run modes cleanly", async () => {
  const dispatches = [];
  const deps = {
    syncRunner: async () => true,
    gh: async (_tok, path, init) => dispatches.push({ path, body: JSON.parse(init.body) }),
    wfPath: (e) => `/repos/${e.RUN_REPO}/actions/workflows/${e.WORKFLOW_FILE}`,
    activeJob: async () => null,
    enqueueJob: async (_e, kind, opts) => { dispatches.push({ kind, opts }); return 42; },
    addEvent: async () => {},
  };
  const env = { GH_RUN_TOKEN: "tok", RUN_REPO: "o/r", RUN_BRANCH: "main", WORKFLOW_FILE: "leadforge.yml" };
  const s = defaultSettings().runs[0];

  await dispatchRun({ ...s, mode: "discover_harvest_sync", max_age_days: 90 }, env, deps);
  assert.equal(dispatches[0].body.inputs.discover, "true");
  assert.equal(dispatches[0].body.inputs.schedule_id, "daily-default");
  assert.equal(dispatches[0].body.inputs.max_age_days, "90");

  await dispatchRun({ ...s, mode: "harvest_sync" }, env, deps);
  assert.equal(dispatches[1].body.inputs.discover, "false");

  await dispatchRun({ ...s, mode: "verify_api_sync" }, env, deps);
  assert.match(dispatches[2].path, /verify\.yml\/dispatches$/);

  const pcRes = await dispatchRun({ ...s, mode: "verify_pc_sync", retry: true, sync_postroom: false }, env, deps);
  assert.equal(pcRes, "Queued PC email check #42");
  assert.equal(dispatches[3].opts.sync_postroom, false);
});

test("a cloud run waits while the PC checks emails, then starts late instead of being skipped", () => {
  const s = defaultSettings();
  const due = Date.parse("2026-12-18T02:30:00Z");
  const later = due + 30 * 60 * 1000;
  assert.equal(nextAction(s.runs[0], due, false).action, "run");
  assert.equal(nextAction(s.runs[0], due, true).action, "defer");
  assert.equal(nextAction(s.runs[0], later, false).action, null);

  s.runs[0].deferred = true;
  const saved = normalizeSettings({ runs: [{ ...s.runs[0], deferred: false }] }, s).runs[0]; // saving Settings keeps it
  assert.equal(saved.deferred, true);
  assert.equal(nextAction(saved, later, true).action, "defer");
  assert.equal(nextAction(saved, later, false).action, "run");
  assert.equal(nextAction({ ...saved, enabled: false }, later, false).action, null);
  assert.equal(nextAction({ ...s.runs[0], deferred: false, mode: "verify_pc_sync" }, due, true).action, "run");
});
