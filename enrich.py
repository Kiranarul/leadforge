"""Optional enrichment through the free Hunter.io quota, plus the shared enrichment state and merge.

Runs as its own pass over the out/ directory (`leadforge.py --enrich`), after a harvest and
before the email check, on one machine at a time (the PC agent runs it inside
verify-local.ps1). It never runs inside the parallel GitHub jobs, so the monthly quotas are
counted in one place: out/enrich-state.json in the private data repo.

* Hunter Domain Search (1 credit when it returns something): the company's email format
  ("{first}.{last}") and up to 10 addresses Hunter has seen on the web.

GetProspect and Lusha live in freeapis.py and run through the shared people pass in collect.py;
both reuse State, Result and merge() from here. Apollo's people API was removed in 1.5.0 (its free
plan refuses people search and email reveal) and the browser collectors in 1.6.0. Apollo's free
company lookup (company details, no people) lives in companyinfo.py since 1.7.0.

The key comes from HUNTER_API_KEY, or from a file named in HUNTER_API_KEY_FILE. It is never
logged. Every call is paced well under the free plan's rate limits, and the provider stops for
the run on the first sign of a quota or key problem.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

HUNTER_BASE = "https://api.hunter.io/v2"
STATE_FILE = "enrich-state.json"

HUNTER_FREE_CREDITS = 50            # free plan, per month (the live balance from /account wins)
HUNTER_GAP_S = 1.0                  # free limit 15/s; one a second is plenty
TIMEOUT = (5, 30)


PROVIDER_ENV_NAMES = (
    "HUNTER_API_KEY",
    "GETPROSPECT_API_KEY",
    "LUSHA_API_KEY",
    "APOLLO_API_KEY",
    "QUICKEMAILVERIFICATION_API_KEY",
)
DASHBOARD_KEY_MAP = {
    "hunter": "HUNTER_API_KEY",
    "getprospect": "GETPROSPECT_API_KEY",
    "lusha": "LUSHA_API_KEY",
    "apollo": "APOLLO_API_KEY",
    "quickemailverification": "QUICKEMAILVERIFICATION_API_KEY",
}


# ------------------------------------------------------------------ what a lead is worth
IT_RE = re.compile(r"\b(cio|ciso|cto)\b|chief (information|technology|digital|security|privacy)|information (technology|security|systems)|cyber|data protection|"
                   r"(head|director|manager|vp|vice president|lead)\b[^|]{0,20}\btechnology", re.I)
IT_WORD = re.compile(r"\bI\.?T\b\.?")
NOT_IT = re.compile(r"marketing|robotic|digital health|medical director|professor|faculty|culture|innovation|business school|psychiatry|academy|ventures", re.I)
STALE_RE = re.compile(r"; stale=(closed|20\d\d)")        # the company may have closed, or the evidence is this old


def is_it(title: str) -> bool:
    t = title or ""
    return bool((IT_RE.search(t) or IT_WORD.search(t)) and not NOT_IT.search(t))


def key_id(key: str) -> str:
    """Stable non-reversible fingerprint for per-key quota state (never stores plaintext)."""
    return hashlib.sha256((key or "").strip().encode("utf-8")).hexdigest()[:12]


def parse_keys(raw: str) -> list[str]:
    """Parse one or more keys from JSON array, newlines, commas, semicolons, or spaces."""
    text = (raw or "").strip()
    if not text:
        return []
    items: list[str] = []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                items = [str(x).strip() for x in loaded if isinstance(x, (str, int, float))]
        except ValueError:
            items = []
    if not items:
        for line in text.splitlines():
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            for part in re.split(r"[,;\s]+", clean):
                token = part.strip()
                if token and not token.startswith("#"):
                    items.append(token)
    out: list[str] = []
    seen: set[str] = set()
    for token in items:
        if token and token not in seen:
            seen.add(token)
            out.append(token)
    return out


def _read_key_file(path: str) -> list[str]:
    p = (path or "").strip()
    if not p:
        return []
    try:
        return parse_keys(Path(p).read_text(encoding="utf-8"))
    except OSError:
        return []


def load_keys(name: str, extra_keys: list[str] | None = None, extra_files: list[str] | None = None) -> list[str]:
    """Load all unique keys for NAME from NAME, NAME_FILE, NAME+S, NAME+S_FILE, NAME_2..N, and extras."""
    found: list[str] = []
    plural = name + "S"
    found.extend(parse_keys(os.environ.get(name, "")))
    found.extend(_read_key_file(os.environ.get(name + "_FILE", "")))
    found.extend(parse_keys(os.environ.get(plural, "")))
    found.extend(_read_key_file(os.environ.get(plural + "_FILE", "")))
    pattern = re.compile(rf"^{re.escape(name)}_(\d+)(_FILE)?$")
    numbered: list[tuple[int, bool, str]] = []
    for env_name, env_val in os.environ.items():
        m = pattern.match(env_name)
        if m:
            numbered.append((int(m.group(1)), bool(m.group(2)), env_val))
    for _, is_file, val in sorted(numbered, key=lambda x: (x[0], x[1])):
        found.extend(_read_key_file(val) if is_file else parse_keys(val))
    for path in extra_files or []:
        found.extend(_read_key_file(path))
    for k in extra_keys or []:
        found.extend(parse_keys(k))
    out: list[str] = []
    seen: set[str] = set()
    for k in found:
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def load_key(name: str) -> str:
    """First configured key for NAME, or empty string when none is set."""
    keys = load_keys(name)
    return keys[0] if keys else ""


def fetch_dashboard_keys(log=None, timeout: int = 15) -> dict[str, list[str]]:
    """Fetch enabled API keys stored in the LeadForge dashboard, purely in memory."""
    raw_url = (os.environ.get("LEADFORGE_DASHBOARD_URL") or "").strip().rstrip("/")
    if not raw_url:
        return {}
    parsed = urlsplit(raw_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment:
        return {}
    auto_tok = (os.environ.get("FINDER_AUTOMATION_TOKEN") or "").strip()
    agent_tok = (os.environ.get("LEADFORGE_AGENT_TOKEN") or "").strip()
    if not agent_tok:
        agent_file = (os.environ.get("LEADFORGE_AGENT_TOKEN_FILE") or "").strip()
        if agent_file:
            try:
                agent_tok = Path(agent_file).read_text(encoding="utf-8").strip()
            except OSError:
                agent_tok = ""
    if auto_tok:
        endpoint, method, token = f"{raw_url}/api/automation/keys", "GET", auto_tok
    elif agent_tok:
        endpoint, method, token = f"{raw_url}/api/agent/keys", "POST", agent_tok
    else:
        return {}
    try:
        import requests
        resp = requests.request(method, endpoint, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                                timeout=timeout, allow_redirects=False)
        if resp.status_code == 404:
            return {}
        if resp.status_code != 200:
            if log:
                log(f"Dashboard keys unavailable (HTTP {resp.status_code}); using local/env keys only.")
            return {}
        body = resp.json()
    except Exception:
        if log:
            log("Dashboard keys unreachable; using local/env keys only.")
        return {}
    raw_keys = (body.get("keys") if isinstance(body, dict) and isinstance(body.get("keys"), dict) else body) if isinstance(body, dict) else {}
    out: dict[str, list[str]] = {}
    for slug, env_name in DASHBOARD_KEY_MAP.items():
        vals = raw_keys.get(slug) if isinstance(raw_keys, dict) else None
        if vals is None and isinstance(raw_keys, dict):
            vals = raw_keys.get(env_name)
        if isinstance(vals, list):
            cleaned = [str(v).strip() for v in vals if isinstance(v, str) and v.strip()]
            if cleaned:
                out[env_name] = cleaned
    return out


def load_all_keys(names: tuple[str, ...] = PROVIDER_ENV_NAMES, log=None) -> dict[str, list[str]]:
    """Merge local env/file keys with enabled dashboard keys (deduplicated, in order)."""
    dash = fetch_dashboard_keys(log=log)
    return {name: load_keys(name, extra_keys=dash.get(name)) for name in names}


def month_key(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def size_tiers(out_dir: str | Path) -> dict[str, int]:
    """Rank domains from company-info.csv: 0 for 11+ staff, 1 unknown, 2 for 1-10."""
    path = Path(out_dir) / "company-info.csv"
    if not path.exists():
        return {}
    tiers: dict[str, int] = {}
    try:
        with path.open(newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                domain = (row.get("domain") or "").strip().lower()
                raw = (row.get("employees") or "").strip()
                if not domain or not raw.isdigit():
                    continue
                tiers[domain] = 0 if int(raw) >= 11 else 2
    except OSError:
        return {}
    return tiers


# --------------------------------------------------------------------------
# State: monthly usage, what was searched, learned patterns, collector state
# --------------------------------------------------------------------------
class State:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        data = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
        if not isinstance(data, dict):
            data = {}
        self.data = {
            "version": 1,
            "usage": data.get("usage") if isinstance(data.get("usage"), dict) else {},
            "hunter": {"searched": {}},
            "patterns": data.get("patterns") if isinstance(data.get("patterns"), dict) else {},
            "collect": data.get("collect") if isinstance(data.get("collect"), dict) else {},  # collect.py
        }
        src = data.get("hunter") if isinstance(data.get("hunter"), dict) else {}
        if isinstance(src.get("searched"), dict):
            self.data["hunter"]["searched"] = src["searched"]
        # Files written before 1.5.0 can hold an "apollo" section (the removed Apollo API) and
        # apollo_credits / apollo_searches usage. They are kept as they are and never added to.
        if isinstance(data.get("apollo"), dict):
            self.data["apollo"] = data["apollo"]
        # Apollo company details (companyinfo.py, 1.7.0): a separate section, never mixed with the above.
        if isinstance(data.get("apollo_org"), dict):
            self.data["apollo_org"] = data["apollo_org"]

    def usage(self, month: str | None = None) -> dict:
        u = self.data["usage"].setdefault(month or month_key(), {})
        for k in ("hunter_credits", "hunter_searches"):
            u.setdefault(k, 0)
        return u

    def hunter_key_usage(self, kid: str, single_legacy: bool = False, month: str | None = None) -> dict:
        u = self.usage(month)
        by_key = u.setdefault("by_key", {})
        if not isinstance(by_key, dict):
            by_key = {}
            u["by_key"] = by_key
        if kid not in by_key:
            seed_c = u["hunter_credits"] if (single_legacy and not by_key) else 0
            seed_s = u["hunter_searches"] if (single_legacy and not by_key) else 0
            by_key[kid] = {"hunter_credits": seed_c, "hunter_searches": seed_s}
        entry = by_key[kid]
        entry.setdefault("hunter_credits", 0)
        entry.setdefault("hunter_searches", 0)
        return entry

    def searched_recently(self, provider: str, domain: str, refresh_days: int) -> bool:
        when = self.data[provider]["searched"].get(domain)
        if not when:
            return False
        try:
            d = datetime.strptime(when, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        return datetime.now(timezone.utc) - d < timedelta(days=refresh_days)

    def mark_searched(self, provider: str, domain: str) -> None:
        self.data[provider]["searched"][domain] = today()

    def pattern(self, domain: str) -> str | None:
        p = self.data["patterns"].get(domain)
        return p.get("pattern") if isinstance(p, dict) else None

    def set_pattern(self, domain: str, pattern: str, source: str) -> None:
        self.data["patterns"][domain] = {"pattern": pattern, "source": source, "date": today()}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------
# HTTP clients
# --------------------------------------------------------------------------
class ProviderStop(Exception):
    """The provider cannot be used any more this run (quota, key, limits, outage)."""


class _Client:
    gap_s = 1.0

    def __init__(self, key: str, session=None, sleep=time.sleep, clock=time.monotonic) -> None:
        if session is None:
            import requests
            session = requests.Session()
        self.key = key
        self.session = session
        self.sleep = sleep
        self.clock = clock
        self._last = -1e9
        self.calls = 0

    def _pace(self, gap: float) -> None:
        wait = self._last + gap - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last = self.clock()

    @staticmethod
    def _json(r) -> dict:
        try:
            data = r.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}


class Hunter(_Client):
    def _get(self, path: str, params: dict) -> tuple[dict, object]:
        for attempt in (1, 2):
            self._pace(HUNTER_GAP_S)
            self.calls += 1
            try:
                r = self.session.request("GET", HUNTER_BASE + path, params=params,
                                         headers={"X-API-KEY": self.key, "Accept": "application/json"},
                                         timeout=TIMEOUT)
            except Exception as e:
                raise ProviderStop(f"network error ({type(e).__name__})") from None
            if r.status_code == 403 and attempt == 1:      # Hunter: 403 = too many requests per second
                self.sleep(2)
                continue
            if r.status_code == 429:
                raise ProviderStop("monthly quota used up (HTTP 429)")
            if r.status_code == 401:
                raise ProviderStop("key refused (HTTP 401)")
            if r.status_code in (400, 422):
                return {"_bad_request": True}, r
            if r.status_code >= 400:
                raise ProviderStop(f"server error (HTTP {r.status_code})")
            return self._json(r), r
        raise ProviderStop("rate limit reached")    # pragma: no cover

    def remaining(self) -> int | None:
        """Search credits left this month according to Hunter (free call)."""
        data, _ = self._get("/account", {})
        req = ((data.get("data") or {}).get("requests") or {})
        for k in ("credits", "searches"):
            v = (req.get(k) or {}).get("remaining")
            if isinstance(v, (int, float)):
                return int(v)
        return None

    def domain_search(self, domain: str) -> tuple[dict, float]:
        data, r = self._get("/domain-search", {"domain": domain, "limit": 10})
        if data.get("_bad_request"):
            return {}, 0.0
        body = data.get("data") or {}
        used = (r.headers.get("X-Credits-Used") or "").strip()
        try:
            credits = float(used)
        except ValueError:
            credits = 1.0 if (body.get("emails") or body.get("pattern")) else 0.0
        return body, credits


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def hunter_pattern_key(pattern: str | None, patterns: dict) -> str | None:
    """Map Hunter's "{f}{last}" to LeadForge's pattern name by rendering a sample name."""
    if not pattern or not isinstance(pattern, str):
        return None
    sample = {"first": "john", "last": "smith", "f": "j", "l": "s"}

    def sub(m):
        return sample.get(m.group(1), "\x00")
    local = re.sub(r"\{(\w+)\}", sub, pattern.strip().lower())
    if "\x00" in local or "{" in local:
        return None
    for key, fn in patterns.items():
        if fn("john", "smith") == local:
            return key
    return None


def obfuscated_matches(obf: str, last: str, fold) -> bool:
    """Some sources hide surnames as "Do***e". Does a known surname fit that mask?"""
    o, l = fold(obf or "").strip(), fold(last or "").strip()
    if not o or not l:
        return False
    if "*" not in o:
        return o == l
    pre, suf = o.split("*", 1)[0], o.rsplit("*", 1)[1]
    return len(l) >= len(pre) + len(suf) and l.startswith(pre) and l.endswith(suf)


@dataclass
class Options:
    hunter_credits: int = HUNTER_FREE_CREDITS
    hunter_max_searches: int = 50
    refresh_days: int = 90
    spend_credits: bool = True
    budget_s: float | None = None


@dataclass
class Result:
    new: list = field(default_factory=list)          # (target, row)
    patterns: dict = field(default_factory=dict)     # domain -> pattern learned this run
    counts: dict = field(default_factory=dict)
    stops: list = field(default_factory=list)

    def bump(self, k: str, n: int | float = 1) -> None:
        self.counts[k] = self.counts.get(k, 0) + n


# --------------------------------------------------------------------------
# The pass
# --------------------------------------------------------------------------
def _domain_rows(rows: list[dict]) -> dict[str, list[dict]]:
    by: dict[str, list[dict]] = {}
    for r in rows:
        d = (r.get("domain") or "").strip().lower()
        if d:
            by.setdefault(d, []).append(r)
    return by


def hunter_rows(lf, domain: str, body: dict, company: str) -> list[tuple[str, dict]]:
    out = []
    stamp = lf.utc_now()
    for e in body.get("emails") or []:
        if not isinstance(e, dict):
            continue
        email = (e.get("value") or "").strip().lower()
        if not email or not lf.email_in_domain(email, domain):
            continue
        conf = e.get("confidence") if isinstance(e.get("confidence"), (int, float)) else 50
        src = f"hunter:domain-search; email=hunter:{int(conf)}"
        first, last = (e.get("first_name") or "").strip(), (e.get("last_name") or "").strip()
        title = (e.get("position") or "").strip()
        if e.get("type") == "generic" or lf.is_role(email):
            out.append(("people", lf.make_row(email=email, company=company, domain=domain, status="role",
                                              confidence=1.0, source=src, found_at=stamp)))
            continue
        row = lf.make_row(email=email, first=first, last=last, title=title, company=company, domain=domain,
                          linkedin=lf.normalize_linkedin(e.get("linkedin") or ""), status="unverified",
                          confidence=round(max(0.5, min(conf / 100, 0.95)), 2), source=src, found_at=stamp)
        out.append(("people" if first and last else "review", row))
    return out


def run(lf, out_dir: str | Path, domains: list[str], opts: Options, hunter: Hunter | list[Hunter] | None,
        state: State, log=print, clock=time.monotonic) -> Result:
    """Search Hunter (rotating across one or more keys) and learn email formats; returns rows to merge."""
    out = Path(out_dir)
    res = Result()
    start = clock()
    existing = []
    for name in ("people.csv", "review.csv", "catchall.csv"):
        existing += lf.read_csv_rows(out / name)
    by_domain = _domain_rows(existing)
    usage = state.usage()

    def named(d):
        return [r for r in by_domain.get(d, []) if r.get("first") and r.get("last") and "*" not in r["last"]]

    def company_of(d, fallback=""):
        for r in by_domain.get(d, []):
            if r.get("company"):
                return r["company"]
        return fallback or lf.default_company(d)

    def has_pattern(d):
        if state.pattern(d):
            return True
        return any("email=published" in (r.get("source") or "") and lf.infer_pattern(
            r.get("first") or "", r.get("last") or "", (r.get("email") or "").split("@")[0]) for r in named(d))

    def out_of_time():
        return opts.budget_s is not None and clock() - start > opts.budget_s

    # Companies with 11+ staff and fewest named people first: that is where the APIs add most.
    tiers = size_tiers(out)
    order = sorted(domains, key=lambda d: (tiers.get(d.lower(), 1), len(named(d)), d))

    hunters = [h for h in (hunter if isinstance(hunter, (list, tuple)) else [hunter]) if h is not None]
    # ---- Hunter: email format + addresses seen on the web (1 credit per search with results)
    if hunters and opts.spend_credits:
        multi = len(hunters) > 1
        active: list[tuple[int, Hunter, str, dict, float, int]] = []
        for idx, h in enumerate(hunters, 1):
            label = f"Hunter #{idx}" if multi else "Hunter"
            kid = key_id(h.key)
            k_usage = state.hunter_key_usage(kid, single_legacy=not multi)
            try:
                live = h.remaining()
            except ProviderStop as e:
                res.stops.append(f"{label}: {e}")
                continue
            left = min(opts.hunter_credits - k_usage["hunter_credits"], live if live is not None else 10 ** 9)
            if left < 1:
                res.stops.append(f"{label}: monthly credits exhausted")
                continue
            active.append((idx, h, label, k_usage, left, 0))
        todo = [d for d in order if not state.searched_recently("hunter", d, opts.refresh_days)]
        todo.sort(key=lambda d: (has_pattern(d), tiers.get(d.lower(), 1), len(named(d)), d))
        total_left = sum(max(0, int(item[4])) for item in active)
        total_cap = opts.hunter_max_searches * max(1, len(active))
        log(f"Hunter: {total_left} credit(s) usable across {len(active)} key(s), {len(todo)} compan(ies) not searched yet.")
        searches = 0
        for d in todo:
            if not active or out_of_time():
                break
            while active:
                idx, h, label, k_usage, left, k_searches = active[0]
                if left < 1 or k_searches >= opts.hunter_max_searches:
                    active.pop(0)
                    continue
                try:
                    body, credits = h.domain_search(d)
                except ProviderStop as e:
                    res.stops.append(f"{label}: {e}")
                    active.pop(0)
                    continue
                searches += 1
                k_searches += 1
                left -= credits
                active[0] = (idx, h, label, k_usage, left, k_searches)
                k_usage["hunter_credits"] = round(k_usage["hunter_credits"] + credits, 2)
                k_usage["hunter_searches"] += 1
                usage["hunter_credits"] = round(usage["hunter_credits"] + credits, 2)
                usage["hunter_searches"] += 1
                res.bump("hunter_searches")
                res.bump("hunter_credits", credits)
                state.mark_searched("hunter", d)
                key = hunter_pattern_key(body.get("pattern"), lf.PATTERNS)
                if key:
                    state.set_pattern(d, key, "hunter")
                    res.patterns[d] = key
                rows = hunter_rows(lf, d, body, company_of(d, body.get("organization") or ""))
                res.new += rows
                res.bump("hunter_rows", len(rows))
                state.save()
                log(f"[{lf.dlabel(d)}] hunter: {len(rows)} address(es)" + (", email format found" if key else ""))
                log(f"PROGRESS {searches}/{min(len(todo), total_cap)}")
                break

    state.save()
    return res


# --------------------------------------------------------------------------
# Merge into the CSVs
# --------------------------------------------------------------------------
def regress_pattern(lf, row: dict, pattern: str, mail_domain: str = "") -> bool:
    """Re-guess a guessed row's email with a newly learned format. True when it changed.
    `mail_domain`: staff addresses use another domain than the website."""
    mail = mail_domain or row["domain"]
    src = row.get("source") or ""
    m = lf.GUESSED_RE.search(src)
    if not m or (m.group(1) == pattern and (row.get("email") or "").endswith("@" + mail)) or not row.get("first") or not row.get("last") or "*" in row["last"]:
        return False
    cands = lf.permutations(row["first"], row["last"], mail, pattern)
    if not cands:
        return False
    row["source"] = src[:m.start()] + f"email=guessed:{pattern}" + src[m.end():]
    if cands[0] != (row.get("email") or ""):
        row["email"] = cands[0]
        row["verified_at"] = ""
    return True


def merge(lf, out_dir: str | Path, res: Result, patterns: dict) -> dict:
    """Apply new rows and learned formats to people/review/catchall/new-leads, atomically."""
    out = Path(out_dir)
    files = {n: lf.read_csv_rows(out / n) for n in ("people.csv", "review.csv", "catchall.csv")}
    counts = {"added": 0, "updated": 0, "reguessed": 0}

    # 1. A learned format improves every guessed address at that company that is not settled yet.
    for name, rows in files.items():
        for r in rows:
            d = (r.get("domain") or "").lower()
            if d in patterns and r.get("status") in ("unverified", "catchall"):
                if regress_pattern(lf, r, patterns[d]):
                    counts["reguessed"] += 1

    by_email, by_name = {}, {}
    for name, rows in files.items():
        for r in rows:
            if r.get("email"):
                by_email.setdefault(r["email"].strip().lower(), (name, r))
            if r.get("first") and r.get("last"):
                k = (lf.name_key(r["first"]), lf.name_key(r["last"]), (r.get("domain") or "").lower())
                by_name.setdefault(k, (name, r))

    fresh = []
    for target, row in res.new:
        email = (row.get("email") or "").lower()
        if email and email in by_email:
            _, old = by_email[email]
            for k in ("title", "linkedin", "first", "last", "found_at"):
                if not old.get(k) and row.get(k):
                    old[k] = row[k]
            continue
        k = (lf.name_key(row.get("first") or ""), lf.name_key(row.get("last") or ""), row["domain"].lower())
        hit = by_name.get(k) if row.get("first") and row.get("last") and "*" not in row["last"] else None
        if hit:
            name, old = hit
            better = bool(email) and any(f"email={p}:" in row["source"] for p in ("apollo", "hunter", "contactout", "getprospect", "lusha"))
            if better and old.get("status") in ("unverified", "name_only", "catchall", "") \
                    and "email=published" not in (old.get("source") or ""):
                old.update(email=row["email"], status="unverified", verified_at="",
                           source=(old.get("source") or "") + "; " + row["source"],
                           confidence=f"{max(float(old.get('confidence') or 0), float(row['confidence'])):.2f}")
                for f in ("title", "linkedin"):
                    if not old.get(f) and row.get(f):
                        old[f] = row[f]
                if name != "people.csv":
                    files[name].remove(old)
                    files["people.csv"].append(old)
                    by_name[k] = ("people.csv", old)
                by_email[email] = ("people.csv", old)
                counts["updated"] += 1
            continue
        dest = "people.csv" if target == "people" else "review.csv"
        files[dest].append(row)
        if email:
            by_email[email] = (dest, row)
        if row.get("first") and row.get("last"):
            by_name.setdefault(k, (dest, row))
        if dest == "people.csv":
            fresh.append(row)
        counts["added"] += 1

    # valid.csv is untouched: enrichment never creates or edits a verified row.
    for name, rows in files.items():
        lf.write_csv_atomic(out / name, sorted(lf.dedupe_rows(rows), key=lf.sort_key))
    if fresh:
        new_path = out / lf.NEW_FILE
        rows = lf.read_csv_rows(new_path) + fresh
        lf.write_csv_atomic(new_path, sorted(lf.dedupe_rows(rows), key=lf.sort_key))
    return counts
