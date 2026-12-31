# LeadForge

LeadForge reads `domains.txt` (one bare domain per line) and builds CSVs of named
decision-makers at those companies, such as CISOs, security directors and heads of GRC.
It finds them only in sources the company published itself, guesses their email address
from common naming patterns, and, where an SMTP path exists, checks whether the mail
server accepts that address.

Since 1.1.0 it also collects **phone numbers**, aiming for a named person's mobile, and
says honestly how sure it is that a number belongs to that person (see
[Phone numbers](#phone-numbers)).

It **never sends email**. It uses no paid services and no database. It does not scrape
LinkedIn or Google. The crawl itself needs no API keys; since 1.2.0 an optional
`--enrich` step can add people from the **free** API quotas of Hunter, GetProspect and Lusha
when you give it your own keys (see [Free API enrichment](#free-api-enrichment)).
Since 1.6.0 LeadForge uses **official APIs only**: the browser collectors that drove the
Apollo and ContactOut web apps (1.3.0 to 1.5.x) were removed, because API calls are more
reliable, faster and within each tool's terms. Since 1.7.0 `--enrich` also saves **company
details** (industry, staff size, address, main phone, LinkedIn page) from Apollo's free API to
`company-info.csv` (see [Apollo company details](#apollo-company-details)).

> **Read the [Legal position](#legal-position) and [Before you run this in a public repo](#before-you-run-this-in-a-public-repo)
> sections before the first run.**

**Two repos.** This repo holds only code. The domain list and every CSV live in a separate
**private data repo** that the workflow reaches with a deploy key (see
[Private data repo setup](#private-data-repo-setup)). Nothing about targets or people is
committed here, uploaded as a readable artifact, or printed in the public logs.

## Quick start

```bash
cp domains.example.txt domains.txt                  # local list, git-ignored
python -m pip install -r requirements.txt
python leadforge.py --selftest                      # is port 25 reachable from here?
python leadforge.py --domains domains.txt           # harvest-only, unless a proxy is configured
SOCKS5_PROXY=user:pass@host:1080 python leadforge.py --domains domains.txt --proxy-env
python -m pip install pytest && python -m pytest -q tests
```

## CLI

| Flag | Meaning |
|---|---|
| `--domains PATH` | Domain list. Required for runs and `--plan`. |
| `--out DIR` | Output directory, default `./out`. |
| `--selftest` | Checks dependencies and whether TCP port 25 is reachable (direct, and through the proxy when `--proxy-env` is set and the proxy is configured). Exits 1 if the path that would be used is not reachable. |
| `--no-smtp` | Never verify, even when a proxy is set. |
| `--force-smtp` | Verify over **direct** port 25 when no proxy is set. Use this only on a machine whose ISP allows outbound port 25 and whose IP has a sane PTR record. |
| `--budget-minutes INT` | Checked before each domain. When exceeded, the run stops and exits 0. Unfinished domains are picked up next time. |
| `--max-per-domain INT` | HTTP request cap per domain, default 12. Covers robots.txt, every redirect hop and every page. |
| `--workers INT` | Sites crawled at the same time (added), default 8, max 16. Each site still gets its own 1-request-per-2-s limit and `Crawl-delay`; only different sites run side by side. At most 8 HTTP requests are in flight at once across all sites. Results are written by one thread. |
| `--proxy-env` | Read `SOCKS5_PROXY` from the environment. Without this flag the variable is ignored. |
| `--plan DIR`, `--max-domains`, `--batch-size` | Workflow helper (added): drops done domains, caps, writes `DIR/batch-NNN.txt`, prints the matrix JSON and writes `matrix`/`count` to `$GITHUB_OUTPUT`. |
| `--merge-from DIR` | Workflow helper (added): the publish merge. Merges every artifact folder under `DIR` into `--out`, then fills the company phone columns. |
| `--company-phones` | No network (added in 1.8.0): fill the `company_phone` columns of the lead files in `--out` from `unbound.csv`, `company.csv` and `company-info.csv`. Also runs on its own after every harvest, `--enrich` and publish merge. See [Company phone line](#company-phone-line). |
| `--verify-pending` | Verify-only (added): no crawling. Checks rows in `--out` that are `status=unverified` with an empty `verified_at`, rebuilds guessed candidates from the `source` column, and rewrites `people.csv`, `valid.csv`, `catchall.csv` and `new-leads.csv` in place. Needs a proxy or `--force-smtp`. Safe to run twice. |
| `--retry-unverified` | With `--verify-pending`: also retry rows already tried once (inconclusive, `verified_at` set). With `--verify-api`: ask again about addresses asked before. |
| `--verify-api` | With `--verify-pending` (added in 1.9.0): check through a free verification API instead of SMTP. No port 25 and no proxy needed, so it runs on GitHub. Key: `QUICKEMAILVERIFICATION_API_KEY` or `QUICKEMAILVERIFICATION_API_KEY_FILE`; without a key it does nothing. See [Email check without a PC](#option-c-email-check-without-a-pc-verification-api). |
| `--verify-api-max N` | With `--verify-api`: at most N checks in this run. |
| `--verify-api-per-day N` | With `--verify-api`: use at most N of the daily free checks. |
| `--no-recheck-catchall` | With `--verify-api`: leave `catchall.csv` rows alone. |
| `--phones` / `--no-phones` | Phone harvesting, on by default. |
| `--only A,B` | Phone sources to run, from `onpage,documents,tenders,directories,registry`. Default `onpage,documents`. An unknown name is an error. |
| `--no-documents` | Do not read the site's PDFs. |
| `--max-pdfs-per-domain INT` | PDFs read per site, default 25 (contact, directory, staff and brochure PDFs first). |
| `--carrier-sample [N]` | Look up the line type of up to N (max 100, the free monthly quota) **bound** numbers with numverify. Needs `NUMVERIFY_KEY`. Calibration only. |
| `--tenders PATH` | With `--only tenders`: a folder of saved tender pages/PDFs, or a `.txt` of tender URLs. |
| `--vertical healthcare` | With `--only registry`: query the US NPPES registry. |
| `--cache-dir DIR`, `--cache-days N`, `--no-cache` | Disk cache of every fetched URL (default `.leadforge-cache`, 30 days). |
| `--enrich` | Enrich-only (added in 1.2.0): no crawling. Adds people from the free Hunter, GetProspect and Lusha quotas to `--out` for the domains in `--domains` (default: every finished domain in `done.txt`). Does nothing when no key is set. Uses `--budget-minutes`. See [Free API enrichment](#free-api-enrichment). |
| `--no-credits` | With `--enrich`: free calls only (GetProspect people search). No reveals, no Hunter searches, no Lusha calls (its search costs credits). |
| `--no-hunter` / `--no-getprospect` / `--no-lusha` / `--no-apollo` | With `--enrich`: skip one provider (`--no-apollo` skips Apollo company details). |
| `--apollo-max-lookups N` | With `--enrich`: Apollo company lookups per run, default and maximum 150 (LeadForge also stops at 500 a day). |
| `--hunter-credits N`, `--hunter-max-searches N` | Hunter credits per calendar month (default 50, the free plan) and searches per run (default 50). |
| `--api-reveals-per-domain N` | GetProspect / Lusha emails revealed per company, default 1, max 10. |
| `--getprospect-reveals-per-month N`, `--lusha-reveals-per-month N` | Emails revealed per calendar month, default GetProspect 50, Lusha 40 (their free plans). Never above the live balance. |
| `--enrich-refresh-days N` | Search a company again after N days, default 90. |
| `--quota` | Limits-only (added in 1.4.0, with the dashboard card): prints one `QUOTA_JSON {...}` line with each lead source's status (ready, used up, paused for today, no key, problem), what LeadForge used this month, what the tool says is left and the reset date. Uses free balance calls only (Hunter `/account`, GetProspect `/v2/credits`, Lusha `/v3/account/usage`), never searches or reveals, never saves state and never prints a key. The PC agent sends it to the dashboard. |

Optional environment variables (these are not secrets; in Actions set them as repository **variables**):

| Variable | Purpose |
|---|---|
| `LEADFORGE_CONTACT_URL` | Contact URL put in the User-Agent. In Actions it defaults to the repo URL. |
| `LEADFORGE_HELO` | EHLO name for SMTP probes. Should be a domain you control whose A/PTR matches the proxy's IP, otherwise many servers refuse you. Default: the machine's FQDN. |
| `LEADFORGE_MAIL_FROM` | `MAIL FROM` address for probes. Default: the null sender `<>`. |
| `LEADFORGE_SELFTEST_HOST` | Host used by `--selftest`, default `gmail-smtp-in.l.google.com`. |
| `LEADFORGE_CACHE_DIR` | Default for `--cache-dir`. |
| `NUMVERIFY_KEY` | **Secret.** numverify access key for `--carrier-sample`. Never printed. In Actions store it as a secret, not a variable. |
| `HUNTER_API_KEY` / `HUNTER_API_KEY_FILE` | **Secret.** Your free Hunter API key for `--enrich`, or the path of a file holding it. Never printed. |
| `GETPROSPECT_API_KEY` / `GETPROSPECT_API_KEY_FILE` | **Secret.** Your free GetProspect API key for `--enrich` (Settings, API), or the path of a file holding it. Never printed. |
| `LUSHA_API_KEY` / `LUSHA_API_KEY_FILE` | **Secret.** Your free Lusha API key for `--enrich` (Settings, API), or the path of a file holding it. Never printed. |
| `APOLLO_API_KEY` / `APOLLO_API_KEY_FILE` | **Secret.** Your free Apollo API key, used only for company details (`company-info.csv`), or the path of a file holding it. Never printed. |
| `NUMVERIFY_ALLOW_HTTP` | `1` lets the carrier lookup fall back to plain HTTP. The numverify free plan may only offer HTTP, which sends your key unencrypted; LeadForge tries HTTPS first and refuses HTTP unless you set this. |
| `LEADFORGE_MASK_DOMAINS` | `1` replaces domain names in logs with `d:<10 hex of SHA-256>` and drops error messages that could contain them. The workflow always sets it. |

## Port 25 and the proxy requirement

GitHub-hosted runners **block outbound TCP port 25**, so direct SMTP verification cannot
work there. Verification happens only through a SOCKS5 proxy given in the `SOCKS5_PROXY`
repository secret (`host:port` or `user:pass@host:port`, optional `socks5://` prefix).

* **No proxy (or a malformed one):** harvest-only mode. Rows get `status=unverified` and
  the best-guess email. Nothing crashes. The self-test step in the workflow reports
  "blocked" and is marked `continue-on-error`.
* **Proxy set:** MX lookup, catch-all probe, RCPT probes as described below.
* **Proxy dies mid-run:** after 5 consecutive connection failures SMTP is switched off for
  the rest of the run, and the remaining rows stay `unverified`.
* The proxy value is never printed. Logs pass through a redaction filter for the full
  value and its host, user and password. SMTP and proxy errors are logged only by exception
  type, because their messages can contain the proxy address.

The proxy's exit IP needs port 25 open, a PTR record, and a clean reputation. Residential
and many cloud IPs are blocklisted by large mail providers. When an RCPT is refused for
policy or blocklist reasons, LeadForge marks the row `unverified`, never `invalid`; only a plain
"no such mailbox" makes a row `invalid`, and the address then stays readable in `source` (`tried=`).
After three replies that name a blocklist, the run asks only Google and Proofpoint mailboxes, which
answer truthfully all the same, and leaves the rest to the checking service.

### Option A (recommended): verify on your own PC

Keep GitHub Actions harvest-only and verify afterwards from a computer whose network allows
outbound port 25 (many office and home lines do; check with `--selftest`).

1. Clone the private data repo next to this one (`..\leadforge-data`).
2. After a harvest run has finished, double-click `verify-local.cmd` (Windows). It runs
   `verify-local.ps1`, which pulls the data repo, installs any missing Python libraries
   from `requirements.txt`, runs `--enrich` when Hunter, GetProspect or Lusha keys are configured (see
   [Free API enrichment](#free-api-enrichment)), runs `--selftest`, picks an EHLO name
   (reverse DNS of the public IP when there is one, otherwise the PC name), runs
   `--verify-pending --force-smtp --budget-minutes 60`, then commits `out/` with
   `[skip ci]` and pushes. If port 25 is blocked, the email check is skipped, any new people
   from enrichment are still committed and pushed, and the script exits 1 with a STOPPED line.
3. Options: `-NoPush` (commit locally, do not push), `-RetryUnverified`, `-BudgetMinutes N`,
   `-NoEnrich`, `-EnrichMinutes N` (default 20), `-DataDir PATH`, `-Python PATH`.

Do not run it while a workflow run is still publishing; the script rebases before pushing,
but two writers to the same CSV can still conflict. Without a PTR record some providers
(Microsoft 365 is never asked from here: those rows are left to the checking service) refuse probes; those rows
stay `unverified` with `verified_at` set, meaning "tried, inconclusive".

### Option B: a SOCKS5 proxy on a small VPS

`proxy/setup-socks5.sh` installs Dante on a fresh Debian/Ubuntu VPS whose provider allows
port 25: username auth, forwards to port 25 only, firewall on, credentials saved to
`/root/socks5_proxy.txt` (never printed). Put the value in the `SOCKS5_PROXY` secret. Untested
on a real server.

### Option C: email check without a PC (verification API)

Added in 1.9.0. `--verify-pending --verify-api` asks a verification service whether an address
exists instead of talking to the company's mail server. It needs outbound HTTPS only, so it
runs on a GitHub-hosted runner and no PC or proxy is involved.

Service: [QuickEmailVerification](https://quickemailverification.com/). Its free plan includes
the API with 100 checks a day (checked 2026-12-16 with a free key). One free account only:
opening several to multiply the allowance breaks the service's terms.

What is asked about, in this order, each address once (`out/verify-state.json` remembers by
hash; the file holds no addresses):

1. companies known to accept every address: settled without a check, even when none is left today,
2. addresses that stand on a public page,
3. IT and security people,
4. everyone else, found addresses before guesses,
5. leads marked `stale=` (the company closed, or the evidence is older than two years).

Within each turn `unverified` rows come before `greylist` and `catchall.csv` rows.

How an answer changes a row:

| Answer | Row becomes |
|---|---|
| valid, company does not accept everything | `valid` (moves to `people.csv` and `valid.csv`) |
| valid, but the company accepts every address | `catchall` for every pending row of that company, for 1 check; remembered for 90 days so later rows of that company cost nothing |
| rejected | the next guess is tried (at most 3 per person); when all are rejected: `invalid`, email cleared as the SMTP check does |
| greylisted | `greylist` |
| could not tell (timeout and similar) | unchanged; after 2 such answers the company is left for another day |
| company has no mail server | unchanged, company not asked about again |

A guess that is confirmed tells LeadForge the company's format, so that format is tried first
for the next person there.

**On GitHub:** `.github/workflows/verify.yml` runs it once a day (and on demand), commits
`out/` to the data repo and shares the `leadforge` concurrency group with the harvest, so the
two never write at once. Store the key as the repository secret
`QUICKEMAILVERIFICATION_API_KEY` on the repo that runs the workflows. Without the secret the
job does nothing. Logs show counts and masked company labels only.

**On the PC:** `verify-local.ps1` runs the same check after the SMTP check when the key file is
named in `agent.config.json` under `key_files` (skip with `-NoApiCheck`). With the key
configured, a blocked port 25 no longer stops the run.

Only email addresses are sent to the service: no names, titles or phone numbers. The key is
sent as a query parameter (the service offers no header), so request URLs and error texts are
never logged, and the key goes through the redaction filter as well.

## Dashboard (Cloudflare Worker)

`dashboard/` is a password-protected control room that runs the whole flow from one page:

```
find companies -> domains.txt (data repo) -> harvest (GitHub Actions, RUN_REPO) -> email check (PC agent) -> leads
```

* **Find companies**: describe the seller, the offering, the target industry and a region
  (for example "VAPT" / "Healthcare" / "New York City, USA"). The Worker then:
  1. plans the search with Workers AI (`@cf/meta/llama-3.3-70b-instruct-fp8-fast`): a
     clean industry name, why that industry buys the offering, decision-maker titles,
     OpenStreetMap tags and Wikidata industry terms. Built-in presets for about 15 common
     industries are merged in, and they keep the finder working when the AI is unavailable;
  2. finds the region with Nominatim (Photon as a fallback); only real areas count
     (city, state, country, county, district), never shops or parks with a similar name;
  3. collects organisations from three free sources: **OpenStreetMap** (Overpass, places
     tagged with the industry that list their own website), **Wikidata** (organisations
     whose industry or type matches, headquartered or located in the region, closed ones
     dropped) and **AI suggestions** (well-known organisations; used only when they pass
     the mail-server check);
  4. removes duplicates against `domains.txt` **and** `out/done.txt` (everything harvested
     before), drops shared platforms (Facebook, Wix, Google Sites…), government sites and
     consumer chains (pharmacy, shop and restaurant chains), and checks every remaining
     domain for a mail server (DNS-over-HTTPS MX lookup, which also shows the mail provider);
  5. ranks what is left by fit (1 to 5 stars with a short reason) with Workers AI, and
     gives each company a **team size** band (1–10, 11–50, 51–200, 201–1,000, 1,000+).
     A real headcount from Wikidata wins; otherwise the size is an AI estimate, marked "est.".

  **Team size filter.** Pick one or more bands before searching (none = any size). The AI
  suggestions then favour that size, the best matches inside it are pre-selected, and the
  results page has the same toggles to change it afterwards (plus "show unknown"). Older
  searches get sizes with **Estimate team sizes with AI**. **Leads** can filter by the team
  size of the company too.

  You tick the companies you want and press **Add to domain list** (or **Add & run full
  flow**). The add step checks for duplicates again, appends them to `domains.txt` under a
  `# Finder #id (date): offering for industry in region` comment, and remembers the segment
  so **Leads** can filter by segment and by decision maker (★). Each step is a separate
  short request because the free Workers plan allows 10 ms CPU and 50 subrequests per
  request; the page runs the steps, retries a busy source up to 3 times and shows time left.
* **Limits of the finder.** Workers AI free tier: 10,000 neurons a day; a full search uses
  roughly 100 to 300. The public OpenStreetMap and Wikidata servers are sometimes busy; a
  source that fails is shown in red and the other sources still count. OpenStreetMap is
  asked through several public Overpass mirrors in turn (maps.mail.ru first, because
  overpass-api.de often does not answer Cloudflare at all), with a bounding box around the
  region instead of the boundary area (cheaper, and some mirrors fail on area queries). A
  mirror that fails is skipped for 30 minutes (2 minutes when it only says "too busy"), so
  later searches do not wait on it again. When no mirror answers the Worker, the page asks
  them straight from your browser (they allow it; the hosts are listed in `connect-src`) and
  posts the plain-text answer back to `/api/finder/osm-text`, which parses it the same way. AI suggestions are
  only as good as the model's knowledge, so they are never added without a mail server and
  your tick. Data credits: OpenStreetMap contributors (ODbL), Wikidata (CC0).
* **Domains**: edit `domains.txt` in the private data repo; shows total / harvested / new.
* **Harvest**: starts the workflow (`workflow_dispatch`), shows the live stage per job and an
  ETA, can cancel the run.
* **Email check**: queues a job for the PC agent (`agent.py`), shows progress per domain,
  ETA and the live log, can cancel. A port-25 self-test button is included.
* **Waiting for the PC**: whenever unchecked emails or a queued job wait for the PC agent, a bar at
  the top of the overview says how many and offers one button. Agent online: **Check them now**.
  Agent offline: **Start PC agent & check now**, which queues the check and opens
  `leadforge-agent://start`; Windows then starts the agent. That works only in a browser on the PC
  where the agent is set up; on another device the check is queued until the PC is back.
* **Settings > PC agent**: **Install on this PC** gives a setup file (or a command) with a one-time
  code. See [Set up the PC agent](#set-up-the-pc-agent).
* A scheduled cloud run that comes up while the PC is checking emails waits and starts at the next
  half hour, because both write the same files.
* **Run full flow**: harvest, then the email check starts automatically when the run
  succeeds. The flow advances on every status poll (no cron).
* **Lead sources & free limits** (overview page): one row per source (company websites,
  Hunter, GetProspect, Lusha, Apollo company details) with its
  status, use this month against LeadForge's cap, what the tool itself says is left, and the
  people, emails and **useful leads** each source has added. A useful lead has a full name
  (no hidden surname), a job title and an email. The PC agent (1.1.0) runs `--quota` when it
  starts, after every job, every 6 hours and when you press **Check limits now**, and posts the
  result to `/api/agent/quota`. Nothing needs doing when a tool runs out: every run skips a
  used-up or paused tool and carries on with the others, and the tool comes back by itself on
  its reset date (the 1st of the month, or tomorrow for a daily limit). Lead counts per source
  come from the `source` column of `people.csv`.
* **Leads**: counts, searchable preview of each CSV, download.
* **Estimates** start from defaults (7 s per domain per batch to harvest, with 8 sites crawled
  at once, and 15 s per domain to check) and are re-learned from the slowest batch of every
  finished run (moving average stored in D1).
* **Cloudflare's free database limit** (5 million rows read and 100,000 written per UTC day, reset at
  05:30 India time): `dashboard/src/usage.js` adds up what every request reads and writes. The limits
  table shows today's share; from 80% on the research assistant is told to stop for the day. To keep
  use small, an idle PC agent asks every 15 seconds and is noted once a minute, a page in a hidden tab
  does not refresh, and the work list writes only rows that changed. Commands run with
  `wrangler d1 execute` count too: analyse a local copy, not the live database.
* **Runner code**: before each harvest the dashboard asks GitHub to sync the runner fork
  (`RUN_REPO`) with this repo (`merge-upstream`), so code changes reach Actions without a
  manual "Sync fork". If the token may not do that, the run still starts and an event says so.

Pieces:

| Piece | Where | Notes |
|---|---|---|
| Worker + static UI | `dashboard/src/index.js`, `dashboard/public/` | strict CSP, all lead data rendered as text |
| Company finder | `dashboard/src/finder.js` | Workers AI binding `AI`, OSM, Wikidata, DoH MX checks |
| State | Cloudflare D1 `leadforge-dashboard` (`dashboard/schema.sql`) | jobs, flows, events, learned timings, finder searches, candidates, prospects (domain → segment) |
| PC agent | `agent.py`, `agent-setup.ps1`, `start-agent.cmd` | outbound HTTPS polling only; runs `verify-local.ps1`; one per PC |
| Agent installer | `dashboard/public/install-agent.ps1`, `dashboard/src/agent-install.js` | public script without secrets + one-time install codes |

Worker secrets (`wrangler secret put`): `DASH_PASSWORD`, `SESSION_SECRET`, `AGENT_TOKEN`,
`GH_DATA_TOKEN` (Contents read/write on the data repo), `GH_RUN_TOKEN` (Actions read/write
on the repo that runs the workflow). Sessions are HMAC-signed HttpOnly SameSite=Strict
cookies for 7 days; changing `DASH_PASSWORD` signs everyone out; 8 wrong passwords per IP
lock login for 15 minutes. The agent reads its URL and token file path from
`agent.config.json` (git-ignored).

Deploy: `cd dashboard && npx wrangler d1 create leadforge-dashboard` (put the id in
`wrangler.jsonc`), `npx wrangler d1 execute leadforge-dashboard --remote --file schema.sql`,
`npx wrangler deploy`, then set the secrets.

### Set up the PC agent

In the dashboard on the Windows PC: **Settings > PC agent > Install on this PC**, download the setup
file and open it. It needs no administrator rights (Windows may ask when Git or Python 3.12 is
missing and `winget` installs it). The installer:

1. trades the one-time code for the agent token (`POST /api/agent-enroll`). A code is 192 random
   bits, works once, ends after 15 minutes, and only its hash is stored;
2. clones this repo and the private data repo into `%LOCALAPPDATA%\LeadForge` (GitHub asks for a
   sign-in with access to the data repo), or updates the copy that is already registered;
3. creates `.venv-leadforge` and `agent.config.json`, then runs `agent-setup.ps1`, which registers
   the `leadforge-agent://start` link and a Startup shortcut for the current user and starts the agent.

The start link passes nothing on to the agent, so all a web page can do with it is start the agent.
The agent runs without a window (`agent.log` has its output), fast-forwards its own code at start and
every 6 hours while idle (`"auto_update": false` in `agent.config.json` turns that off), and pulls the
data repo before it reports limits. API keys saved in Settings are used automatically.

`agent-setup.ps1` on its own registers an existing copy; `agent-setup.ps1 -Remove` stops the agent and
removes the link and the shortcut.

## Pipeline

1. **robots.txt**: fetched once per domain (tries `https://domain`, then
   `https://www.domain`, then `http://domain`) and cached in-process. Disallow rules for
   `*` **and** for `LeadForge` are merged. `*` wildcards and `$` anchors are supported.
   Every page and every redirect hop is checked. `Crawl-delay` is honoured, up to 20 s.
2. **Harvest**: `/.well-known/security.txt` (RFC 9116, PGP clear-signed files included;
   `Contact:` and `Hiring:` parsed), `/.well-known/openpgpkey/`, then `/ /contact /about
   /team /leadership /security`, plus same-origin links whose text or href matches
   `team|leadership|about|staff|people`. Extracts `mailto:`, `tel:`, emails at the target
   domain, LinkedIn `/in/` URLs **as linked from the company's own site**, schema.org
   `Person` JSON-LD, and name/title pairs.
3. **Names**: only 2-3 capitalised tokens (after stripping Dr./Mr./Ms./Shri/Smt…), with a
   title from the fixed regex
   `ciso|cio|cto|vp|director|head of|manager|lead|architect|soc|devsecops|grc|dpo|information security|infosec`
   on the same line or the line directly below or above. Confidence:

   | Signal | Points |
   |---|---|
   | Base | 0.35 |
   | Title on the same line / next line / JSON-LD / previous line | +0.30 / +0.30 / +0.35 / +0.15 |
   | Senior title (CISO, CIO, CTO, VP, Director, Head of, DPO, Chief) | +0.15 |
   | Found on a team, about or people page | +0.10 |
   | LinkedIn URL in the person's card | +0.10 |
   | Published email in the person's card | +0.10 |

   A score of **0.60 or higher** goes to `people.csv`. Below that goes to `review.csv`,
   which is never SMTP-probed.
4. **Patterns**: at most 6 per person. `.in` domains (including `.co.in`) try
   `first.last`, `first`, `firstlast`, `flast`, `f.last`, `first_last`. Others try
   `first.last`, `flast`, `first`, `f.last`, `firstlast`, `first_last`. If the site
   publishes a personal address that matches a known name, that pattern is learned and
   moved to the front for that domain. A published address in a person's card is used as is.
5. **Verification** (proxy or `--force-smtp` only): MX lookup, DMARC policy (a soft
   `dmarc` column: `p=reject`, `p=quarantine`, `p=none`, `missing`), M365 MX
   (`*.mail.protection.outlook.com`) treated as catch-all, one catch-all probe per domain
   (random `lf-<hex>` address, cached), then RCPT probes. Any 4xx gets 2 retries 60 s apart.
   DNS servers from the system list that do not answer a quick test are skipped for the
   whole run (a dead first server used to add about 4 s to every domain).
6. **Output**: see below.

## Rate limits

| Limit | Value |
|---|---|
| HTTP per host | 1 request per 2 s, or the robots `Crawl-delay` if higher (max 20 s) |
| HTTP per domain | `--max-per-domain` (default 12), redirect hops included |
| SMTP worker pool | 3, global (6 for `--verify-pending`, where up to 4 companies are checked side by side so one greylisting server's 60 s waits do not hold up the rest) |
| SMTP per MX host | max 2 concurrent connections |
| SMTP connect pacing | ≥ 0.4 s between connects + 0-0.3 s jitter, global |
| SMTP per domain | max 25 people probed; max 8 min of SMTP time, after which the rest stay `unverified` |
| User-Agent | rotated across 3 honest `LeadForge/1.0 (+contact URL)` strings. It never pretends to be a browser. |
| Sites in parallel | `--workers` (default 4; the workflow uses 8). Limits above are per host, so this does not hit any one site harder. |
| Budget | `--budget-minutes` checked before each domain and before each PDF |
| HTTP in flight, all sites | 8 at once |
| IndiaMART / TradeIndia | 1 request per 4 s, at most 2 listings per company, cached |
| Tender URLs | 1 request per 5 s, cached |
| PDFs | max 20 MB and 60 s each, max 50 pages read, by PDFium (the PDF engine of Chrome) in a separate process, so a broken file costs one PDF and not the batch |
| Cache | every URL is looked up in the disk cache before any request |

## Output

All files share one schema:

```
email,first,last,title,company,domain,linkedin,phone,status,dmarc,confidence,source,verified_at,
phone_raw,phone_e164,phone_type,phone_ext,whatsapp,binding,tier,line_type,line_type_confidence,
dnd_status,source_url,company_phone,company_phone_e164,company_phone_type,company_phone_source
```

Older CSVs with a shorter header are upgraded in place the first time a newer version writes
to them (the phone columns came in 1.1.0, the company phone columns in 1.8.0).

| File | Contents |
|---|---|
| `people.csv` | Everything accepted except catch-all: `valid`, `invalid`, `greylist`, `unverified`, `name_only`, `role` |
| `valid.csv` | `valid` rows only (also in `people.csv`) |
| `catchall.csv` | `catchall` rows (domain accepts any address, or is M365) |
| `review.csv` | Below the confidence threshold, plus published personal addresses with no name attached |
| `company.csv` | Tier C phone rows only: a company line with a person's extension, used only where that company has no A or B number |
| `unbound.csv` | Tier D phone rows only: numbers that could not be tied to a person. Never in `people.csv`. |
| `new-leads.csv` | Rewritten by every publish merge: only the `people.csv` + `catchall.csv` rows that did not exist before this run. Use it as the per-run import for your CRM. |
| `done.txt` | Domains finished |

Status meanings: `valid` (RCPT accepted on a non-catch-all domain), `catchall`, `greylist`
(4xx after 2 retries), `invalid` (every candidate rejected with 5xx; email left blank),
`name_only` (name and title found but no candidate email, for example the domain has no MX),
`role` (shared mailbox; also every `security.txt` contact), `unverified` (no SMTP path, or
SMTP was inconclusive). `source` holds the page URL and how the email was obtained
(`email=published` or `email=guessed:<pattern>`). Cells are sanitised against spreadsheet
formula injection.

## Phone numbers

The goal is a **named person's mobile**. A switchboard is worth much less, so every number
records *how* it was tied to a name and *what kind of line* it is.

**Sources** (`--only`, default `onpage,documents`):

| Source | What it reads |
|---|---|
| `onpage` | The pages already crawled: `tel:` links, WhatsApp links (`wa.me`, `api.whatsapp.com`), numbers in the page text, JSON-LD `telephone`, WhatsApp chat widgets, `security.txt`. |
| `documents` | PDFs linked from the site (same domain only, robots.txt respected): brochures, staff lists, annual reports. |
| `tenders` | Saved tender documents or tender URLs you list (`--tenders PATH`). See note below. |
| `directories` | IndiaMART / TradeIndia listings **that the company's own site links to**. No searching on those sites. |
| `registry` | US NPPES (healthcare providers), exact organisation-name match only (`--vertical healthcare`). |

**Binding** (how a number was tied to a name):

| Binding | Meaning |
|---|---|
| `same_node` | Name and number in the same element, e.g. `Mr. Asha Rao: 98765 43210` |
| `same_block` | Within two levels above, e.g. a staff card or a table row |
| `same_document` | Within 300 characters in a PDF or other plain text |
| `none` | No name nearby, or the number is shared by several people |

**Tiers** (one scorer for every source):

| Tier | Rule | Goes to |
|---|---|---|
| A | node or block binding + mobile | `people.csv` |
| B | document binding + mobile | `people.csv` |
| C | any binding + fixed line + extension | `company.csv`, only if that company has no A or B |
| D | everything else | `unbound.csv` only |

### Company phone line

Person-grade numbers (tier A and B) are rare: most sites, and almost every US site, publish
only a main line. Before 1.8.0 those main lines stayed in `unbound.csv`, so a lead list could
show no phone at all. Since 1.8.0 every lead row (`people.csv`, `valid.csv`, `catchall.csv`,
`review.csv`, `new-leads.csv`) also carries its **company's main line** in four columns:

| Column | Meaning |
|---|---|
| `company_phone` | International format, e.g. `+91 80 2222 3333` |
| `company_phone_e164` | The same number in E.164 |
| `company_phone_type` | `fixed_line`, `mobile`, `toll_free`, `uan`, or `fixed_line_or_mobile` (US numbers) |
| `company_phone_source` | `website: <page URL>` or `apollo` (from `company-info.csv`) |

The `phone` column is untouched: it still means the person's own number and is filled only for
A/B (or C) bindings. One number is picked per company:

1. **Candidates**: numbers on the company's own site that are not bound to one person
   (`unbound.csv`, plus the main number of `company.csv` switchboard rows), and Apollo's
   company number. Premium-rate, shared-cost, voicemail and similar numbers are skipped, and so
   is a landline printed next to one person's name.
2. **Home country**: the TLD for country domains (`.in` means India, `+91`), else Apollo's
   number, else the most common country among the site's numbers. Home-country numbers win.
3. **Order**: a site landline or toll-free number (contact page first, then the home page,
   then other pages, then PDFs); else Apollo's number; else a site mobile (many small Indian
   companies publish only a mobile, which is kept as their company line).

Indian numbers keep their `+91` country code and their real type: 10-digit mobiles starting 6
to 9, landlines with their STD code (`+91 80 …`, `+91 22 …`), and 1800 toll-free numbers.

**Line type** comes from the numbering plan, and the two countries differ:

* **India**: mobiles are 10 digits starting 6 to 9, and `phonenumbers` classifies them
  reliably (`line_type_confidence=high`). A Mumbai landline (`+91 22 …`) is never turned
  into a mobile.
* **US and Canada**: you **cannot** tell a mobile from a landline by the number. Number
  portability ended that. Without a carrier lookup the line type stays `unknown`, so US
  numbers never reach tier A or B on their own.
* Other countries: whatever `phonenumbers` says, with `line_type_confidence=medium`.

`--carrier-sample N` asks numverify about up to N bound numbers per run (10 per company) to
calibrate this; it can promote a US number to mobile or demote a "mobile" that is really
VoIP. It is not a bulk filter.

**Realistic yield** (person mobiles as a share of rows, before any carrier lookup):

| Market | A+B person mobiles | Why |
|---|---|---|
| India, SMB niches (traders, manufacturers, clinics) | maybe 15-25% | Owners print their own mobile; mobiles are identifiable from the number |
| India, large companies and institutions | close to 0% | Switchboards and landlines with extensions; a test on two institutes gave 0 A/B |
| US | under 5%, realistically about 0% | Line type is unknown without a carrier lookup |

These are estimates, not measurements; measure your own niche on a small batch first.

**Logs** show counts per tier only (`phones A=1 B=0 C=0 D=4`), never a number or a name.

**Cache.** Every page, PDF and external lookup is stored gzip-compressed in the cache folder
and reused for 30 days, so a second run over the same sites makes no HTTP requests for
those URLs (failed requests are not cached and are retried). On your PC the cache stays
between runs. In GitHub Actions it lives only for the job and is never uploaded, because
anything uploaded from a public repo is public.

**Tenders.** CPPP shows a CAPTCHA and GeM drops automated connections, so LeadForge does not
search either portal. Save tender documents you found (HTML, PDF or text) into a folder, or
list their URLs in a `.txt`, and pass it with `--tenders PATH --only tenders`. The contact
block of each tender becomes rows for the buying organisation.

**WhatsApp** links set `whatsapp=true`. A number in a chat widget is recorded but not marked
as WhatsApp unless it is a real WhatsApp link.

### Terms position

- Harvesting numbers from a company's own site or their published PDFs: clean.
- Tender portals (GeM, CPPP): public records, clean.
- IndiaMART/TradeIndia: their ToS forbids automated extraction; enforced softly,
  mitigate with 1 req/4s and caching.
- numverify free tier: 100/month, no card, calibration only, never a bulk filter.
- TRAI UCC Regulations 2018: commercial calls to Indian mobiles need DND
  scrubbing absent consent. The script does not scrub. It writes a dnd_status
  column for manual fill and the README says dialing unscubbed is on the user.

### TRAI and DND

**Dialing numbers that have not been scrubbed against the DND registry is on you, the user.**
Under the TRAI Telecom Commercial Communications Customer Preference Regulations 2018,
commercial calls and messages to Indian numbers registered on DND need consent or a scrub
first. LeadForge does not check DND. Every row has an empty `dnd_status` column for you to
fill (for example `scrubbed-clear`, `dnd`, `consent`) before anyone dials.

### Personal data (DPDP Act)

A named person's mobile is much closer to personal data under India's Digital Personal
Data Protection Act 2023 than a company switchboard is. It identifies a person directly and
often reaches them outside work. Keep these rows in the private data repo only, collect
only what you will use, and delete on request. Suppression lists, consent records and
honouring opt-outs are **downstream** responsibilities: LeadForge does not handle them.

## Free API enrichment

`--enrich` (added in 1.2.0) adds named people for companies already crawled, using only the
**free** monthly quotas of lead databases. You bring your own free keys. It never buys
credits, never asks for phone numbers or personal emails, and stops a provider at the first
sign of a limit.

| Provider | Free plan (checked 2026-12) | What LeadForge uses | Cost per use |
|---|---|---|---|
| [Hunter](https://hunter.io/api-documentation) | 50 credits a month, API included | Domain search (`domain-search`, 10 results), which also returns the company's email format | 1 credit per search that returns emails |
| [GetProspect](https://getprospect.com/api) (added in 1.4.0) | 50 email credits a month, API included; people search is free (100 calls a day, 300 a month) | `v2/people/search` by company domain and seniority (owner, C-suite, VP, head, director), then `v2/people/enrich` for one person's email | Search: 0. Reveal: 1 email credit, charged only when a valid address comes back |
| [Lusha](https://docs.lusha.com/) (added in 1.4.0) | 40 credits a month, API included (100 requests a day) | `v3/contacts/prospecting` by company domain and seniority, only people with a known work email, then `v3/contacts/enrich` asking for emails only | Search: 1 credit per page of up to 25 people. Reveal: 1 credit. Phones (5 credits) are never asked for |

Apollo's people API was removed in 1.5.0: its free plan refuses people search and email reveal,
so it only works on a paid plan. Its free **company** lookup is used since 1.7.0 (next section).
(A browser collector for Apollo's web app existed from 1.3.0 and
was removed in 1.6.0; see [API sources only](#api-sources-only).)

Both GetProspect and Lusha were checked with free keys on 2026-12-12: search and reveal work
on the free plan.

**What a run does, per company** (companies with the fewest named people go first):

1. **Hunter** domain search: learns the company's email format (for example `first.last`)
   and adds the emails Hunter knows. Generic ones (info@, sales@) become role rows.
2. A learned email format re-guesses that company's `unverified` / `catchall` guessed rows
   (and clears `verified_at` so they get checked again). Verified rows are never changed.
3. **GetProspect, then Lusha** (after Hunter): each searches the company for senior people,
   reveals the email of 1 person per company (`--api-reveals-per-domain`) that the tool says
   it has a work email for, most senior first, and lists the rest in `review.csv` as
   `name_only` (a learned format turns them into guessed emails). Only work emails on the company's domain are kept; Lusha's
   personal emails and any phone numbers in an answer are dropped. Lusha is skipped with
   `--no-credits`, because even its search costs credits.
4. Emails from Hunter, GetProspect or Lusha replace guessed emails for the same person and start as
   `unverified`; the email check (`--verify-pending`) decides the final status as for any
   other row. Emails on another domain than the company's are dropped.

New rows have `source` values like `hunter:domain-search; email=hunter:92`,
`getprospect:reveal; email=getprospect:verified` or
`lusha:search; email=guessed:first.last`, and new people are added to `new-leads.csv`.
`valid.csv` is not touched until the email check runs.

**Credit maths.** A free Hunter plan gives 50 company searches a month (up to 10 emails
each). GetProspect's free plan gives 50 revealed emails a month and free searches
(LeadForge does at most 95 a day and 290 a month, under its 300). Lusha's 40 credits a month are
followed by the live balance: a search that finds nobody is often free, so a fixed number of searches
would leave credits unused. Safety caps: 40 Lusha searches a day, 100 a month, and 20 a month when the
balance cannot be read.

**Quota tracking.** Usage is counted per calendar month (UTC) in `out/enrich-state.json`
in the private data repo, together with which companies were searched (searched again
after `--enrich-refresh-days`, default 90) and each company's learned email format.
Hunter's free `account` endpoint is also read before each run, so credits used elsewhere
count too. GetProspect (`v2/credits`) and Lusha (`v3/account/usage`) balances are read at
the start of each run, so credits used in their web apps count too; their state sits under `collect` in the same file.

**Limits and errors.** Hunter calls are spaced 1 s apart; a bad key, used-up quota or
server error stops Hunter for the run and the other providers carry on. GetProspect calls
are 3.5 s apart and Lusha calls 2 s apart; a 429 that says the plan's daily or monthly limit is used
stops the provider at once, an HTTP 402 means out of credits, and Lusha also stops when its
headers say 3 or fewer requests are left today. Keys are sent only in request headers and
are redacted from every log line.

**Setup on the PC that runs `verify-local.ps1`.** Make free Hunter, GetProspect and Lusha
accounts, create an API key in each, save each key in its own text file outside the repo,
and add the file paths to `agent.config.json`:

```json
{"url": "...", "token_file": "...",
 "key_files": {"HUNTER_API_KEY": "C:/keys/hunter.txt", "GETPROSPECT_API_KEY": "C:/keys/getprospect.txt",
               "LUSHA_API_KEY": "C:/keys/lusha.txt", "APOLLO_API_KEY": "C:/keys/apollo.txt"}}
```

`verify-local.ps1` then runs `--enrich` before every email check (the dashboard's
"Use free API credits" setting turns it off per run). Any one key alone works.
Enrichment runs on the PC, not in GitHub Actions, so the keys never reach the public repo
and only one writer updates the quota file.

### Apollo company details

Since 1.7.0, when an Apollo key is set, `--enrich` also looks up each harvested company in
Apollo's free **organization enrichment** API (`GET /api/v1/organizations/enrich?domain=…`,
checked with a free key on 2026-12-15). It adds no people; it writes one row per company to
`out/company-info.csv`:

`domain, name, industry, employees, founded, revenue, city, state, country, address, phone,
linkedin, website, keywords, technologies, description, source, checked_at`

* **Limits.** Apollo's free plan allows 50 calls a minute, 200 an hour and 600 a day (from its
  response headers). LeadForge waits 1.5 s between calls, does at most 150 lookups per run and
  500 a day, and stops early when Apollo's headers say 10 or fewer calls are left this hour or
  20 or fewer today. The rest is picked up by the next run.
* **Refresh.** A company is looked up again only after `--enrich-refresh-days` (default 90);
  a newer answer replaces its row. Companies Apollo does not know are remembered and skipped
  until then.
* **Matching.** If Apollo answers with a different company's domain (for example a parent
  group), the answer is not stored.
* **State.** Lookups per day, which companies were checked and the last limits Apollo reported
  sit under `apollo_org` in `out/enrich-state.json`. The dashboard's limits card shows
  "lookups today" against 500 and what Apollo said was left; at the cap it shows "Paused for
  today".
* **Kept short.** At most 10 keywords and 15 technologies, and a description of up to 300
  characters. Cells are made safe for spreadsheets like the other CSVs.
* `company-info.csv` is separate from `company.csv`, which keeps holding the switchboard phone
  lines (tier C) found by the crawl. The dashboard shows it as **Company details** on the
  Leads page.

**Other tools that were checked and not integrated** (as of 2026-12):

| Tool | Why not |
|---|---|
| ContactOut | No free API; API access is sold on request only. Its web app was used by a browser collector from 1.3.0 until 1.6.0 removed it |
| Snov.io, RocketReach, Skrapp, Kaspr | API only on paid plans |
| Clearbit (HubSpot) | Free tools and free API were shut down |
| People Data Labs | Free tier hides emails |
| Tomba, Prospeo | Free API access is unclear or tiny (for example 5 calls a day); can be added later if a usable free API is confirmed |

## API sources only

Since 1.6.0 LeadForge adds people only through official APIs (Hunter, GetProspect, Lusha)
and the company's own website. The browser collectors (`--collect`, the dashboard's
**Browser** page, `livebrowser.py`, `start-collector-chrome.cmd`, `verify-local.ps1
-Collect` and the Playwright requirement), which drove the Apollo and ContactOut web apps
from 1.3.0, were removed. Reasons: web apps change without notice and ask for human
checks, automated use breaches their terms and risks the account, and APIs give the same
kind of data faster, with clear credit counts.

Old data stays: rows with `apollo-web:` or `contactout-web:` sources are kept and still
counted on the dashboard, and the old `apollo` / `contactout` entries under `collect` in
`out/enrich-state.json` are kept and ignored. The `--collect` flags are now rejected.

## Resume and idempotency

* Each domain's rows are appended, then the domain is appended to `done.txt`. Anything in
  `done.txt` is skipped on start, so two runs never reprocess a domain.
* Existing rows are never rewritten. The only rewrite is the publish merge, where
  **existing rows win**: a later run cannot change an earlier row's status.
* If a run dies between writing rows and writing `done.txt`, the domain is redone and the
  merge dedupes it (email first, then first+last+domain).
* `--enrich` is the one other rewrite: it only replaces *guessed, unchecked* emails (when
  it learns the company's real email format or gets the person's real email); verified
  rows stay as they are.
* To redo a domain, remove it from `done.txt` **and** delete its rows.
* A domain that errors unexpectedly is logged and *not* marked done. An unreachable
  domain *is* marked done.

**What if the same data is found again?** Three layers stop duplicates:

1. `done.txt`: a finished domain is never crawled again, so each run only touches
   new domains you add to `domains.txt`.
2. The merge dedupes on email, then on first+last+domain. If the same person turns up again
   (same domain listed twice, a domain redone after a crash), the old row stays and the new
   one is dropped.
3. `new-leads.csv` holds only rows that were genuinely new in this run, so re-importing
   never double-loads a CRM. Merging the same artifacts twice gives an empty `new-leads.csv`
   (tested).

The flip side: data is never refreshed. People change jobs; after a year a good share of
rows will be stale. See [Roadmap](#roadmap).

## Workflow (`.github/workflows/leadforge.yml`)

The dashboard Worker starts the daily run at 02:30 UTC (8:00 am India time), independent of
the public runner repo's activity. The run searches one Indian or US metro for healthcare
organizations that fit Infinitesol's VAPT services. It uses the dashboard's Wikidata and map
searches, confirms mail servers, scores company fit, and queues up to 20 new domains. GitHub
then harvests up to 30 queued sites, enriches with the existing provider limits, checks email
through QuickEmailVerification and saves the results in the private data repo. It uses no PC
agent or SMTP proxy. `autopilot: true` runs the same stages on demand.

To enable discovery, put the deployed dashboard HTTPS origin in the runner repository variable
`LEADFORGE_DASHBOARD_URL`. Set the same dedicated `FINDER_AUTOMATION_TOKEN` secret on the dashboard
Worker and the runner. For hosted enrichment, set `HUNTER_API_KEY`, `GETPROSPECT_API_KEY`,
`LUSHA_API_KEY` and `APOLLO_API_KEY` as runner secrets. The existing QuickEmailVerification key
continues to be used. Discovery failure is shown in GitHub while pre-existing queued work can
still run. The standalone verification workflow remains available on demand.

Set `POSTROOM_URL` on the runner and set the shared `LEADFORGE_IMPORT_TOKEN` secret on the
runner and Postroom Worker to enable CRM sync. After saving the results, LeadForge copies
named contacts with a work email on their company domain to Postroom's Contacts,
including each contact's source date and company profile date. Each one is marked: `checked` (the mail server
confirmed the address; Postroom shows **Verified**), `published` or `unchecked` (**Unverified**), and `dead`
(it does not exist; Postroom stops writing to it). The daily email check goes on and turns unverified
contacts into verified ones. Before uploading, it checks
Postroom's ignored list (`GET /api/integrations/leadforge/ignored`) so deleted contacts and
blocked domains are never imported again. Optionally set `LEADFORGE_MAX_AGE_DAYS` to skip
leads older than that many days. Reruns can safely recheck the full verified export. Postroom
tags new records `leadforge` and skips existing, ignored, or suppressed addresses. The import
records no consent and creates no campaigns or recipients.

Manual trigger: `workflow_dispatch` with `max_domains` (300) and
`batch_size` (30). Each job crawls 8 sites at once (`WORKERS`). Concurrency group `leadforge`, no cancel-in-progress. This repo needs
only `contents: read`: all writes go to the data repo through its deploy key.

| Job | Timeout | What it does |
|---|---|---|
| `test` *(added)* | 10 min | Runs the offline unit tests. Nothing harvests if they fail. |
| `prepare` | 10 min | Fails with a clear message if `DATA_REPO`, `DATA_REPO_SSH_KEY` or `ARTIFACT_PASSPHRASE` is missing. Checks out the data repo, `--plan` (drop done domains, cap, split), outputs only the batch numbers and the data commit SHA. |
| `run` | 90 min × batch | Matrix, max-parallel 10, fail-fast off. Checks out the data repo **at that same SHA** and re-plans, so every job gets the identical split without the domain list ever being uploaded. Informational self-test, `--budget-minutes 75`, masked logs. Results are tarred and encrypted (AES-256-CBC, PBKDF2 200k) before `out-<n>` is uploaded with `always()`. |
| `publish` | 15 min | Unless cancelled: decrypt `out-*`, merge into the data repo's `out/`, dedupe, sort, rewrite `done.txt` and `new-leads.csv`, commit `[skip ci]`, `pull --rebase --autostash`, push to the data repo. No changes means exit 0 with no commit. |

Worst case for one batch: 75 min budget + at most ~3 min of HTTP + 8 min of SMTP for the
last domain stays under the 90 min job timeout. The default 30 domains per batch, 8 at a
time, normally finishes in 3 to 5 minutes; 300 domains fill all 10 parallel jobs in one wave.

Speed history: run #3 (100 domains, 3 batches, one site at a time) took 21.5 min. A site
takes about 20 s (12 requests at 1 per 2 s), but 13 of 100 sites asked for a 10 s
`Crawl-delay` and took 90 to 100 s each, which was 44% of all crawl time. Crawling several
sites at once hides that wait without making any single site busier.

## Private data repo setup

Why the extra steps: in a public repo, **artifacts and logs are public**, not only the
code. The design keeps three things out of view: the target list (stays in the private
repo), the results (encrypted artifacts, pushed only to the private repo) and domain names
(masked in logs).

1. **Create the data repo** (private), e.g. `you/leadforge-data`, with this layout:

   ```
   domains.txt      one domain per line (format: domains.example.txt)
   out/             created by the first publish
   ```

2. **Create a deploy key** (an SSH key that opens only that one repo):

   ```bash
   ssh-keygen -t ed25519 -N "" -C leadforge-bot -f leadforge_deploy
   ```

   * Data repo → Settings → Deploy keys → Add: paste `leadforge_deploy.pub`, tick
     **Allow write access**.
   * Code repo → Settings → Secrets and variables → Actions → **Secret**
     `DATA_REPO_SSH_KEY`: paste the private key `leadforge_deploy` (whole file).
   * Delete both local files afterwards.

   A deploy key beats a personal access token here: if it leaks, the attacker reaches one
   repo, not your account.

3. **Secrets** in the code repo:

   | Secret | Required | Value |
   |---|---|---|
   | `DATA_REPO_SSH_KEY` | yes | private deploy key from step 2 |
   | `ARTIFACT_PASSPHRASE` | yes | long random string, e.g. `openssl rand -base64 32`. Keep a copy if you want to decrypt artifacts by hand. |
   | `SOCKS5_PROXY` | no | `user:pass@host:port`. Without it runs are harvest-only. |

4. **Variables** in the code repo:

   | Variable | Required | Value |
   |---|---|---|
   | `DATA_REPO` | yes | `owner/name` of the data repo |
   | `LEADFORGE_CONTACT_URL` | recommended | a page that explains the crawler and how to opt out. Defaults to the code repo URL. |
   | `LEADFORGE_HELO`, `LEADFORGE_MAIL_FROM` | with a proxy | see [CLI](#cli) |

5. Actions → leadforge → **Run workflow** with a small `max_domains` (e.g. 5) and check the
   data repo for a new commit.

Decrypting an artifact by hand:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:ARTIFACT_PASSPHRASE \
  -in out-001.tgz.enc | tar -xzf -
```

**Simpler alternative:** make the code repo itself private and skip all of this. Private
repos get 2,000 free Actions minutes a month (Free plan). A rough estimate for 300 domains a
week is ~650 minutes a month, but measure your first runs before relying on that.

## Before you run this in a public repo

The brief targets a public repo for unlimited minutes. Two consequences you should weigh:

1. **The CSVs are personal data.** Names, titles, guessed work emails and phone numbers of
   identifiable people. Under GDPR and India's DPDP Act, publicly available does not mean
   free to republish. That is why results go only to the private data repo. What remains
   visible in the public repo: the code, run timings, row counts, and hashed domain labels
   in logs. Run metadata is also visible to anyone, so do not put real names into commit
   messages or workflow inputs.
2. **GitHub's terms for Actions** restrict using runners for work unrelated to building,
   testing, deploying or publishing the repository's software. A lead-harvesting
   job may fall outside that. Check the current GitHub Terms for Additional Products before
   relying on it.

## Legal position

This is not legal advice.

* **security.txt** and **public git metadata** are the cleanest sources: the operator
  published them precisely so people can make contact. LeadForge treats `security.txt`
  contacts as role mailboxes, not people.
* **Company websites** are read politely (robots.txt, low rate, honest User-Agent). That
  still does not create consent to market to the people listed.
* **LinkedIn**: automated scraping breaches its terms of service. LeadForge does not do
  it. It only records LinkedIn URLs that the company's own pages link to, and never opens
  them. (Older rows from the removed ContactOut collector may also hold one.)
* **Apollo and ContactOut web apps**: automated use breaches their terms. Since 1.6.0
  LeadForge does not touch them at all; it uses official APIs only.
* **Google search results**: scraping SERPs breaches Google's terms. Use Google's official
  search API instead. LeadForge does neither.
* **SMTP RCPT probing** is a grey area. Some operators treat it as abuse and blocklist the
  source IP. Keep the rates low (the defaults are) and use an IP you are accountable for.

## What it does not do downstream

LeadForge produces lists. It does **not** handle:

* suppression lists or opt-outs / unsubscribe handling,
* CAN-SPAM, GDPR, PECR or DPDP requirements for outreach (sender identity, physical
  address, working opt-out link in the footer, lawful basis, notices, retention, erasure
  requests),
* sending email of any kind.

Those obligations sit with whatever system you use to send.

## Conservative choices made (where the brief was silent)

* robots.txt: `*` and `LeadForge` groups merged; 401/403 and 5xx treated as "disallow
  all"; other 4xx as "allow all" (RFC 9309). Every redirect hop counts against the
  per-domain cap and is robots-checked. Redirects that leave the domain are not followed.
* Obfuscated emails (`name [at] example.com`) are **not** decoded: people who obfuscate are
  asking not to be harvested. Off-domain emails are dropped.
* Role list is the brief's 8 plus common shared mailboxes (`security`, `privacy`, `contact`,
  `hello`, `noreply`, `dpo`, `grievance`, …). Every `security.txt` contact is a role.
* Phones: a person row gets a number only with node, block or document binding. Role rows no
  longer get the site's first number; company lines go to `company.csv` instead.
* A landline tied to a name but **with no extension** is tier D, not C: it is most likely a
  switchboard that rings anyone.
* `company.csv` holds C rows only and `unbound.csv` holds D rows only.
* A number shared by several people, or with another person's number between it and the
  name, loses its binding. Job titles and abbreviations ("Assistant Registrar", "AR HR") are
  not accepted as names.
* Numbers in free text are read as the site's country (`.in` → India, `.com` → US first,
  then India). Indian parsing of text on a non-`.in` site needs `+91` or "India" on the page.
* Names found next to a phone but with no email stay `name_only`; no email is guessed for them.
* IndiaMART / TradeIndia: the IndiaMART call-forwarding (PNS) numbers are typed `forwarding`
  and land in D; the platform's own helpline and its Organization numbers are dropped; a
  seller number found only in page code, not printed on the page, has no binding.
* Registry: only NPPES is implemented, and only an exact match of the normalised
  organisation name (or a "doing business as" name). Other registries are not built.
* numverify is optional and off by default. It tries HTTPS first and uses HTTP only with
  `NUMVERIFY_ALLOW_HTTP=1`. Lookups are cached so the same number is never asked twice.
* Tenders, directories and registry are opt-in; the default is the company's own site and
  PDFs, the cleanest sources.
* `review.csv` rows and anything beyond 25 people per domain are never SMTP-probed.
* An SMTP 5xx mentioning block, spam, policy, RBL and similar is treated as "we are
  blocked" (`unverified`), not as `invalid`.
* No MX record means `name_only`. LeadForge does not fall back to probing the A record.
* MX and DMARC lookups (plain DNS, no SMTP) also run in harvest-only mode, to fill the
  `dmarc` column and detect `name_only`.
* The merge keeps the earliest row on duplicates and never upgrades a status.
* A `test` job gates the pipeline, and `--plan` and `--merge-from` were added so the
  workflow logic is testable Python instead of inline shell.
* TLS certificates are always verified.
* The company finder never adds anything by itself: it pre-selects the best matches up to the
  number you asked for, and only **Add** writes to `domains.txt`. It skips government sites and
  consumer chains by default, and skips any domain without a mail server.
* Team size is a filter, not a hard rule: companies whose size is unknown are kept unless you
  untick "Keep companies whose size is unknown". AI sizes are estimates for the whole
  organisation, not one office.
* Crawling runs 8 sites at a time by default and never raises the per-site request rate.
* Enrichment (`--enrich`) is opt-in by key: with no key it does nothing. It defaults to the
  free plan sizes (50 Hunter credits a month), counts by calendar month in UTC, never
  requests phone numbers or personal emails (each would cost extra credits and is personal
  data), and runs on the PC rather than in public GitHub Actions so keys and quota state stay
  private. Apollo's people API was removed in 1.5.0 because its free plan refuses people calls
  (checked with a free key on 2026-12-12).
* Browser collectors were removed in 1.6.0 rather than kept off by default: API sources only
  (Hunter, GetProspect, Lusha) for reliability and to stay within each tool's terms. Old rows
  and old state entries are kept and ignored, not deleted.
* Apollo company details (1.7.0) stay well under Apollo's free limits (150 a run, 500 a day,
  against 200 an hour and 600 a day), are skipped with `--no-credits` because Apollo does not
  say in its answers whether a lookup uses credits, store nothing when Apollo matches a
  different company, and go to their own `company-info.csv`. Since 1.8.0 Apollo's company
  number can fill a lead row's `company_phone` column; nothing else from Apollo changes a lead row.
* The company phone line (1.8.0) goes into its own `company_phone` columns, never into `phone`,
  so a switchboard or a shared mobile is never presented as a person's direct number, and the
  "has a mobile" filter on the dashboard still counts only tier A and B. A row of a company with
  no usable number keeps whatever it had. The publish job now installs `requirements.txt`
  because the pick needs `phonenumbers`.
* The API email check (1.9.0) is a free third-party service, which the original brief did not
  foresee: it was added because the PC with port 25 was a dependency. It stays inside the free
  plan (100 checks a day, one account), sends addresses only, asks about each address once,
  tries 3 guesses per person instead of the SMTP check's 6 to save checks, changes nothing when
  the service cannot tell, and does nothing without a key. `verify.yml` is available for manual
  verification. The daily workflow runs the same check after enrichment.
* GetProspect and Lusha (added in 1.4.0) use their official APIs, not their web apps,
  because both free plans include API access. Their caps sit under the free plans (see
  [Free API enrichment](#free-api-enrichment)), they reveal 1 person per company, never ask
  for phone numbers, keep only work emails on the company's domain, and Lusha is skipped
  entirely with `--no-credits` because its search is billed.

## Tests

`tests/test_phones.py` has 29 phone tests: Indian mobile vs landline, US numbers never
mobile without a carrier lookup, extensions, WhatsApp, the three bindings, the 300-character
PDF window, tier rules (D never in `people.csv`, C only without A/B), carrier promote and
demote, cache expiry, dedupe order, `--only`, the budget check before each PDF, the
acceptance cases (switchboard gives C, Indian mobile in the same node gives A, D only in
`unbound.csv`, a second run makes zero HTTP requests), directories, tenders, the registry
and header migration.

`tests/test_units.py` (pytest) has 47 tests covering security.txt parsing, robots
matching, pattern order per locale, role detection, name/title scoring, catch-all caching,
greylist retries, valid/catch-all splitting, CSV dedupe and merge, `new-leads.csv` deltas,
verify-only mode (companies checked side by side), skipping dead DNS servers, log masking, proxy parsing, batching, resume, and an offline end-to-end harvest. An autouse
fixture makes any socket connect or DNS lookup fail the test, so CI provably runs with zero
network access.

`tests/test_enrich.py` has 16 tests for `--enrich`, all against a fake HTTP session (no
network): Hunter format mapping and re-guessing (verified rows untouched), masked-surname
matching, key files, the key sent only in a header, Hunter's live balance and monthly cap,
`--no-credits` making no Hunter calls, provider emails replacing guesses, a missing key or
corrupt state file being harmless, and the removed Apollo people API staying gone: the old
`--apollo-*` people flags are rejected, and a state file from before 1.5.0 still loads with its
old data kept.

`tests/test_companyinfo.py` covers Apollo company details against a fake HTTP session (no
network): one row per company with long fields trimmed, the key only in a header and never
logged, another company's answer not stored, the refresh window, the per-run and daily caps,
stopping when Apollo's headers say the hour is nearly used, 401 / 403 / 429 / 5xx stopping
Apollo for the run, a refresh replacing the old row, spreadsheet formulas neutralised, a CLI
run with only an Apollo key making company calls only, and `--no-apollo` / `--no-credits`
skipping it.

`tests/test_company_phone.py` has 13 tests for the company phone line: an Indian landline
beating an Indian mobile and keeping `+91`, an Indian mobile kept when it is the only number,
a `.in` company preferring its Indian mobile over a foreign Apollo number, Apollo beating a
site mobile, a site main line beating Apollo, the home country following Apollo for an Indian
company on `.com`, contact pages first, named landlines and premium numbers skipped, old
headers upgraded, the person's `phone` left alone, the publish merge filling `people.csv` and
`new-leads.csv`, formula cells rejected, and the `--company-phones` flag.

`tests/test_freeapis.py` covers the GetProspect and Lusha clients against a fake HTTP
session (no network): search filtered to the company's domain, one reveal per company with
format learning, phone numbers and personal emails dropped, the key sent only in a header
and never logged, `--no-credits` (GetProspect searches only, Lusha skipped), zero credits,
HTTP 402, short versus plan-limit 429s, GetProspect's "searching" retry, Lusha's low daily
window, the daily and monthly search caps, a CLI run with only these two keys, the state
kept under `collect`, a hidden surname guessed when the format needs only the initial, and a
revealed email replacing an earlier guess.

`tests/test_quota.py` covers `--quota` with fake clients (no network): every source listed
(the email check API since 1.9.0),
no calls without keys, the Apollo row counted per day (paused at the daily cap, what is left
taken from the last run's headers, key problems shown as errors), no browser rows, zero credits and
reached caps shown as used up, Lusha's daily stop shown as paused, errors reported without
the key, read-only state, and the one-line `QUOTA_JSON` output with keys redacted.

`tests/test_apiverify.py` has 27 tests for the API email check against fakes (no network): the
key sent only as a parameter and never in an error, HTTP 401 / 402 / 403 / 429 / 5xx and a
low-credit answer stopping the service, the key check using the free sandbox, a valid answer
filling `valid.csv`, the next guess tried and the confirmed format going first for colleagues,
all guesses rejected clearing the address, a published address asked once, an accept-all answer
settling the company for one check and being remembered, a catch-all row promoted, the order
(unverified, greylist, catch-all), each address asked once unless `--retry-unverified`, unclear
answers and missing mail servers changing nothing, the daily allowance and run cap, logs and
the state file holding no addresses, the CLI without a key, and the quota row.

## Roadmap

Ideas in rough priority order. None are built yet.

1. **Suppression list**: `suppress.txt` in the data repo (emails, domains, or people who
   opted out), applied at merge so they never reappear. Needed before any real outreach.
2. **Refresh**: re-crawl domains older than N days (e.g. 90) and re-verify, marking people
   who disappeared from the site as `left`, instead of keeping them forever.
3. **Failure alerts**: open an issue in the data repo when a batch fails or a run finds 0
   rows.
4. **CRM export**: a `--export hubspot|csv` format from `new-leads.csv`.
5. **Better extraction**: per-site fixes for common CMS team-page layouts, measured against
   a small labelled sample.
6. **Data retention**: delete rows older than a set age, to match a retention policy.

## Research assistant and US register

- **Research assistant** (`dashboard/src/research.js`, `research.py`): your own AI assistant sees
  the open work, takes items, hands in results and starts its own company searches with one limited key
  (Settings, Research assistant). The key cannot read, change or delete leads. It chooses its own batch size
  and can resume a batch that broke off; a cap of 2,000 items a day only stops a runaway loop. `research.py --apply` opens every link; an address counts as published only
  when it stands on the page, and it still goes through the email check. Two staff addresses that agree
  teach the company's format. Verified rows are never changed. A page that only tests its visitor
  (CAPTCHA) or is built by scripts proves nothing, so its claim is kept as `email=reported`. Leads of a closed
  organisation and people from old pages are marked in `source` (`stale=closed`, `stale=2019`), never deleted.
  `--queue` refills the work list; it leaves out Postroom opt-outs, finished work and people the assistant found itself.
- **Searches for new companies** (`company_searches` in `research.py`): four in every run, one per helper, before any other work.
  The list fills itself: about 1,750 searches in a fixed order, large cities first; of four, two are US healthcare, one is US
  manufacturing, one is India. A search that still found two or more new companies returns, the others rest for 90 days.
  The smaller cities are in `places.csv`, made from [GeoNames](https://www.geonames.org/) (CC BY 4.0).
- **published.csv**: accept-all companies where the person's own address is on a public page. Postroom
  tags these contacts `published`, apart from the checked ones.
- **US register** (`register.py`): decision-makers from the free NPPES NPI Registry, 500 new ones a day
  in `register.csv`. Names, job titles and phone numbers, no email addresses. It also looks up the name a clinic uses in public,
  so a website is accepted under that name too.
- The dashboard starts `.github/workflows/research.yml` when results wait, when the list runs low, and once a day.
