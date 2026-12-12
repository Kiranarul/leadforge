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

CREATE TABLE IF NOT EXISTS searches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created INTEGER NOT NULL,
  params TEXT NOT NULL,               -- seller, offering, industry, region, count, sources, filters
  plan TEXT,                          -- AI/preset plan: industry_label, pitch, target_titles, osm_tags, wikidata_terms
  region TEXT,                        -- geocoded region
  status TEXT NOT NULL DEFAULT 'running',
  note TEXT,
  added INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS candidates (
  search_id INTEGER NOT NULL,
  domain TEXT NOT NULL,
  name TEXT, category TEXT, city TEXT,
  sources TEXT,                       -- map,wikidata,ai
  locations INTEGER NOT NULL DEFAULT 1,
  employees INTEGER,
  chain INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',   -- pending | new | in_list | harvested | no_mail | skipped | added
  reason TEXT, mail TEXT, fit INTEGER, fit_reason TEXT,
  size TEXT,                          -- team size band: 1-10 | 11-50 | 51-200 | 201-1000 | 1001+
  size_src TEXT,                      -- count (Wikidata headcount) | ai (estimate) | none
  PRIMARY KEY (search_id, domain)
);
CREATE TABLE IF NOT EXISTS prospects (
  domain TEXT PRIMARY KEY, search_id INTEGER, name TEXT, industry TEXT, region TEXT, added INTEGER, size TEXT
);
CREATE INDEX IF NOT EXISTS prospects_search ON prospects (search_id);

-- live browser (collector Chrome on the PC): latest picture, and clicks/keys waiting for the PC
CREATE TABLE IF NOT EXISTS bframe (id INTEGER PRIMARY KEY, at INTEGER NOT NULL, meta TEXT, img BLOB);
CREATE TABLE IF NOT EXISTS binput (id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, data TEXT NOT NULL);
