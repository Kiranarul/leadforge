"""Tests for `--quota` (per-tool limits for the dashboard). No network: fake clients answer."""

import json
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import companyinfo  # noqa: E402
import enrich  # noqa: E402
import leadforge as lf  # noqa: E402
import quota  # noqa: E402

KEY = "test-key-not-real-456"
ALL_KEYS = {"HUNTER_API_KEY": KEY, "GETPROSPECT_API_KEY": KEY, "LUSHA_API_KEY": KEY, "APOLLO_API_KEY": KEY}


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
    rep = quota.report(tmp_path, ALL_KEYS, make=maker())
    assert [t["name"] for t in rep["tools"]] == [
        "hunter", "getprospect", "lusha", "apollo",           # API sources only since 1.6.0
        "quickemailverification"]                             # email check API since 1.9.0
    t = by_name(rep)
    assert t["hunter"]["status"] == "ready" and t["hunter"]["left"] == 40
    assert t["getprospect"]["status"] == "ready" and t["getprospect"]["left"] == 30
    assert rep["month"] == enrich.month_key()
    assert not (tmp_path / enrich.STATE_FILE).exists()          # read only


def test_no_keys_means_no_calls(tmp_path):
    make = maker()
    rep = quota.report(tmp_path, {}, make=make)
    t = by_name(rep)
    assert make.made == {}
    for n in ("hunter", "getprospect", "lusha", "apollo"):
        assert t[n]["status"] == "no_key"


def test_apollo_row_is_company_details_counted_per_day(tmp_path):
    make = maker()
    rep = quota.report(tmp_path, {"APOLLO_API_KEY": KEY}, make=make)
    a = by_name(rep)["apollo"]
    assert list(make.made) == ["apollo"] and make.made["apollo"].checks == 1     # the free key check only
    assert a["status"] == "ready" and a["unit"] == "lookups today" and a["cap"] == companyinfo.PER_DAY
    assert a["used"] == 0 and a["left"] is None and "no people" in a["note"]


def test_apollo_daily_cap_is_paused_and_left_comes_from_last_headers(tmp_path):
    st = enrich.State(tmp_path / enrich.STATE_FILE)
    st.data["apollo_org"] = {"checked": {"a.com": enrich.today()}, "days": {enrich.today(): companyinfo.PER_DAY},
                             "limits": {"day_used": 520, "day_limit": 600, "date": enrich.today()}}
    st.save()
    a = by_name(quota.report(tmp_path, {"APOLLO_API_KEY": KEY}, make=maker()))["apollo"]
    assert a["status"] == "paused" and a["used"] == companyinfo.PER_DAY and a["left"] == 80
    assert a["companies"] == 1


def test_apollo_key_problem_is_an_error(tmp_path):
    a = by_name(quota.report(tmp_path, {"APOLLO_API_KEY": KEY},
                             make=maker(apollo=Fake(stop="key refused (HTTP 401)"))))["apollo"]
    assert a["status"] == "error" and "401" in a["note"]


def test_zero_credits_is_exhausted(tmp_path):
    rep = quota.report(tmp_path, ALL_KEYS, make=maker(getprospect=Fake(credits=0, stop="GetProspect: no credits left"),
                                                      hunter=Fake(remaining=0)))
    t = by_name(rep)
    assert t["getprospect"]["status"] == "exhausted" and t["getprospect"]["left"] == 0
    assert t["hunter"]["status"] == "exhausted"
    assert t["lusha"]["status"] == "ready"


def test_lusha_daily_stop_is_paused(tmp_path):
    rep = quota.report(tmp_path, ALL_KEYS, make=maker(lusha=Fake(stop="Lusha: daily request limit reached")))
    assert by_name(rep)["lusha"]["status"] == "paused"


def test_other_errors_are_reported_without_the_key(tmp_path):
    rep = quota.report(tmp_path, ALL_KEYS, make=maker(getprospect=Fake(stop="GetProspect: key refused (401)")))
    t = by_name(rep)["getprospect"]
    assert t["status"] == "error" and "401" in t["note"]
    assert KEY not in json.dumps(rep)


def test_leadforge_caps_count_from_state(tmp_path):
    month, day = enrich.month_key(), enrich.today()
    write_state(tmp_path, collect={
        "getprospect": {"months": {month: {"reveals": 50, "searches": 3}}, "days": {day: {"searches": 2}}},
        "lusha": {"months": {month: {"reveals": 2, "searches": 100}}},
        "contactout": {"months": {month: {"reveals": 10}}},      # old browser-collector state: ignored
    }, usage={"hunter_credits": 50})
    t = by_name(quota.report(tmp_path, ALL_KEYS, make=maker()))
    assert t["getprospect"]["used"] == 50 and t["getprospect"]["status"] == "exhausted"
    assert t["getprospect"]["searches_today"] == 2 and t["getprospect"]["searches_month"] == 3
    assert t["lusha"]["status"] == "exhausted"                   # monthly search cap reached
    assert t["hunter"]["status"] == "exhausted"
    assert "contactout-web" not in t and "apollo-web" not in t


def test_live_false_skips_balance_calls(tmp_path):
    make = maker()
    rep = quota.report(tmp_path, ALL_KEYS, make=make, live=False)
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
        monkeypatch.delenv(n + "S", raising=False)
        monkeypatch.delenv(n + "S_FILE", raising=False)
    monkeypatch.setenv("LUSHA_API_KEY", KEY)

    def fake_report(out, keys, **_k):
        assert keys["LUSHA_API_KEY"] == [KEY] and keys["HUNTER_API_KEY"] == []
        return {"version": 1, "tools": [{"name": "lusha", "note": "echo " + KEY}]}
    monkeypatch.setattr(quota, "report", fake_report)
    assert lf.main(["--quota", "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith("QUOTA_JSON ")
    rep = json.loads(out[0][len("QUOTA_JSON "):])
    assert rep["tools"][0]["note"] == "echo [redacted]"
    assert KEY not in out[0]


def test_multi_key_quota_sums_limits_and_reports_accounts(tmp_path):
    k1, k2 = "key-one-secret-111", "key-two-secret-222"
    st = enrich.State(tmp_path / enrich.STATE_FILE)
    month = enrich.month_key()
    st.data["usage"][month] = {
        "hunter_credits": 50, "hunter_searches": 50,
        "by_key": {
            enrich.key_id(k1): {"hunter_credits": 50, "hunter_searches": 50},
            enrich.key_id(k2): {"hunter_credits": 10, "hunter_searches": 10},
        },
    }
    st.save()

    def make(name, key):
        assert name == "hunter"
        return Fake(remaining=0 if key == k1 else 40)

    rep = quota.report(tmp_path, {"HUNTER_API_KEY": [k1, k2]}, make=make)
    h = by_name(rep)["hunter"]
    assert h["keys_count"] == 2 and h["keys_ready"] == 1
    assert h["status"] == "ready" and h["used"] == 60 and h["cap"] == enrich.HUNTER_FREE_CREDITS * 2
    assert h["left"] == 40
    assert [a["status"] for a in h["accounts"]] == ["exhausted", "ready"]
    assert k1 not in json.dumps(rep) and k2 not in json.dumps(rep)
