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
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

HUNTER_BASE = "https://api.hunter.io/v2"
STATE_FILE = "enrich-state.json"

HUNTER_FREE_CREDITS = 50            # free plan, per month (the live balance from /account wins)
HUNTER_GAP_S = 1.0                  # free limit 15/s; one a second is plenty
TIMEOUT = (5, 30)


def load_key(name: str) -> str:
    """Key from NAME or from the file named in NAME_FILE. Empty when neither is set."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    path = os.environ.get(name + "_FILE", "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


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


def run(lf, out_dir: str | Path, domains: list[str], opts: Options, hunter: Hunter | None,
        state: State, log=print, clock=time.monotonic) -> Result:
    """Search Hunter and learn email formats; returns the rows to merge. Saves state as it goes."""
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

    # ---- Hunter: email format + addresses seen on the web (1 credit per search with results)
    if hunter is not None and opts.spend_credits:
        try:
            live = hunter.remaining()
        except ProviderStop as e:
            res.stops.append(f"Hunter: {e}")
            live = 0
        left = min(opts.hunter_credits - usage["hunter_credits"], live if live is not None else 10 ** 9)
        todo = [d for d in order if not state.searched_recently("hunter", d, opts.refresh_days)]
        todo.sort(key=lambda d: (has_pattern(d), tiers.get(d.lower(), 1), len(named(d)), d))
        searches = 0
        log(f"Hunter: {max(0, int(left))} credit(s) usable this month, {len(todo)} compan(ies) not searched yet.")
        for d in todo:
            if left < 1 or searches >= opts.hunter_max_searches or out_of_time():
                break
            try:
                body, credits = hunter.domain_search(d)
            except ProviderStop as e:
                res.stops.append(f"Hunter: {e}")
                break
            searches += 1
            left -= credits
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
            log(f"PROGRESS {searches}/{min(len(todo), opts.hunter_max_searches)}")

    state.save()
    return res


# --------------------------------------------------------------------------
# Merge into the CSVs
# --------------------------------------------------------------------------
def regress_pattern(lf, row: dict, pattern: str) -> bool:
    """Re-guess a guessed row's email with a newly learned format. True when it changed."""
    src = row.get("source") or ""
    m = lf.GUESSED_RE.search(src)
    if not m or m.group(1) == pattern or not row.get("first") or not row.get("last") or "*" in row["last"]:
        return False
    cands = lf.permutations(row["first"], row["last"], row["domain"], pattern)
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
