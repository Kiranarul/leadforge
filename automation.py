"""Run the dashboard's company finder from the hosted LeadForge workflow."""

import os
import sys
from datetime import date
from urllib.parse import urlsplit

import requests


US_REGIONS = (
    "New York City, United States", "Boston, United States", "Chicago, United States",
    "Houston, United States", "Los Angeles, United States", "Philadelphia, United States",
    "Atlanta, United States", "Seattle, United States", "San Francisco, United States",
    "Dallas, United States", "Miami, United States", "Washington, D.C., United States",
    "Phoenix, United States", "Denver, United States", "Minneapolis, United States",
    "San Diego, United States",
)
IN_REGIONS = (
    "Mumbai, India", "Bengaluru, India", "Hyderabad, India", "Chennai, India",
    "Pune, India", "Delhi, India", "Ahmedabad, India", "Kolkata, India",
)
REGIONS = US_REGIONS + IN_REGIONS
DAILY_COMPANIES = 150
PRIORITY_SIZES = ("11-50", "51-200", "201-1000", "1001+")


def default_profile():
    return {
        "seller": "Infinitesol",
        "offering": "Vulnerability assessment and penetration testing (VAPT)",
        "industry": "Healthcare",
        "regions": list(REGIONS),
        "region_mode": "pair_us_india",
        "regions_per_run": 2,
        "sizes": list(PRIORITY_SIZES),
        "size_unknown": True,
        "min_fit": 4,
        "sources": {"map": True, "wikidata": True, "ai": True},
        "skip_chains": True,
        "skip_gov": True,
        "daily_companies": DAILY_COMPANIES,
    }


def daily_limit(profile=None):
    raw = (os.environ.get("LEADFORGE_DAILY_COMPANIES") or "").strip()
    if raw:
        return max(1, min(int(raw), 500))
    val = (profile or {}).get("daily_companies", DAILY_COMPANIES)
    return max(1, min(int(val), 500))


def daily_regions(today=None):
    ordinal = (today or date.today()).toordinal()
    return [US_REGIONS[ordinal % len(US_REGIONS)], IN_REGIONS[ordinal % len(IN_REGIONS)]]


def pick_regions(profile=None, today=None):
    p = profile or default_profile()
    regions = [str(r).strip() for r in (p.get("regions") or []) if str(r).strip()]
    if not regions:
        return daily_regions(today)
    ordinal = (today or date.today()).toordinal()
    mode = p.get("region_mode") or "pair_us_india"
    per_run = max(1, min(int(p.get("regions_per_run") or 2), len(regions), 6))
    if mode == "pair_us_india":
        us = [r for r in regions if any(k in r.lower() for k in ("united states", "usa"))]
        other = [r for r in regions if r not in us]
        if us and other:
            picked = [us[ordinal % len(us)], other[ordinal % len(other)]]
            return picked[:per_run] if per_run == 1 else picked
    if mode == "all":
        start = ordinal % len(regions)
        ordered = regions[start:] + regions[:start]
        return ordered[:min(len(ordered), max(per_run, 4), 6)]
    start = (ordinal * per_run) % len(regions)
    ordered = regions[start:] + regions[:start]
    return ordered[:per_run]


def _size_rank(size, preferred=PRIORITY_SIZES):
    if size in preferred:
        return 0
    return 1 if not size or size == "unknown" else 2


def rank_domains(candidates, min_fit=4, sizes=PRIORITY_SIZES, size_unknown=True):
    preferred = tuple(sizes) if sizes else PRIORITY_SIZES
    eligible = []
    for row in candidates:
        if row.get("status") != "new" or not row.get("mail") or (row.get("fit") or 0) < min_fit:
            continue
        sz = row.get("size")
        if sizes:
            if sz and sz != "unknown" and sz not in sizes:
                continue
            if (not sz or sz == "unknown") and not size_unknown:
                continue
        eligible.append(row)
    eligible.sort(key=lambda row: (_size_rank(row.get("size"), preferred), -(row.get("fit") or 0),
                                   -(row.get("locations") or 0), row.get("domain") or ""))
    return [row["domain"] for row in eligible if row.get("domain")]


def discover(session, region, max_add=DAILY_COMPANIES, profile=None):
    if max_add <= 0:
        return 0
    p = {**default_profile(), **(profile or {})}
    raw_sources = p.get("sources") or {}
    sources_cfg = {
        "map": raw_sources.get("map", True) is not False,
        "wikidata": raw_sources.get("wikidata", True) is not False,
        "ai": raw_sources.get("ai", True) is not False,
    }
    if not any(sources_cfg.values()):
        sources_cfg["map"] = True
    search = session("plan", {
        "seller": p.get("seller", "Infinitesol"),
        "offering": p.get("offering") or "Vulnerability assessment and penetration testing (VAPT)",
        "industry": p.get("industry") or "Healthcare",
        "region": region,
        "count": max(40, min(500, int(max_add))),
        "sources": sources_cfg,
        "sizes": list(p.get("sizes") or []),
        "size_unknown": p.get("size_unknown", True) is not False,
        "skip_chains": p.get("skip_chains", True) is not False,
        "skip_gov": p.get("skip_gov", True) is not False,
    })["search"]
    search_id = {"id": search["id"]}
    enabled_sources = tuple(s for s in ("wikidata", "map", "ai") if sources_cfg[s])
    failures = []
    for source in enabled_sources:
        try:
            session("source", {**search_id, "source": source})
        except (RuntimeError, requests.RequestException):
            failures.append(source)
            print(f"Company discovery source unavailable: {source}")
    if len(failures) == len(enabled_sources):
        raise RuntimeError("All company discovery sources failed")

    for step in ("check", "score"):
        for _ in range(30):
            result = session(step, search_id)
            if result.get("error"):
                raise RuntimeError(f"Finder {step} failed")
            if result["remaining"] == 0:
                break
        else:
            raise RuntimeError(f"Finder {step} did not finish within its request budget")

    candidates = session("search", params=search_id)["candidates"]
    domains = rank_domains(
        candidates,
        min_fit=int(p.get("min_fit") or 4),
        sizes=p.get("sizes") or [],
        size_unknown=p.get("size_unknown", True) is not False,
    )[:max_add]
    added = session("add", {**search_id, "domains": domains})["added"] if domains else 0
    session("finish", {**search_id, "note": f"Scheduled discovery added {added} companies."})
    print(f"Scheduled discovery added {added} companies for {region}.")
    return added


def add_backlog(session, room, profile):
    """Companies found by earlier searches that fit this run's filters, best first."""
    min_fit = int(profile.get("min_fit") or 4)
    rows = session("backlog", params={"min_fit": min_fit})["candidates"]
    wanted = rank_domains(rows, min_fit=min_fit, sizes=profile.get("sizes") or [], size_unknown=profile.get("size_unknown", True) is not False)
    wanted = list(dict.fromkeys(wanted))[:max(0, room)]
    search_of = {}
    for row in rows:
        search_of.setdefault(row["domain"], row["search_id"])
    groups = {}
    for domain in wanted:
        groups.setdefault(search_of[domain], []).append(domain)
    added = 0
    for search_id, domains in groups.items():
        added += session("add", {"id": search_id, "domains": domains})["added"]
    print(f"Backlog added {added} companies found by earlier searches.")
    return added


def fetch_profile(http, url, schedule_id=""):
    params = {"id": schedule_id} if schedule_id else None
    response = http.get(f"{url}/api/automation/schedule", params=params, timeout=30, allow_redirects=False)
    if response.status_code == 404:
        return default_profile()
    if response.status_code != 200:
        raise RuntimeError(f"Schedule config returned HTTP {response.status_code}")
    data = response.json()
    return {**default_profile(), **(data if isinstance(data, dict) else {})}


def main():
    url = os.environ.get("LEADFORGE_DASHBOARD_URL", "").rstrip("/")
    token = os.environ.get("FINDER_AUTOMATION_TOKEN", "")
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username or target.path or target.query or target.fragment or not token:
        print("Scheduled discovery requires the dashboard HTTPS origin and finder token.", file=sys.stderr)
        return 1

    schedule_id = (os.environ.get("LEADFORGE_SCHEDULE_ID") or "").strip()
    with requests.Session() as http:
        http.headers["Authorization"] = f"Bearer {token}"
        try:
            profile = fetch_profile(http, url, schedule_id)
            limit = daily_limit(profile)
        except (RuntimeError, requests.RequestException, ValueError) as error:
            print(str(error), file=sys.stderr)
            return 1

        def call(operation, body=None, *, params=None):
            response = http.request("GET" if body is None else "POST", f"{url}/api/automation/finder/{operation}",
                                    json=body, params=params, timeout=110, allow_redirects=False)
            if response.status_code != 200:
                raise RuntimeError(f"Finder {operation} returned HTTP {response.status_code}")
            return response.json()

        regions = pick_regions(profile)
        added_total = 0
        errors = 0
        first_cap = max(1, limit - min(limit // 3, 50)) if (len(regions) > 1 and profile.get("region_mode") == "pair_us_india") else limit
        for index, region in enumerate(regions):
            remaining = limit - added_total
            if remaining <= 0:
                break
            cap = min(remaining, first_cap) if index == 0 else remaining
            try:
                added_total += discover(call, region, max_add=cap, profile=profile)
            except (RuntimeError, requests.RequestException, ValueError, KeyError) as error:
                errors += 1
                print(f"Finder warning for {region}: {error}", file=sys.stderr)
        # Not enough new companies today: take the best ones that earlier searches found but never added.
        if added_total < limit:
            try:
                added_total += add_backlog(call, limit - added_total, profile)
            except (RuntimeError, requests.RequestException, ValueError, KeyError) as error:
                print(f"Finder backlog warning: {error}", file=sys.stderr)
        if errors == len(regions) and not added_total:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
