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
-- Work list for the outside research assistant (src/research.js).
CREATE TABLE IF NOT EXISTS research_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, type TEXT NOT NULL, priority INTEGER NOT NULL, payload TEXT NOT NULL,
  status TEXT NOT NULL,                     -- open | leased | done
  lease_until INTEGER NOT NULL DEFAULT 0, day TEXT, attempts INTEGER NOT NULL DEFAULT 0, not_before INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL, updated INTEGER NOT NULL,
  who TEXT NOT NULL DEFAULT ''              -- '' = nobody yet | sheet = with Meta AI in the Google Sheet | muse = needs the second assistant
);
CREATE INDEX IF NOT EXISTS research_items_next ON research_items (status, priority, id);
CREATE INDEX IF NOT EXISTS research_items_day ON research_items (day);
CREATE TABLE IF NOT EXISTS research_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, outcome TEXT NOT NULL, data TEXT NOT NULL, created INTEGER NOT NULL,
  handled INTEGER NOT NULL DEFAULT 0,       -- 0 = waiting for the workflow, else when it was merged
  verdict TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS research_known (domain TEXT PRIMARY KEY);   -- every company already in LeadForge
CREATE INDEX IF NOT EXISTS research_results_handled ON research_results (handled, id);
CREATE INDEX IF NOT EXISTS research_results_item ON research_results (item_id);
-- Small lookups instead of walking a table: the PC agent asks these every few seconds.
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, id);
CREATE INDEX IF NOT EXISTS flows_stage ON flows (stage, id);
CREATE INDEX IF NOT EXISTS research_items_open ON research_items (status, type, not_before);
-- What was handed out, handed in and merged per India day, counted as it happens.
CREATE TABLE IF NOT EXISTS research_tally (day TEXT NOT NULL, name TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (day, name)) WITHOUT ROWID;
-- Rows read and written per UTC day, as Cloudflare counts them (free plan: 5 million and 100,000).
CREATE TABLE IF NOT EXISTS database_usage (day TEXT PRIMARY KEY, rows_read INTEGER NOT NULL DEFAULT 0, rows_written INTEGER NOT NULL DEFAULT 0);
