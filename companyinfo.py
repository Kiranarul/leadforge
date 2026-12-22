"""Company details from Apollo's free API (organizations/enrich), added in 1.7.0.

Apollo's free plan refuses people search and email reveal through the API, but it does answer
company lookups by domain (checked with a free key on 2026-12-15). The answer has firmographic
facts: name, industry, staff size, revenue band, founding year, address, main phone, LinkedIn
company page, website, keywords and technologies used. No people, no personal data.

The rows go to out/company-info.csv, one row per company domain. That file is separate from
company.csv, which holds switchboard phone numbers (tier C) found by the crawl.

Limits on the free plan, read from Apollo's response headers: 50 calls a minute, 200 an hour,
600 a day. LeadForge stays under them: 1.5 s between calls, at most 150 lookups per run and 500
a day, and it stops early when the headers say the hour or the day is almost used. A company is
looked up again only after the refresh window (default 90 days). The key comes from
APOLLO_API_KEY or the file named in APOLLO_API_KEY_FILE, is sent only in a header and is never
logged.
"""

from __future__ import annotations

import csv
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from enrich import ProviderStop, TIMEOUT, _Client, key_id, today

APOLLO_BASE = "https://api.apollo.io/api/v1"
KEY = "APOLLO_API_KEY"
FILE = "company-info.csv"
SOURCE = "apollo:organizations-enrich"
FIELDS = ["domain", "name", "industry", "employees", "founded", "revenue", "city", "state", "country",
          "address", "phone", "linkedin", "website", "keywords", "technologies", "description",
          "source", "checked_at"]
GAP_S = 1.5                 # free limit 50/min; this stays at 40/min
PER_RUN = 180               # free limit 200/hour (SPARE_HOUR leaves margin)
PER_DAY = 500               # free limit 600/day
SPARE_HOUR = 10             # stop when the hour window has this many calls or fewer left
SPARE_DAY = 20              # same for the day window
MAX_KEYWORDS = 10
MAX_TECH = 15
MAX_DESCRIPTION = 300


class ApolloOrg(_Client):
    """GET organizations/enrich?domain=… and the free auth/health check."""
    label = "Apollo"

    def __init__(self, key: str, session=None, sleep=time.sleep, clock=time.monotonic) -> None:
        super().__init__(key, session=session, sleep=sleep, clock=clock)
        self.limits: dict = {}

    def _get(self, path: str, params: dict | None = None):
        self._pace(GAP_S)
        self.calls += 1
        try:
            r = self.session.request("GET", APOLLO_BASE + path, params=params or {},
                                     headers={"X-Api-Key": self.key, "Accept": "application/json",
                                              "Cache-Control": "no-cache"}, timeout=TIMEOUT)
        except Exception as e:
            raise ProviderStop(f"network error ({type(e).__name__})") from None
        self._read_limits(getattr(r, "headers", {}) or {})
        if r.status_code == 401:
            raise ProviderStop("key refused (HTTP 401)")
        if r.status_code == 403:
            raise ProviderStop("the plan does not allow this call (HTTP 403)")
        if r.status_code == 429:
            raise ProviderStop("rate limit reached (HTTP 429); runs again later")
        if r.status_code in (400, 404, 422):
            return None
        if r.status_code >= 400:
            raise ProviderStop(f"server error (HTTP {r.status_code})")
        return self._json(r)

    def _read_limits(self, headers) -> None:
        names = {"x-24-hour-usage": "day_used", "x-rate-limit-24-hour": "day_limit",
                 "x-hourly-usage": "hour_used", "x-rate-limit-hourly": "hour_limit"}
        lower = {str(k).lower(): v for k, v in dict(headers).items()}
        for h, k in names.items():
            try:
                self.limits[k] = int(str(lower[h]).strip())
            except (KeyError, ValueError):
                pass

    def day_left(self) -> int | None:
        if "day_limit" in self.limits and "day_used" in self.limits:
            return max(0, self.limits["day_limit"] - self.limits["day_used"])
        return None

    def low(self) -> str | None:
        """Why to stop now, from the last response headers; None when there is room."""
        lim = self.limits
        if "hour_limit" in lim and "hour_used" in lim and lim["hour_limit"] - lim["hour_used"] <= SPARE_HOUR:
            return "hourly limit almost used; the rest runs next time"
        if "day_limit" in lim and "day_used" in lim and lim["day_limit"] - lim["day_used"] <= SPARE_DAY:
            return "daily limit almost used; the rest runs tomorrow"
        return None

    def check(self) -> None:
        """Free call: is the key accepted?"""
        data = self._get("/auth/health")
        if not data or data.get("is_logged_in") is False:
            raise ProviderStop("key refused")

    def lookup(self, domain: str) -> dict | None:
        data = self._get("/organizations/enrich", {"domain": domain})
        org = (data or {}).get("organization")
        return org if isinstance(org, dict) and org else None


# --------------------------------------------------------------------------
# Rows and file
# --------------------------------------------------------------------------
def _host(value: str) -> str:
    v = (value or "").strip().lower()
    for p in ("https://", "http://"):
        if v.startswith(p):
            v = v[len(p):]
    v = v.split("/", 1)[0].split(":", 1)[0]
    return v[4:] if v.startswith("www.") else v


def same_company(org: dict, domain: str) -> bool:
    """Apollo's primary domain (or website) must be the domain asked for, or a subdomain of it."""
    found = _host(org.get("primary_domain") or "") or _host(org.get("website_url") or "")
    return not found or found == domain or found.endswith("." + domain) or domain.endswith("." + found)


def _https(url: str) -> str:
    u = (url or "").strip()
    return "https://" + u[len("http://"):] if u.startswith("http://") else u


def _names(values, n: int) -> str:
    out = [str(v).strip() for v in (values or []) if isinstance(v, (str, int, float)) and str(v).strip()]
    return "; ".join(out[:n])


def org_row(domain: str, org: dict, day: str | None = None) -> dict:
    phone = org.get("sanitized_phone") or ((org.get("primary_phone") or {}).get("sanitized_number")) or ""
    desc = " ".join(str(org.get("short_description") or "").split())
    if len(desc) > MAX_DESCRIPTION:
        desc = desc[:MAX_DESCRIPTION - 1].rstrip() + "…"
    emp = org.get("estimated_num_employees")
    return {
        "domain": domain,
        "name": str(org.get("name") or "").strip(),
        "industry": str(org.get("industry") or "").strip(),
        "employees": str(int(emp)) if isinstance(emp, (int, float)) and emp > 0 else "",
        "founded": str(org.get("founded_year") or ""),
        "revenue": str(org.get("annual_revenue_printed") or org.get("organization_revenue_printed") or ""),
        "city": str(org.get("city") or ""),
        "state": str(org.get("state") or ""),
        "country": str(org.get("country") or ""),
        "address": str(org.get("raw_address") or ""),
        "phone": str(phone),
        "linkedin": _https(org.get("linkedin_url") or ""),
        "website": _https(org.get("website_url") or ""),
        "keywords": _names(org.get("keywords"), MAX_KEYWORDS),
        "technologies": _names(org.get("technology_names"), MAX_TECH),
        "description": desc,
        "source": SOURCE,
        "checked_at": day or today(),
    }


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return [{k: (r.get(k) or "") for k in FIELDS} for r in csv.DictReader(fh)]


def write_rows(lf, path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, FIELDS, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for r in sorted(rows, key=lambda r: r.get("domain") or ""):
            w.writerow({k: lf.sanitize_cell(k, r.get(k, "")) for k in FIELDS})
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# State (inside out/enrich-state.json, section "apollo_org")
# --------------------------------------------------------------------------
def section(state) -> dict:
    s = state.data.setdefault("apollo_org", {})
    for k in ("checked", "days"):
        if not isinstance(s.get(k), dict):
            s[k] = {}
    return s


def used_today(state) -> int:
    s = state.data.get("apollo_org") if isinstance(state.data.get("apollo_org"), dict) else {}
    try:
        return int(((s.get("days") or {}).get(today())) or 0)
    except (TypeError, ValueError):
        return 0


def checked_recently(state, domain: str, refresh_days: int) -> bool:
    when = section(state)["checked"].get(domain)
    if not when:
        return False
    try:
        d = datetime.strptime(when, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return datetime.now(timezone.utc) - d < timedelta(days=refresh_days)


@dataclass
class Options:
    refresh_days: int = 90
    max_lookups: int = PER_RUN
    per_day: int = PER_DAY
    budget_s: float | None = None


def run(lf, out_dir, domains: list[str], opts: Options, client: ApolloOrg | list[ApolloOrg], state,
        log=print, clock=time.monotonic) -> dict:
    """Look up companies not checked recently (rotating across one or more Apollo keys) and write company-info.csv."""
    out = Path(out_dir)
    path = out / FILE
    start = clock()
    sec = section(state)
    day = today()
    for d in sorted(sec["days"])[:-7]:
        sec["days"].pop(d, None)
    clients = [c for c in (client if isinstance(client, (list, tuple)) else [client]) if c is not None]
    multi = len(clients) > 1
    by_key = sec.setdefault("by_key", {})
    if not isinstance(by_key, dict):
        by_key = {}
        sec["by_key"] = by_key
    active = []
    for idx, c in enumerate(clients, 1):
        lbl = f"Apollo #{idx}" if multi else "Apollo"
        kid = key_id(getattr(c, "key", "") or f"apollo-{idx}")
        if kid not in by_key or not isinstance(by_key.get(kid), dict):
            if not multi and not by_key:
                by_key[kid] = {"days": dict(sec["days"]), "limits": dict(sec.get("limits") or {})}
            else:
                by_key[kid] = {"days": {}, "limits": {}}
        ks = by_key[kid]
        if not isinstance(ks.get("days"), dict):
            ks["days"] = {}
        for d in sorted(ks["days"])[:-7]:
            ks["days"].pop(d, None)
        used_k = int(ks["days"].get(day) or 0)
        if not multi and len(by_key) == 1:
            used_k = max(used_k, int(sec["days"].get(day) or 0))
            ks["days"][day] = used_k
        room = max(0, min(opts.max_lookups, opts.per_day - used_k))
        if room > 0:
            active.append([c, lbl, ks, 0, room])
    counts = {"lookups": 0, "found": 0, "not_found": 0, "other_company": 0}
    stops: list[str] = []
    todo = [d for d in domains if not checked_recently(state, d, opts.refresh_days)]
    total_room = sum(item[4] for item in active)
    log(f"Apollo company details: {len(todo)} compan(ies) to look up, room for {total_room} today"
        + (f" across {len(active)} key(s)." if multi else "."))
    rows = {r["domain"]: r for r in read_rows(path) if r.get("domain")}
    changed = False
    for d in todo:
        if not active:
            break
        if opts.budget_s is not None and clock() - start > opts.budget_s:
            stops.append("Apollo: time budget used; the rest runs next time")
            break
        while active:
            c, lbl, ks, used_run, max_run = active[0]
            if used_run >= max_run:
                active.pop(0)
                continue
            try:
                org = c.lookup(d)
            except ProviderStop as e:
                stops.append(f"{lbl}: {e}")
                if c.limits:
                    ks["limits"] = dict(c.limits, date=day)
                    sec["limits"] = dict(c.limits, date=day)
                active.pop(0)
                continue
            counts["lookups"] += 1
            active[0][3] = used_run + 1
            ks["days"][day] = int(ks["days"].get(day) or 0) + 1
            sec["days"][day] = int(sec["days"].get(day) or 0) + 1
            sec["checked"][d] = day
            if c.limits:
                ks["limits"] = dict(c.limits, date=day)
                sec["limits"] = dict(c.limits, date=day)
            if org is None:
                counts["not_found"] += 1
            elif not same_company(org, d):
                counts["other_company"] += 1          # Apollo matched another company: not stored
            else:
                rows[d] = org_row(d, org, day)
                counts["found"] += 1
                changed = True
            if counts["lookups"] % 10 == 0:
                if changed:
                    write_rows(lf, path, list(rows.values()))
                state.save()
            log(f"PROGRESS {counts['lookups']}/{min(len(todo), total_room)}")
            why = c.low()
            if why:
                stops.append(f"{lbl}: {why}")
                active.pop(0)
            break
    if changed:
        write_rows(lf, path, list(rows.values()))
    state.save()
    counts["stops"] = stops
    return counts
