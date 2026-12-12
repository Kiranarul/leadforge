"""Optional enrichment through free API quotas: Apollo.io and Hunter.io.

Runs as its own pass over the out/ directory (`leadforge.py --enrich`), after a harvest and
before the email check, on one machine at a time (the PC agent runs it inside
verify-local.ps1). It never runs inside the parallel GitHub jobs, so the monthly quotas are
counted in one place: out/enrich-state.json in the private data repo.

* Apollo People API Search (free, 0 credits): who works at the company in a senior role.
  It returns the first name, the first and last letters of the last name, the title and
  whether Apollo has an email. No emails.
* Apollo bulk_match (1 credit per person found, 0 when nothing is found): the full name,
  work email and LinkedIn URL of chosen people. Personal emails and phone numbers are
  never requested (a phone costs 8 credits).
* Hunter Domain Search (1 credit when it returns something): the company's email format
  ("{first}.{last}") and up to 10 addresses Hunter has seen on the web.

Keys come from APOLLO_API_KEY / HUNTER_API_KEY, or from a file named in APOLLO_API_KEY_FILE /
HUNTER_API_KEY_FILE. They are never logged. Every call is paced well under the free plan's
rate limits, and each provider stops for the run on the first sign of a quota or key problem.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

APOLLO_BASE = "https://api.apollo.io/api/v1"
HUNTER_BASE = "https://api.hunter.io/v2"
STATE_FILE = "enrich-state.json"

APOLLO_FREE_CREDITS = 75            # free plan, per month
HUNTER_FREE_CREDITS = 50            # free plan, per month (the live balance from /account wins)
APOLLO_SENIORITIES = ("owner", "founder", "c_suite", "partner", "vp", "head", "director")
APOLLO_PER_PAGE = 25
APOLLO_GAP_S = 1.5                  # free search limit 50/min; this stays at 40/min
APOLLO_BULK_GAP_S = 3.5             # free bulk limit 20/min; this stays at about 17/min
HUNTER_GAP_S = 1.0                  # free limit 15/s; one a second is plenty
RETRY_AFTER_MAX_S = 90              # a 429 that asks for a longer wait ends the provider's run
TIMEOUT = (5, 30)
REVEAL_BATCH = 10                   # bulk_match maximum
MAX_SEARCH_ROWS_PER_DOMAIN = 10     # hidden-surname rows written to review.csv per company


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


# --------------------------------------------------------------------------
# State: monthly usage, what was searched, who was revealed, learned patterns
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
            "apollo": {"searched": {}, "revealed": {}},
            "hunter": {"searched": {}},
            "patterns": data.get("patterns") if isinstance(data.get("patterns"), dict) else {},
            "collect": data.get("collect") if isinstance(data.get("collect"), dict) else {},  # collect.py
        }
        for prov, keys in (("apollo", ("searched", "revealed")), ("hunter", ("searched",))):
            src = data.get(prov) if isinstance(data.get(prov), dict) else {}
            for k in keys:
                if isinstance(src.get(k), dict):
                    self.data[prov][k] = src[k]

    def usage(self, month: str | None = None) -> dict:
        u = self.data["usage"].setdefault(month or month_key(), {})
        for k in ("apollo_credits", "apollo_searches", "hunter_credits", "hunter_searches"):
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

    def revealed(self, person_id: str) -> bool:
        return person_id in self.data["apollo"]["revealed"]

    def mark_revealed(self, person_id: str) -> None:
        self.data["apollo"]["revealed"][person_id] = today()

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


class Apollo(_Client):
    def __init__(self, key: str, session=None, sleep=time.sleep, clock=time.monotonic) -> None:
        super().__init__(key, session, sleep, clock)
        self.low_quota = False          # set when the hourly or daily window is almost used up

    def _call(self, path: str, params=None, body=None, gap: float = APOLLO_GAP_S) -> dict:
        for attempt in (1, 2):
            self._pace(gap)
            self.calls += 1
            try:
                r = self.session.request(
                    "POST", APOLLO_BASE + path, params=params, json=body if body is not None else {},
                    headers={"x-api-key": self.key, "Content-Type": "application/json",
                             "Accept": "application/json", "Cache-Control": "no-cache"},
                    timeout=TIMEOUT)
            except Exception as e:                      # never log the message: it can hold the URL
                raise ProviderStop(f"network error ({type(e).__name__})") from None
            for h in ("x-hourly-requests-left", "x-24-hour-requests-left"):
                v = (r.headers.get(h) or "").strip()
                if v.isdigit() and int(v) <= 2:
                    self.low_quota = True
            if r.status_code == 429:
                wait = (r.headers.get("retry-after") or "").strip()
                wait_s = int(wait) if wait.isdigit() else 60
                if attempt == 1 and wait_s <= RETRY_AFTER_MAX_S:
                    self.sleep(wait_s + 1)
                    continue
                raise ProviderStop("rate limit reached (HTTP 429); the rest waits for the next run")
            if r.status_code in (401, 403):
                msg = str(self._json(r).get("error") or "")[:120]
                if "free plan" in msg.lower():
                    raise ProviderStop("this key is on Apollo's free plan, whose API has no people "
                                       "search or email reveal (paid plans only); Apollo skipped")
                raise ProviderStop(f"key refused or endpoint not on this plan (HTTP {r.status_code})"
                                   + (f": {msg}" if msg else ""))
            if r.status_code == 422 or r.status_code == 400:
                msg = str(self._json(r).get("error") or "")[:120]
                if "credit" in msg.lower():
                    raise ProviderStop("out of credits")
                raise ProviderStop(f"request rejected (HTTP {r.status_code})" + (f": {msg}" if msg else ""))
            if r.status_code >= 400:
                raise ProviderStop(f"server error (HTTP {r.status_code})")
            return self._json(r)
        raise ProviderStop("rate limit reached")    # pragma: no cover

    def search(self, domain: str, titles: list[str] | None = None) -> list[dict]:
        """People at the company in senior roles. Free: no credits."""
        params = [("q_organization_domains_list[]", domain), ("page", 1), ("per_page", APOLLO_PER_PAGE)]
        if titles:
            params += [("person_titles[]", t) for t in titles] + [("include_similar_titles", "true")]
        else:
            params += [("person_seniorities[]", s) for s in APOLLO_SENIORITIES]
        data = self._call("/mixed_people/api_search", params=params)
        return [p for p in (data.get("people") or []) if isinstance(p, dict)]

    def reveal(self, ids: list[str]) -> tuple[list[dict], int]:
        """Work email and full name for up to 10 Apollo person ids. Costs credits."""
        params = {"reveal_personal_emails": "false", "reveal_phone_number": "false"}
        data = self._call("/people/bulk_match", params=params,
                          body={"details": [{"id": i} for i in ids[:REVEAL_BATCH]]}, gap=APOLLO_BULK_GAP_S)
        if str(data.get("status") or "success").lower() not in ("success", ""):
            msg = str(data.get("error_message") or data.get("error_code") or "")[:120]
            if "credit" in msg.lower():
                raise ProviderStop("out of credits")
            raise ProviderStop("bulk match failed" + (f": {msg}" if msg else ""))
        matches = [m for m in (data.get("matches") or []) if isinstance(m, dict)]
        credits = data.get("credits_consumed")
        if not isinstance(credits, int):
            credits = sum(1 for m in matches if m.get("email") or m.get("last_name"))
        return matches, credits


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
    """Apollo hides surnames as "Do***e". Does a known surname fit that mask?"""
    o, l = fold(obf or "").strip(), fold(last or "").strip()
    if not o or not l:
        return False
    if "*" not in o:
        return o == l
    pre, suf = o.split("*", 1)[0], o.rsplit("*", 1)[1]
    return len(l) >= len(pre) + len(suf) and l.startswith(pre) and l.endswith(suf)


def person_rank(p: dict, senior_re, title_re) -> tuple:
    title = p.get("title") or ""
    return (0 if p.get("has_email") else 1, 0 if senior_re.search(title) else 1,
            0 if title_re.search(title) else 1, (p.get("first_name") or "").lower())


@dataclass
class Options:
    apollo_credits: int = APOLLO_FREE_CREDITS
    apollo_reveals_per_domain: int = 2
    apollo_max_searches: int = 150
    apollo_titles: list = field(default_factory=list)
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
                                              confidence=1.0, source=src)))
            continue
        row = lf.make_row(email=email, first=first, last=last, title=title, company=company, domain=domain,
                          linkedin=lf.normalize_linkedin(e.get("linkedin") or ""), status="unverified",
                          confidence=round(max(0.5, min(conf / 100, 0.95)), 2), source=src)
        out.append(("people" if first and last else "review", row))
    return out


def run(lf, out_dir: str | Path, domains: list[str], opts: Options, apollo: Apollo | None,
        hunter: Hunter | None, state: State, log=print, clock=time.monotonic) -> Result:
    """Search, reveal and learn patterns; returns the rows to merge. Saves state as it goes."""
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

    # Companies with the fewest named people first: that is where the APIs add most.
    order = sorted(domains, key=lambda d: (len(named(d)), d))

    # ---- Hunter: email format + addresses seen on the web (1 credit per search with results)
    if hunter is not None and opts.spend_credits:
        try:
            live = hunter.remaining()
        except ProviderStop as e:
            res.stops.append(f"Hunter: {e}")
            live = 0
        left = min(opts.hunter_credits - usage["hunter_credits"], live if live is not None else 10 ** 9)
        todo = [d for d in order if not state.searched_recently("hunter", d, opts.refresh_days)]
        todo.sort(key=lambda d: (has_pattern(d), len(named(d)), d))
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

    # ---- Apollo: free people search, then reveal a few per company with free credits
    if apollo is not None:
        credits_left = opts.apollo_credits - usage["apollo_credits"] if opts.spend_credits else 0
        todo = [d for d in order if not state.searched_recently("apollo", d, opts.refresh_days)]
        total = min(len(todo), opts.apollo_max_searches)
        log(f"Apollo: {max(0, credits_left)} credit(s) usable this month, {len(todo)} compan(ies) not searched yet.")
        for i, d in enumerate(todo[:opts.apollo_max_searches], 1):
            if out_of_time() or apollo.low_quota:
                if apollo.low_quota:
                    res.stops.append("Apollo: hourly or daily request limit almost used; the rest waits for the next run")
                break
            try:
                found = apollo.search(d, opts.apollo_titles)
            except ProviderStop as e:
                res.stops.append(f"Apollo: {e}")
                break
            usage["apollo_searches"] += 1
            res.bump("apollo_searches")
            state.mark_searched("apollo", d)
            known = named(d)
            fresh = []
            for p in found:
                if not p.get("id") or not (p.get("first_name") or "").strip():
                    continue
                f = lf.name_key(p["first_name"])
                if any(lf.name_key(r["first"]) == f and obfuscated_matches(
                        p.get("last_name_obfuscated") or "", r["last"], lf.ascii_fold) for r in known):
                    res.bump("apollo_already_known")
                    continue
                fresh.append(p)
            fresh.sort(key=lambda p: person_rank(p, lf.SENIOR_RE, lf.TITLE_RE))
            company = company_of(d, ((found[0].get("organization") or {}).get("name") if found else "") or "")
            pattern = state.pattern(d) or res.patterns.get(d)

            picks = []
            if credits_left > 0:
                picks = [p for p in fresh if p.get("has_email") and not state.revealed(p["id"])]
                picks = picks[:max(0, min(opts.apollo_reveals_per_domain, credits_left, REVEAL_BATCH))]
            revealed_ids = set()
            if picks:
                try:
                    matches, credits = apollo.reveal([p["id"] for p in picks])
                except ProviderStop as e:
                    res.stops.append(f"Apollo: {e}")
                    credits_left = 0
                    matches, credits = [], 0
                for p in picks if matches or credits else []:
                    state.mark_revealed(p["id"])
                    revealed_ids.add(p["id"])
                credits_left -= credits
                usage["apollo_credits"] += credits
                res.bump("apollo_credits", credits)
                for m in matches:
                    row = apollo_row(lf, d, m, company, pattern)
                    if row:
                        res.new.append(row)
                        res.bump("apollo_revealed")
            # Everyone not revealed: a name to look at, and a guess when the format needs no surname.
            written = 0
            for p in fresh:
                if p["id"] in revealed_ids or written >= MAX_SEARCH_ROWS_PER_DOMAIN:
                    continue
                res.new.append(search_row(lf, d, p, company, pattern))
                res.bump("apollo_names")
                written += 1
            state.save()
            log(f"[{lf.dlabel(d)}] apollo: {len(found)} senior people, {len(fresh)} new, "
                f"{len(revealed_ids)} revealed")
            log(f"PROGRESS {i}/{total}")
    state.save()
    return res


def apollo_row(lf, domain: str, m: dict, company: str, pattern: str | None) -> tuple[str, dict] | None:
    first, last = (m.get("first_name") or "").strip(), (m.get("last_name") or "").strip()
    email = (m.get("email") or "").strip().lower()
    org = m.get("organization") or {}
    company = org.get("name") or company
    title = (m.get("title") or "").strip()
    linkedin = lf.normalize_linkedin(m.get("linkedin_url") or "")
    status = (m.get("email_status") or "").strip().lower() or "unknown"
    if email and not lf.email_in_domain(email, domain):
        email = ""                       # a different company's address: do not attach it here
    if email:
        conf = 0.9 if status == "verified" else 0.75
        return ("people", lf.make_row(email=email, first=first, last=last, title=title, company=company,
                                      domain=domain, linkedin=linkedin, status="unverified", confidence=conf,
                                      source=f"apollo:bulk_match; email=apollo:{status}"))
    if first and last:                   # full name but no email: guess it like a website name
        cands = lf.permutations(first, last, domain, pattern)
        how = f"guessed:{pattern or lf.pattern_order(domain)[0]}"
        return ("people", lf.make_row(email=cands[0] if cands else "", first=first, last=last, title=title,
                                      company=company, domain=domain, linkedin=linkedin,
                                      status="unverified" if cands else "name_only", confidence=0.7,
                                      source=f"apollo:bulk_match; email={how}"))
    return None


def search_row(lf, domain: str, p: dict, company: str, pattern: str | None) -> tuple[str, dict]:
    first = (p.get("first_name") or "").strip()
    masked = (p.get("last_name_obfuscated") or "").strip()
    title = (p.get("title") or "").strip()
    f = lf.name_key(first)
    initial = lf.name_key(masked[:1]) if masked else ""
    local = f if pattern == "first" else (f + initial if pattern == "firstl" and initial else "")
    if local and not lf.is_role(local):
        # The format needs only the first name (and initial), so no credit is needed.
        return ("people", lf.make_row(email=f"{local}@{domain}", first=first, last=masked, title=title,
                                      company=company, domain=domain, status="unverified", confidence=0.6,
                                      source=f"apollo:search; email=pattern:{pattern} (surname hidden)"))
    return ("review", lf.make_row(first=first, last=masked, title=title, company=company, domain=domain,
                                  status="name_only", confidence=0.5,
                                  source="apollo:search; surname hidden, revealing costs 1 Apollo credit"
                                         + ("" if p.get("has_email") else "; Apollo has no email")))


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
            for k in ("title", "linkedin", "first", "last"):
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
