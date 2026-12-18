"""Tests for automated daily company discovery (automation.py)."""

from datetime import date
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import automation  # noqa: E402


def test_daily_regions_include_us_and_india_every_day():
    regions = automation.daily_regions(date(2026, 12, 18))
    assert len(regions) == 2
    assert regions[0].endswith("United States")
    assert regions[1].endswith("India")
    assert automation.daily_regions(date(2026, 12, 19)) != regions


def test_rank_domains_prefers_larger_companies_and_higher_fit():
    candidates = [
        {"domain": "tiny.com", "status": "new", "mail": "Google", "fit": 5, "size": "1-10", "locations": 1},
        {"domain": "nomail.org", "status": "new", "mail": None, "fit": 5, "size": "201-1000", "locations": 3},
        {"domain": "lowfit.org", "status": "new", "mail": "Microsoft 365", "fit": 3, "size": "201-1000", "locations": 2},
        {"domain": "mid.org", "status": "new", "mail": "Microsoft 365", "fit": 4, "size": "51-200", "locations": 1},
        {"domain": "big.org", "status": "new", "mail": "Google", "fit": 5, "size": "201-1000", "locations": 2},
        {"domain": "unk.org", "status": "new", "mail": "Google", "fit": 5, "size": "unknown", "locations": 1},
    ]
    assert automation.rank_domains(candidates) == ["big.org", "mid.org", "unk.org"]
    assert automation.rank_domains(candidates, sizes=[]) == ["big.org", "mid.org", "unk.org", "tiny.com"]


def test_discover_enables_ai_and_prioritizes_larger_orgs():
    calls = []

    def session(op, body=None, *, params=None):
        calls.append((op, body, params))
        if op == "plan":
            assert body["sources"] == {"map": True, "wikidata": True, "ai": True}
            assert body["sizes"] == list(automation.PRIORITY_SIZES)
            assert body["count"] == 40
            return {"search": {"id": 99}}
        if op == "source" and body["source"] == "ai":
            raise RuntimeError("transient ai error")
        if op in ("check", "score"):
            return {"remaining": 0}
        if op == "search":
            return {"candidates": [
                {"domain": "solo.com", "status": "new", "mail": "Google", "fit": 5, "size": "1-10", "locations": 1},
                {"domain": "hospital.org", "status": "new", "mail": "Microsoft 365", "fit": 4, "size": "1001+", "locations": 4},
            ]}
        if op == "add":
            return {"added": len(body["domains"])}
        return {}

    added = automation.discover(session, "New York City, United States", max_add=1)
    assert added == 1
    add_call = next(body for op, body, _ in calls if op == "add")
    assert add_call["domains"] == ["hospital.org"]


def test_pick_regions_respects_rotate_and_custom_profile():
    profile = {
        "regions": ["Austin, United States", "Dallas, United States", "Miami, United States"],
        "region_mode": "rotate",
        "regions_per_run": 2,
    }
    d1 = automation.pick_regions(profile, date(2026, 12, 18))
    d2 = automation.pick_regions(profile, date(2026, 12, 19))
    assert len(d1) == 2 and len(d2) == 2
    assert d1 != d2


def test_rank_domains_respects_min_fit_and_size_exclusion():
    candidates = [
        {"domain": "fit3.org", "status": "new", "mail": "Google", "fit": 3, "size": "51-200", "locations": 1},
        {"domain": "unk.org", "status": "new", "mail": "Google", "fit": 5, "size": "unknown", "locations": 1},
        {"domain": "fit5.org", "status": "new", "mail": "Google", "fit": 5, "size": "51-200", "locations": 1},
    ]
    assert automation.rank_domains(candidates, min_fit=3, sizes=["51-200"], size_unknown=False) == ["fit5.org", "fit3.org"]


def test_fetch_profile_reads_schedule_endpoint_and_falls_back_on_404():
    class FakeResp:
        def __init__(self, status_code, data=None):
            self.status_code = status_code
            self._data = data or {}

        def json(self):
            return self._data

    class FakeHttp:
        def __init__(self, resp):
            self.resp = resp
            self.calls = []

        def get(self, url, params=None, **_k):
            self.calls.append((url, params))
            return self.resp

    http_ok = FakeHttp(FakeResp(200, {"industry": "Technology", "daily_companies": 75}))
    prof = automation.fetch_profile(http_ok, "https://dash.example.com", "us-tech")
    assert prof["industry"] == "Technology" and prof["daily_companies"] == 75
    assert http_ok.calls[0] == ("https://dash.example.com/api/automation/schedule", {"id": "us-tech"})

    http_404 = FakeHttp(FakeResp(404))
    fallback = automation.fetch_profile(http_404, "https://dash.example.com")
    assert fallback["industry"] == "Healthcare" and fallback["daily_companies"] == automation.DAILY_COMPANIES
