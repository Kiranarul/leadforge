"""Run the dashboard's company finder from the hosted LeadForge workflow."""

import os
import sys
from datetime import date
from urllib.parse import urlsplit

import requests


REGIONS = (
    "Mumbai, India", "New York City, United States",
    "Bengaluru, India", "Boston, United States",
    "Hyderabad, India", "Chicago, United States",
    "Chennai, India", "Houston, United States",
    "Pune, India", "Los Angeles, United States",
    "Delhi, India", "Philadelphia, United States",
    "Ahmedabad, India", "Atlanta, United States",
    "Kolkata, India", "Seattle, United States",
)
DAILY_COMPANIES = 20


def discover(session, region):
    search = session("plan", {
        "seller": "Infinitesol",
        "offering": "Vulnerability assessment and penetration testing (VAPT)",
        "industry": "Healthcare",
        "region": region,
        "count": 40,
        "sources": {"map": True, "wikidata": True, "ai": False},
        "skip_chains": True,
        "skip_gov": True,
    })["search"]
    search_id = {"id": search["id"]}
    failures = []
    for source in ("wikidata", "map"):
        try:
            session("source", {**search_id, "source": source})
        except (RuntimeError, requests.RequestException):
            failures.append(source)
            print(f"Company discovery source unavailable: {source}")
    if len(failures) == 2:
        raise RuntimeError("All company discovery sources failed")

    for step in ("check", "score"):
        for _ in range(15):
            result = session(step, search_id)
            if result.get("error"):
                raise RuntimeError(f"Finder {step} failed")
            if result["remaining"] == 0:
                break
        else:
            raise RuntimeError(f"Finder {step} did not finish within its request budget")

    candidates = session("search", params=search_id)["candidates"]
    domains = [row["domain"] for row in candidates
               if row["status"] == "new" and row["mail"] and (row["fit"] or 0) >= 4]
    added = session("add", {**search_id, "domains": domains[:DAILY_COMPANIES]})["added"] if domains else 0
    session("finish", {**search_id, "note": f"Scheduled discovery added {added} companies."})
    print(f"Scheduled discovery added {added} companies for {region}.")


def main():
    url = os.environ.get("LEADFORGE_DASHBOARD_URL", "").rstrip("/")
    token = os.environ.get("FINDER_AUTOMATION_TOKEN", "")
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username or target.path or target.query or target.fragment or not token:
        print("Scheduled discovery requires the dashboard HTTPS origin and finder token.", file=sys.stderr)
        return 1

    with requests.Session() as http:
        http.headers["Authorization"] = f"Bearer {token}"

        def call(operation, body=None, *, params=None):
            response = http.request("GET" if body is None else "POST", f"{url}/api/automation/finder/{operation}",
                                    json=body, params=params, timeout=110, allow_redirects=False)
            if response.status_code != 200:
                raise RuntimeError(f"Finder {operation} returned HTTP {response.status_code}")
            return response.json()

        try:
            discover(call, REGIONS[date.today().toordinal() % len(REGIONS)])
        except RuntimeError as error:
            print(str(error), file=sys.stderr)
            return 1
        except (requests.RequestException, ValueError, KeyError):
            print("Finder request failed or returned an unexpected response.", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
