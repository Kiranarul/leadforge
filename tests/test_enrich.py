"""Tests for the Hunter enrichment pass and the shared state / merge. No network: a fake session answers."""

import json
import os
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import enrich  # noqa: E402
import leadforge as lf  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}

    def json(self):
        return self._body


class FakeSession:
    """Routes by (method, path). Each route is a list of responses (last one repeats)."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        path = url.split("/v2", 1)[-1]
        self.calls.append({"method": method, "path": path, "params": params, "json": json, "headers": headers})
        seq = self.routes.get((method, path))
        if not seq:
            return Resp(404, {})
        return seq.pop(0) if len(seq) > 1 else seq[0]


def no_sleep(_s):
    pass


def write_people(out: Path, rows):
    out.mkdir(parents=True, exist_ok=True)
    lf.Outputs(out).ensure()
    lf.write_csv_atomic(out / "people.csv", [lf.make_row(**r) for r in rows])


def run_pass(tmp_path, routes, rows=(), domains=("acme.com",), opts=None):
    out = tmp_path / "out"
    write_people(out, rows)
    s = FakeSession(routes)
    h = enrich.Hunter("KEY-H", s, sleep=no_sleep)
    state = enrich.State(out / enrich.STATE_FILE)
    logs = []
    res = enrich.run(lf, out, list(domains), opts or enrich.Options(), h, state, log=logs.append)
    counts = enrich.merge(lf, out, res, res.patterns)
    return out, s, state, res, counts, logs


# ---------------------------------------------------------------- helpers
def test_hunter_pattern_mapping():
    assert enrich.hunter_pattern_key("{first}.{last}", lf.PATTERNS) == "first.last"
    assert enrich.hunter_pattern_key("{f}{last}", lf.PATTERNS) == "flast"
    assert enrich.hunter_pattern_key("{first}", lf.PATTERNS) == "first"
    assert enrich.hunter_pattern_key("{first}-{last}", lf.PATTERNS) == "first-last"
    assert enrich.hunter_pattern_key("{last}{f}", lf.PATTERNS) == "lastf"
    assert enrich.hunter_pattern_key("{weird}", lf.PATTERNS) is None
    assert enrich.hunter_pattern_key(None, lf.PATTERNS) is None


def test_obfuscated_surname_match():
    assert enrich.obfuscated_matches("Do***e", "Doe", lf.ascii_fold)            # prefix and suffix overlap
    assert not enrich.obfuscated_matches("Do***e", "De", lf.ascii_fold)         # too short
    assert enrich.obfuscated_matches("Do***e", "Dowie", lf.ascii_fold)
    assert enrich.obfuscated_matches("Sm***h", "Smith", lf.ascii_fold)
    assert not enrich.obfuscated_matches("Sm***h", "Jones", lf.ascii_fold)
    assert enrich.obfuscated_matches("Jones", "jones", lf.ascii_fold)


def test_load_key_from_file(tmp_path, monkeypatch):
    f = tmp_path / "k.txt"
    f.write_text("  secret-value \n", encoding="utf-8")
    monkeypatch.delenv("HUNTER_API_KEY", raising=False)
    monkeypatch.setenv("HUNTER_API_KEY_FILE", str(f))
    assert enrich.load_key("HUNTER_API_KEY") == "secret-value"
    monkeypatch.setenv("HUNTER_API_KEY", "direct")
    assert enrich.load_key("HUNTER_API_KEY") == "direct"


# ---------------------------------------------------------------- Hunter
HACCOUNT = ("GET", "/account")
HDOMAIN = ("GET", "/domain-search")


def hunter_routes(remaining=50, pattern="{first}.{last}", emails=None):
    return {HACCOUNT: [Resp(body={"data": {"requests": {"searches": {"used": 0, "available": 50,
                                                                       "remaining": remaining}}}})],
            HDOMAIN: [Resp(body={"data": {"pattern": pattern, "organization": "Acme", "emails": emails or []}},
                           headers={"X-Credits-Used": "1"})]}


def test_hunter_learns_pattern_and_reguesses_existing_rows(tmp_path):
    rows = [dict(first="Asha", last="Rao", title="CISO", domain="acme.com", email="a.rao@acme.com",
                 status="unverified", verified_at="2026-12-01T00:00:00Z",
                 source="https://acme.com/team; email=guessed:f.last"),
            dict(first="Ben", last="Lee", title="CTO", domain="acme.com", email="ben@acme.com",
                 status="valid", source="https://acme.com/team; email=guessed:first")]
    emails = [{"value": "carol.diaz@acme.com", "type": "personal", "confidence": 94, "first_name": "Carol",
               "last_name": "Diaz", "position": "Head of IT"},
              {"value": "info@acme.com", "type": "generic", "confidence": 90}]
    out, s, state, res, counts, _ = run_pass(tmp_path, hunter_routes(emails=emails), rows=rows)
    assert s.calls[1]["headers"]["X-API-KEY"] == "KEY-H"
    assert state.pattern("acme.com") == "first.last"
    ppl = {r["first"] + r["email"]: r for r in lf.read_csv_rows(out / "people.csv")}
    asha = next(r for r in ppl.values() if r["first"] == "Asha")
    assert asha["email"] == "asha.rao@acme.com" and asha["verified_at"] == ""
    assert "email=guessed:first.last" in asha["source"]
    ben = next(r for r in ppl.values() if r["first"] == "Ben")
    assert ben["email"] == "ben@acme.com"                       # verified rows are never touched
    assert any(r["email"] == "carol.diaz@acme.com" for r in ppl.values())
    assert any(r["email"] == "info@acme.com" and r["status"] == "role" for r in ppl.values())
    assert state.usage()["hunter_credits"] == 1
    assert counts["reguessed"] == 1


def test_hunter_stops_at_live_remaining_and_monthly_cap(tmp_path):
    _, s, state, *_ = run_pass(tmp_path, hunter_routes(remaining=1), domains=("a.com", "b.com", "c.com"))
    assert sum(1 for c in s.calls if c["path"] == "/domain-search") == 1
    out = tmp_path / "out2"
    _, s2, *_ = run_pass(out, hunter_routes(), domains=("a.com", "b.com", "c.com"),
                         opts=enrich.Options(hunter_credits=2))
    assert sum(1 for c in s2.calls if c["path"] == "/domain-search") == 2


def test_hunter_not_called_with_no_credits(tmp_path):
    _, s, *_ = run_pass(tmp_path, hunter_routes(),
                        opts=enrich.Options(spend_credits=False))
    assert s.calls == []


def test_hunter_email_replaces_guess_for_same_person(tmp_path):
    rows = [dict(first="Carol", last="Diaz", title="Head of IT", domain="acme.com", email="cdiaz@acme.com",
                 status="unverified", source="https://acme.com/about; email=guessed:flast")]
    emails = [{"value": "carol@acme.com", "type": "personal", "confidence": 91, "first_name": "Carol",
               "last_name": "Diaz", "position": "Head of IT"}]
    out, *_ = run_pass(tmp_path, hunter_routes(pattern=None, emails=emails), rows=rows)
    ppl = lf.read_csv_rows(out / "people.csv")
    assert len(ppl) == 1 and ppl[0]["email"] == "carol@acme.com" and "hunter:91" in ppl[0]["source"]


# ---------------------------------------------------------------- CLI
def test_cli_enrich_without_keys_is_a_clean_noop(tmp_path, monkeypatch):
    for k in ("HUNTER_API_KEY", "HUNTER_API_KEY_FILE",
              "GETPROSPECT_API_KEY", "LUSHA_API_KEY", "GETPROSPECT_API_KEY_FILE", "LUSHA_API_KEY_FILE"):
        monkeypatch.delenv(k, raising=False)
    out = tmp_path / "out"
    write_people(out, [])
    assert lf.main(["--enrich", "--out", str(out)]) == 0
    assert not (out / enrich.STATE_FILE).exists()


def test_apollo_people_api_stays_removed():
    # The Apollo people API was removed in 1.5.0. Since 1.7.0 an Apollo key is used only for
    # company details (companyinfo.py, see test_companyinfo.py), never for people.
    assert not hasattr(enrich, "Apollo")


@pytest.mark.parametrize("flag", ["--apollo-credits=5", "--apollo-reveals-per-domain=1",
                                  "--apollo-max-searches=5", "--apollo-titles=CEO"])
def test_removed_apollo_api_flags_are_rejected(flag, capsys):
    with pytest.raises(SystemExit):
        lf.build_parser().parse_args(["--enrich", flag])


def test_state_survives_corrupt_file(tmp_path):
    p = tmp_path / enrich.STATE_FILE
    p.write_text("{not json", encoding="utf-8")
    st = enrich.State(p)
    assert st.usage()["hunter_credits"] == 0
    st.save()
    assert json.loads(p.read_text(encoding="utf-8"))["version"] == 1


def test_state_from_before_1_5_loads_and_keeps_old_apollo_data(tmp_path):
    p = tmp_path / enrich.STATE_FILE
    old = {"version": 1, "usage": {"2026-11": {"apollo_credits": 3, "apollo_searches": 9, "hunter_credits": 2,
                                               "hunter_searches": 2}},
           "apollo": {"searched": {"acme.com": "2026-11-02"}, "revealed": {"p1": "2026-11-02"}},
           "hunter": {"searched": {"acme.com": "2026-11-02"}}, "patterns": {}, "collect": {}}
    p.write_text(json.dumps(old), encoding="utf-8")
    st = enrich.State(p)
    assert st.usage("2026-11")["hunter_credits"] == 2
    assert "apollo_credits" not in st.usage("2026-12")         # nothing new is counted for the Apollo API
    st.save()
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert saved["apollo"] == old["apollo"] and saved["usage"]["2026-11"]["apollo_credits"] == 3


def test_parse_and_load_multiple_keys(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith("TEST_MULTI_KEY"):
            monkeypatch.delenv(k, raising=False)
    kf = tmp_path / "keys.txt"
    kf.write_text("# comment\nk-file-1\nk-file-2, k-env-1\n", encoding="utf-8")
    monkeypatch.setenv("TEST_MULTI_KEY", "k-env-1")
    monkeypatch.setenv("TEST_MULTI_KEY_FILE", str(kf))
    monkeypatch.setenv("TEST_MULTI_KEYS", '["k-plural-1","k-file-2"]')
    monkeypatch.setenv("TEST_MULTI_KEY_2", "k-num-2")
    monkeypatch.setenv("TEST_MULTI_KEY_10", "k-num-10")
    loaded = enrich.load_keys("TEST_MULTI_KEY")
    assert loaded == ["k-env-1", "k-file-1", "k-file-2", "k-plural-1", "k-num-2", "k-num-10"]


def test_fetch_dashboard_keys_in_memory(monkeypatch):
    import requests
    calls = []

    class Resp:
        def __init__(self, code, data):
            self.status_code, self._data = code, data

        def json(self):
            return self._data

    def fake_req(method, url, headers=None, timeout=15, allow_redirects=False):
        calls.append((method, url, headers["Authorization"], allow_redirects))
        return Resp(200, {"keys": {"hunter": ["h1-secret", "h2-secret"], "apollo": ["a1-secret"]}})

    monkeypatch.setattr(requests, "request", fake_req)
    monkeypatch.setenv("LEADFORGE_DASHBOARD_URL", "https://dash.example.com")
    monkeypatch.setenv("FINDER_AUTOMATION_TOKEN", "auto-tok")
    got = enrich.fetch_dashboard_keys()
    assert got == {"HUNTER_API_KEY": ["h1-secret", "h2-secret"], "APOLLO_API_KEY": ["a1-secret"]}
    assert calls[0] == ("GET", "https://dash.example.com/api/automation/keys", "Bearer auto-tok", False)

    # Bad (non-HTTPS) URL is refused without making a call.
    calls.clear()
    monkeypatch.setenv("LEADFORGE_DASHBOARD_URL", "http://dash.example.com")
    assert enrich.fetch_dashboard_keys() == {} and calls == []


def test_hunter_rotates_to_second_key_when_first_runs_out(tmp_path):
    out = tmp_path / "out"
    write_people(out, [])
    s1 = FakeSession({
        ("GET", "/account"): [Resp(body={"data": {"requests": {"searches": {"available": 50, "used": 50, "remaining": 0}}}})],
    })
    s2 = FakeSession(hunter_routes(remaining=5, emails=[
        {"value": "ceo@a.com", "type": "personal", "confidence": 90, "first_name": "Ada",
         "last_name": "Lovelace", "position": "CEO"}]))
    h1 = enrich.Hunter("hunter-key-one-111", session=s1, sleep=lambda _x: None)
    h2 = enrich.Hunter("hunter-key-two-222", session=s2, sleep=lambda _x: None)
    state = enrich.State(out / enrich.STATE_FILE)
    res = enrich.run(lf, out, ["a.com"], enrich.Options(hunter_credits=50), [h1, h2], state, log=lambda _m: None)
    assert res.counts["hunter_searches"] == 1
    assert any("Hunter #1" in x for x in res.stops)
    by_key = state.data["usage"][enrich.month_key()]["by_key"]
    assert enrich.key_id("hunter-key-two-222") in by_key
    raw_state = (out / enrich.STATE_FILE).read_text(encoding="utf-8")
    assert "hunter-key-one-111" not in raw_state and "hunter-key-two-222" not in raw_state
