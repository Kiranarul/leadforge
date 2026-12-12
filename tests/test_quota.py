"""Tests for `--quota` (per-tool limits for the dashboard). No network: fake clients answer."""

import json
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import enrich  # noqa: E402
import leadforge as lf  # noqa: E402
import quota  # noqa: E402

KEY = "test-key-not-real-456"
ALL_KEYS = {"HUNTER_API_KEY": KEY, "GETPROSPECT_API_KEY": KEY, "LUSHA_API_KEY": KEY}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)


class Fake:
    """Stands in for Hunter / GetProspect / Lusha. `stop` makes check() raise ProviderStop."""

    def __init__(self, credits=30, stop=None, remaining=40):
        self.credits, self.stop, self._remaining, self.checks = credits, stop, remaining, 0

    def check(self):
        self.checks += 1
        if self.stop:
            raise enrich.ProviderStop(self.stop)

    def remaining(self):
        if self.stop:
            raise enrich.ProviderStop(self.stop)
        return self._remaining


def maker(**per_tool):
    made = {}

    def make(name, key):
        assert key == KEY
        made[name] = per_tool.get(name) or Fake()
        return made[name]
    make.made = made
    return make


def by_name(rep):
    return {t["name"]: t for t in rep["tools"]}


def write_state(out, collect=None, usage=None):
    st = enrich.State(Path(out) / enrich.STATE_FILE)
    if collect:
        st.data["collect"] = collect
    if usage:
        st.data["usage"][enrich.month_key()] = usage
    st.save()


def test_all_sources_listed_in_order(tmp_path):
    rep = quota.report(tmp_path, ALL_KEYS, make=maker(), chrome=False)
    assert [t["name"] for t in rep["tools"]] == [
        "hunter", "getprospect", "lusha", "apollo-web", "contactout-web"]
    t = by_name(rep)
    assert t["hunter"]["status"] == "ready" and t["hunter"]["left"] == 40
    assert t["getprospect"]["status"] == "ready" and t["getprospect"]["left"] == 30
    assert t["apollo-web"]["status"] == "chrome_closed"
    assert rep["month"] == enrich.month_key()
    assert not (tmp_path / enrich.STATE_FILE).exists()          # read only


def test_no_keys_means_no_calls(tmp_path):
    make = maker()
    rep = quota.report(tmp_path, {}, make=make, chrome=True)
    t = by_name(rep)
    assert make.made == {}
    for n in ("hunter", "getprospect", "lusha"):
        assert t[n]["status"] == "no_key"
    assert t["apollo-web"]["status"] == "ready"                  # Chrome open, nothing used


def test_old_apollo_api_key_adds_no_row_and_no_call(tmp_path):
    make = maker()
    rep = quota.report(tmp_path, {"APOLLO_API_KEY": KEY}, make=make, chrome=False)
    assert make.made == {}
    assert "apollo" not in by_name(rep)                           # the Apollo API was removed in 1.5.0


def test_zero_credits_is_exhausted(tmp_path):
    rep = quota.report(tmp_path, ALL_KEYS, make=maker(getprospect=Fake(credits=0, stop="GetProspect: no credits left"),
                                                      hunter=Fake(remaining=0)), chrome=False)
    t = by_name(rep)
    assert t["getprospect"]["status"] == "exhausted" and t["getprospect"]["left"] == 0
    assert t["hunter"]["status"] == "exhausted"
    assert t["lusha"]["status"] == "ready"


def test_lusha_daily_stop_is_paused(tmp_path):
    rep = quota.report(tmp_path, ALL_KEYS, make=maker(lusha=Fake(stop="Lusha: daily request limit reached")), chrome=False)
    assert by_name(rep)["lusha"]["status"] == "paused"


def test_other_errors_are_reported_without_the_key(tmp_path):
    rep = quota.report(tmp_path, ALL_KEYS, make=maker(getprospect=Fake(stop="GetProspect: key refused (401)")), chrome=False)
    t = by_name(rep)["getprospect"]
    assert t["status"] == "error" and "401" in t["note"]
    assert KEY not in json.dumps(rep)


def test_leadforge_caps_count_from_state(tmp_path):
    month, day = enrich.month_key(), enrich.today()
    write_state(tmp_path, collect={
        "getprospect": {"months": {month: {"reveals": 50, "searches": 3}}, "days": {day: {"searches": 2}}},
        "lusha": {"months": {month: {"reveals": 2, "searches": 20}}},
        "contactout": {"months": {month: {"reveals": 10}}},
    }, usage={"hunter_credits": 50})
    t = by_name(quota.report(tmp_path, ALL_KEYS, make=maker(), chrome=True))
    assert t["getprospect"]["used"] == 50 and t["getprospect"]["status"] == "exhausted"
    assert t["getprospect"]["searches_today"] == 2 and t["getprospect"]["searches_month"] == 3
    assert t["lusha"]["status"] == "exhausted"                   # monthly search cap reached
    assert t["hunter"]["status"] == "exhausted"
    assert t["contactout-web"]["status"] == "exhausted"
    assert t["apollo-web"]["status"] == "ready"


def test_live_false_skips_balance_calls(tmp_path):
    make = maker()
    rep = quota.report(tmp_path, ALL_KEYS, make=make, chrome=False, live=False)
    assert make.made == {}
    assert by_name(rep)["lusha"]["left"] is None


def test_next_month_rolls_over_the_year():
    from datetime import datetime, timezone
    assert quota.next_month(datetime(2026, 12, 12, tzinfo=timezone.utc)) == "2027-01-01"
    assert quota.next_month(datetime(2026, 3, 31, tzinfo=timezone.utc)) == "2026-04-01"


def test_cli_prints_one_line_and_redacts_keys(tmp_path, monkeypatch, capsys):
    for n in ALL_KEYS:
        monkeypatch.delenv(n, raising=False)
        monkeypatch.delenv(n + "_FILE", raising=False)
    monkeypatch.setenv("LUSHA_API_KEY", KEY)

    def fake_report(out, keys, cdp_url=None, **_k):
        assert keys["LUSHA_API_KEY"] == KEY and keys["HUNTER_API_KEY"] == ""
        return {"version": 1, "tools": [{"name": "lusha", "note": "echo " + KEY}]}
    monkeypatch.setattr(quota, "report", fake_report)
    assert lf.main(["--quota", "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith("QUOTA_JSON ")
    rep = json.loads(out[0][len("QUOTA_JSON "):])
    assert rep["tools"][0]["note"] == "echo [redacted]"
    assert KEY not in out[0]
