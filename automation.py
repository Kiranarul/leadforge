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


def daily_limit():
    raw = (os.environ.get("LEADFORGE_DAILY_COMPANIES") or "").strip()
    if not raw:
        return DAILY_COMPANIES
    return max(1, min(int(raw), 500))


def daily_regions(today=None):
    ordinal = (today or date.today()).toordinal()
    return [US_REGIONS[ordinal % len(US_REGIONS)], IN_REGIONS[ordinal % len(IN_REGIONS)]]


def _size_rank(size):
    if size in PRIORITY_SIZES:
        return 0
    return 1 if not size or size == "unknown" else 2


def rank_domains(candidates):
    eligible = [row for row in candidates
                if row.get("status") == "new" and row.get("mail") and (row.get("fit") or 0) >= 4]
    eligible.sort(key=lambda row: (_size_rank(row.get("size")), -(row.get("fit") or 0),
                                   -(row.get("locations") or 0), row.get("domain") or ""))
    return [row["domain"] for row in eligible if row.get("domain")]


def discover(session, region, max_add=DAILY_COMPANIES):
    if max_add <= 0:
        return 0
    search = session("plan", {
        "seller": "Infinitesol",
        "offering": "Vulnerability assessment and penetration testing (VAPT)",
        "industry": "Healthcare",
        "region": region,
        "count": 150,
        "sources": {"map": True, "wikidata": True, "ai": True},
        "sizes": list(PRIORITY_SIZES),
        "size_unknown": True,
        "skip_chains": True,
        "skip_gov": True,
    })["search"]
    search_id = {"id": search["id"]}
    sources = ("wikidata", "map", "ai")
    failures = []
    for source in sources:
        try:
            session("source", {**search_id, "source": source})
        except (RuntimeError, requests.RequestException):
            failures.append(source)
            print(f"Company discovery source unavailable: {source}")
    if len(failures) == len(sources):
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
    domains = rank_domains(candidates)[:max_add]
    added = session("add", {**search_id, "domains": domains})["added"] if domains else 0
    session("finish", {**search_id, "note": f"Scheduled discovery added {added} companies."})
    print(f"Scheduled discovery added {added} companies for {region}.")
    return added


def main():
    url = os.environ.get("LEADFORGE_DASHBOARD_URL", "").rstrip("/")
    token = os.environ.get("FINDER_AUTOMATION_TOKEN", "")
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username or target.path or target.query or target.fragment or not token:
        print("Scheduled discovery requires the dashboard HTTPS origin and finder token.", file=sys.stderr)
        return 1

    try:
        limit = daily_limit()
    except ValueError:
        print("LEADFORGE_DAILY_COMPANIES must be an integer.", file=sys.stderr)
        return 1

    regions = daily_regions()
    with requests.Session() as http:
        http.headers["Authorization"] = f"Bearer {token}"

        def call(operation, body=None, *, params=None):
            response = http.request("GET" if body is None else "POST", f"{url}/api/automation/finder/{operation}",
                                    json=body, params=params, timeout=110, allow_redirects=False)
            if response.status_code != 200:
                raise RuntimeError(f"Finder {operation} returned HTTP {response.status_code}")
            return response.json()

        added_total = 0
        errors = 0
        us_cap = max(1, limit - min(limit // 3, 50)) if len(regions) > 1 else limit
        for index, region in enumerate(regions):
            remaining = limit - added_total
            if remaining <= 0:
                break
            cap = min(remaining, us_cap) if index == 0 else remaining
            try:
                added_total += discover(call, region, max_add=cap)
            except (RuntimeError, requests.RequestException, ValueError, KeyError) as error:
                errors += 1
                print(f"Finder warning for {region}: {error}", file=sys.stderr)
        if errors == len(regions):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
