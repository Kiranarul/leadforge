CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL, updated INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,                 -- verify | selftest
  status TEXT NOT NULL,               -- queued | running | done | failed | cancelled
  options TEXT,
  created INTEGER NOT NULL,
  started INTEGER,
  finished INTEGER,
  progress TEXT,
  log TEXT,
  summary TEXT,
  cancel INTEGER NOT NULL DEFAULT 0,
  flow_id INTEGER
);
CREATE TABLE IF NOT EXISTS flows (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  stage TEXT NOT NULL,                -- harvesting | verifying | done | failed | cancelled
  options TEXT,
  created INTEGER NOT NULL,
  updated INTEGER NOT NULL,
  run_id INTEGER,
  job_id INTEGER,
  message TEXT,
  finished INTEGER
);
CREATE TABLE IF NOT EXISTS login_fail (ip TEXT NOT NULL, ts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS login_fail_ip ON login_fail (ip, ts);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, text TEXT NOT NULL);
