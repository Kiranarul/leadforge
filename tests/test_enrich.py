"""Tests for the Apollo / Hunter enrichment pass. No network: a fake session answers."""

import json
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
        path = url.split("/api/v1", 1)[-1] if "apollo" in url else url.split("/v2", 1)[-1]
        self.calls.append({"method": method, "path": path, "params": params, "json": json, "headers": headers})
        seq = self.routes.get((method, path))
        if not seq:
            return Resp(404, {})
        return seq.pop(0) if len(seq) > 1 else seq[0]


def no_sleep(_s):
    pass


def person(pid, first, masked, title, has_email=True):
    return {"id": pid, "first_name": first, "last_name_obfuscated": masked, "title": title,
            "has_email": has_email, "organization": {"name": "Acme Corp"}}


def write_people(out: Path, rows):
    out.mkdir(parents=True, exist_ok=True)
    lf.Outputs(out).ensure()
    lf.write_csv_atomic(out / "people.csv", [lf.make_row(**r) for r in rows])


def run_pass(tmp_path, routes, rows=(), domains=("acme.com",), opts=None, apollo=True, hunter=False):
    out = tmp_path / "out"
    write_people(out, rows)
    s = FakeSession(routes)
    a = enrich.Apollo("KEY-A", s, sleep=no_sleep) if apollo else None
    h = enrich.Hunter("KEY-H", s, sleep=no_sleep) if hunter else None
    state = enrich.State(out / enrich.STATE_FILE)
    logs = []
    res = enrich.run(lf, out, list(domains), opts or enrich.Options(), a, h, state, log=logs.append)
    counts = enrich.merge(lf, out, res, res.patterns)
    return out, s, state, res, counts, logs


SEARCH = ("POST", "/mixed_people/api_search")
BULK = ("POST", "/people/bulk_match")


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
    monkeypatch.delenv("APOLLO_API_KEY", raising=False)
    monkeypatch.setenv("APOLLO_API_KEY_FILE", str(f))
    assert enrich.load_key("APOLLO_API_KEY") == "secret-value"
    monkeypatch.setenv("APOLLO_API_KEY", "direct")
    assert enrich.load_key("APOLLO_API_KEY") == "direct"


# ---------------------------------------------------------------- Apollo
def test_search_is_free_and_sends_key_in_header(tmp_path):
    routes = {SEARCH: [Resp(body={"people": [person("p1", "Asha", "Ra***o", "CISO")]})]}
    out, s, state, res, counts, _ = run_pass(tmp_path, routes, opts=enrich.Options(spend_credits=False))
    call = s.calls[0]
    assert call["headers"]["x-api-key"] == "KEY-A"
    assert ("q_organization_domains_list[]", "acme.com") in call["params"]
    assert ("person_seniorities[]", "c_suite") in call["params"]
    assert not any(c["path"] == "/people/bulk_match" for c in s.calls)      # no credits spent
    assert state.usage()["apollo_credits"] == 0
    review = lf.read_csv_rows(out / "review.csv")
    assert review[0]["first"] == "Asha" and review[0]["last"] == "Ra***o"
    assert review[0]["status"] == "name_only" and "surname hidden" in review[0]["source"]


def test_reveal_respects_per_domain_and_monthly_caps(tmp_path):
    people = [person(f"p{i}", f"Name{chr(65 + i)}", "Sm***h", "Director") for i in range(5)]
    match = lambda i: {"id": f"p{i}", "first_name": f"Name{chr(65 + i)}", "last_name": "Smith", "title": "Director",
                       "email": f"name{chr(97 + i)}.smith@acme.com", "email_status": "verified",
                       "linkedin_url": f"http://www.linkedin.com/in/n{i}", "organization": {"name": "Acme"}}
    routes = {SEARCH: [Resp(body={"people": people})],
              BULK: [Resp(body={"status": "success", "matches": [match(0), match(1)], "credits_consumed": 2})]}
    out, s, state, res, counts, _ = run_pass(tmp_path, routes, opts=enrich.Options(apollo_reveals_per_domain=2))
    bulk = [c for c in s.calls if c["path"] == "/people/bulk_match"]
    assert len(bulk) == 1 and len(bulk[0]["json"]["details"]) == 2
    assert bulk[0]["params"]["reveal_phone_number"] == "false"
    assert bulk[0]["params"]["reveal_personal_emails"] == "false"
    assert state.usage()["apollo_credits"] == 2
    ppl = {r["email"]: r for r in lf.read_csv_rows(out / "people.csv")}
    assert ppl["namea.smith@acme.com"]["status"] == "unverified"
    assert "apollo:verified" in ppl["namea.smith@acme.com"]["source"]
    assert ppl["namea.smith@acme.com"]["linkedin"] == "https://www.linkedin.com/in/n0"
    assert len(lf.read_csv_rows(out / "review.csv")) == 3                    # the other three, surname hidden
    new = lf.read_csv_rows(out / lf.NEW_FILE)
    assert {r["email"] for r in new} == {"namea.smith@acme.com", "nameb.smith@acme.com"}


def test_monthly_cap_already_used_means_no_reveal(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    st = enrich.State(out / enrich.STATE_FILE)
    st.usage()["apollo_credits"] = 75
    st.save()
    routes = {SEARCH: [Resp(body={"people": [person("p1", "Asha", "Ra***o", "CISO")]})]}
    _, s, state, *_ = run_pass(tmp_path, routes)
    assert not any(c["path"] == "/people/bulk_match" for c in s.calls)
    assert state.usage()["apollo_credits"] == 75


def test_known_website_person_is_not_revealed(tmp_path):
    rows = [dict(first="Asha", last="Rao", title="CISO", domain="acme.com", email="asha.rao@acme.com",
                 status="unverified", source="https://acme.com/team; email=guessed:first.last")]
    routes = {SEARCH: [Resp(body={"people": [person("p1", "Asha", "R***o", "CISO")]})]}
    _, s, _, res, *_ = run_pass(tmp_path, routes, rows=rows)
    assert not any(c["path"] == "/people/bulk_match" for c in s.calls)
    assert res.counts.get("apollo_already_known") == 1


def test_already_revealed_ids_and_recent_searches_are_skipped(tmp_path):
    routes = {SEARCH: [Resp(body={"people": [person("p1", "Asha", "Ra***o", "CISO")]})],
              BULK: [Resp(body={"status": "success", "matches": [
                  {"id": "p1", "first_name": "Asha", "last_name": "Rao", "email": "asha@acme.com",
                   "email_status": "verified"}], "credits_consumed": 1})]}
    out, s, state, *_ = run_pass(tmp_path, routes)
    assert state.revealed("p1")
    # Second run: the company was searched today, so nothing is called at all.
    s2 = FakeSession(routes)
    res = enrich.run(lf, out, ["acme.com"], enrich.Options(), enrich.Apollo("K", s2, sleep=no_sleep), None,
                     enrich.State(out / enrich.STATE_FILE), log=lambda *_: None)
    assert s2.calls == [] and res.new == []


def test_rate_limit_429_waits_once_then_stops(tmp_path):
    slept = []
    s = FakeSession({SEARCH: [Resp(429, {}, {"retry-after": "5"}), Resp(429, {}, {"retry-after": "5"})]})
    a = enrich.Apollo("K", s, sleep=slept.append)
    with pytest.raises(enrich.ProviderStop):
        a.search("acme.com")
    assert 6 in slept and len(s.calls) == 2


def test_long_retry_after_stops_immediately(tmp_path):
    s = FakeSession({SEARCH: [Resp(429, {}, {"retry-after": "3600"})]})
    with pytest.raises(enrich.ProviderStop):
        enrich.Apollo("K", s, sleep=no_sleep).search("acme.com")
    assert len(s.calls) == 1


def test_low_hourly_quota_header_stops_the_run(tmp_path):
    routes = {SEARCH: [Resp(body={"people": []}, headers={"x-hourly-requests-left": "1"})]}
    _, s, _, res, *_ = run_pass(tmp_path, routes, domains=("a.com", "b.com", "c.com"))
    assert sum(1 for c in s.calls if c["path"] == "/mixed_people/api_search") == 1
    assert any("limit" in x for x in res.stops)


def test_key_refused_stops_provider_and_key_never_logged(tmp_path, capsys):
    routes = {SEARCH: [Resp(401, {"error": "Invalid access credentials."})]}
    _, s, _, res, _, logs = run_pass(tmp_path, routes, domains=("a.com", "b.com"))
    assert len(s.calls) == 1
    assert res.stops and "HTTP 401" in res.stops[0]
    assert not any("KEY-A" in line for line in logs + res.stops)


def test_reveal_without_email_falls_back_to_guess(tmp_path):
    routes = {SEARCH: [Resp(body={"people": [person("p1", "Asha", "Ra***o", "CISO")]})],
              BULK: [Resp(body={"status": "success", "credits_consumed": 1, "matches": [
                  {"id": "p1", "first_name": "Asha", "last_name": "Rao", "email": None}]})]}
    out, *_ = run_pass(tmp_path, routes, domains=("acme.in",))
    row = lf.read_csv_rows(out / "people.csv")[0]
    assert row["email"] == "asha.rao@acme.in" and "email=guessed:first.last" in row["source"]


def test_foreign_domain_email_is_not_attached(tmp_path):
    routes = {SEARCH: [Resp(body={"people": [person("p1", "Asha", "Ra***o", "CISO")]})],
              BULK: [Resp(body={"status": "success", "credits_consumed": 1, "matches": [
                  {"id": "p1", "first_name": "Asha", "last_name": "Rao", "email": "asha@other.com"}]})]}
    out, *_ = run_pass(tmp_path, routes)
    row = lf.read_csv_rows(out / "people.csv")[0]
    assert "other.com" not in row["email"]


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
    out, s, state, res, counts, _ = run_pass(tmp_path, hunter_routes(emails=emails), rows=rows,
                                             apollo=False, hunter=True)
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
    _, s, state, *_ = run_pass(tmp_path, hunter_routes(remaining=1), domains=("a.com", "b.com", "c.com"),
                               apollo=False, hunter=True)
    assert sum(1 for c in s.calls if c["path"] == "/domain-search") == 1
    out = tmp_path / "out2"
    _, s2, *_ = run_pass(out, hunter_routes(), domains=("a.com", "b.com", "c.com"), apollo=False, hunter=True,
                         opts=enrich.Options(hunter_credits=2))
    assert sum(1 for c in s2.calls if c["path"] == "/domain-search") == 2


def test_hunter_not_called_with_no_credits(tmp_path):
    _, s, *_ = run_pass(tmp_path, hunter_routes(), apollo=False, hunter=True,
                        opts=enrich.Options(spend_credits=False))
    assert s.calls == []


def test_hunter_email_replaces_guess_for_same_person(tmp_path):
    rows = [dict(first="Carol", last="Diaz", title="Head of IT", domain="acme.com", email="cdiaz@acme.com",
                 status="unverified", source="https://acme.com/about; email=guessed:flast")]
    emails = [{"value": "carol@acme.com", "type": "personal", "confidence": 91, "first_name": "Carol",
               "last_name": "Diaz", "position": "Head of IT"}]
    out, *_ = run_pass(tmp_path, hunter_routes(pattern=None, emails=emails), rows=rows, apollo=False, hunter=True)
    ppl = lf.read_csv_rows(out / "people.csv")
    assert len(ppl) == 1 and ppl[0]["email"] == "carol@acme.com" and "hunter:91" in ppl[0]["source"]


def test_first_name_pattern_guesses_apollo_names_for_free(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    st = enrich.State(out / enrich.STATE_FILE)
    st.set_pattern("acme.com", "first", "hunter")
    st.save()
    routes = {SEARCH: [Resp(body={"people": [person("p1", "Asha", "Ra***o", "CISO")]})]}
    out, s, *_ = run_pass(tmp_path, routes, opts=enrich.Options(spend_credits=False))
    row = lf.read_csv_rows(out / "people.csv")[0]
    assert row["email"] == "asha@acme.com" and "pattern:first" in row["source"]
    # verify-pending checks exactly this address and does not build surname guesses from "Ra***o".
    groups = lf.pending_leads([row])
    assert groups["acme.com"][0].candidates == ["asha@acme.com"]


# ---------------------------------------------------------------- CLI
def test_cli_enrich_without_keys_is_a_clean_noop(tmp_path, monkeypatch):
    for k in ("APOLLO_API_KEY", "HUNTER_API_KEY", "APOLLO_API_KEY_FILE", "HUNTER_API_KEY_FILE",
              "GETPROSPECT_API_KEY", "LUSHA_API_KEY", "GETPROSPECT_API_KEY_FILE", "LUSHA_API_KEY_FILE"):
        monkeypatch.delenv(k, raising=False)
    out = tmp_path / "out"
    write_people(out, [])
    assert lf.main(["--enrich", "--out", str(out)]) == 0
    assert not (out / enrich.STATE_FILE).exists()


def test_state_survives_corrupt_file(tmp_path):
    p = tmp_path / enrich.STATE_FILE
    p.write_text("{not json", encoding="utf-8")
    st = enrich.State(p)
    assert st.usage()["apollo_credits"] == 0
    st.save()
    assert json.loads(p.read_text(encoding="utf-8"))["version"] == 1
