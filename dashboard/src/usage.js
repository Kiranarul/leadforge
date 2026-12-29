// Counts what this app reads and writes in its database, and remembers slow-changing lists for a moment.
// The free plan stops answering after 5 million rows read or 100,000 rows written in a UTC day.
export const DAILY_READS = 5_000_000;
export const DAILY_WRITES = 100_000;
const PAUSE_AT = 0.8;                 // background work waits for the next day from here on
const states = new WeakMap();         // one per database; lives as long as this copy of the app

function stateOf(db) {
  const base = db.base || db;
  if (!states.has(base)) states.set(base, { read: 0, written: 0, memo: new Map() });
  return states.get(base);
}

function count(state, result) {
  const meta = result?.meta;
  if (!meta) return result;
  state.read += meta.rows_read || 0;
  state.written += meta.rows_written || 0;
  if (meta.rows_written) state.memo.clear();      // something changed: remembered lists may be old
  return result;
}

function wrap(state, statement) {
  return {
    raw: statement,
    bind: (...values) => wrap(state, statement.bind(...values)),
    all: async () => count(state, await statement.all()),
    run: async () => count(state, await statement.run()),
    first: async column => {
      const row = count(state, await statement.all()).results[0] ?? null;
      return column && row ? row[column] : row;
    }
  };
}

/** The same environment with a database that counts its use. */
export function metered(env) {
  if (!env.DB || env.DB.base) return env;
  const base = env.DB;
  const state = stateOf(base);
  const DB = {
    base,
    prepare: sql => wrap(state, base.prepare(sql)),
    batch: async list => (await base.batch(list.map(item => item.raw))).map(result => count(state, result))
  };
  return new Proxy(env, { get: (target, key) => key === "DB" ? DB : Reflect.get(target, key) });
}

const today = (now = Date.now()) => new Date(now).toISOString().slice(0, 10);

/** Adds this copy"s counts to the day"s total. Small amounts wait, so counting costs next to nothing. */
export async function saveUsage(env, atLeast = 500) {
  const base = env.DB?.base || env.DB;
  const state = base && stateOf(base);
  if (!state || (state.read < atLeast && state.written < Math.ceil(atLeast / 20))) return;
  const { read, written } = state;
  state.read = 0;
  state.written = 0;
  try {
    await base.prepare(`INSERT INTO database_usage(day,rows_read,rows_written) VALUES (?,?,?)
      ON CONFLICT(day) DO UPDATE SET rows_read=rows_read+excluded.rows_read,rows_written=rows_written+excluded.rows_written`)
      .bind(today(), read + 2, written + 1).run();
  } catch {
    state.read += read;               // counted again with the next save
    state.written += written;
  }
}

export async function usageToday(db) {
  const state = stateOf(db);
  const saved = await db.prepare("SELECT rows_read,rows_written FROM database_usage WHERE day=?").bind(today()).first();
  const read = (saved?.rows_read || 0) + state.read;
  const written = (saved?.rows_written || 0) + state.written;
  const share = Math.max(read / DAILY_READS, written / DAILY_WRITES);
  return { read, written, read_limit: DAILY_READS, write_limit: DAILY_WRITES, share, paused: share >= PAUSE_AT,
    resets_at: Date.parse(today() + "T00:00:00Z") + 86_400_000 };
}

/** Remembers a list for a short time. Any change saved by this copy of the app forgets it at once. */
export async function remember(db, key, seconds, load) {
  const { memo } = stateOf(db);
  const hit = memo.get(key);
  if (hit && hit.until > Date.now()) return hit.value;
  const value = await load();
  memo.set(key, { value, until: Date.now() + seconds * 1000 });
  return value;
}
