"""Tests for Apollo company details (companyinfo.py, 1.7.0). No network: a fake session answers."""

import csv
import json
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import companyinfo  # noqa: E402
import enrich  # noqa: E402
import leadforge as lf  # noqa: E402

KEY = "apollo-test-key-not-real"
REAL = companyinfo.ApolloOrg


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
        self.headers = headers if headers is not None else {
            "x-24-hour-usage": "1", "x-rate-limit-24-hour": "600", "x-hourly-usage": "1", "x-rate-limit-hourly": "200"}

    def json(self):
        return self._body


def org(domain, **extra):
    o = {"name": domain.split(".")[0].title() + " Inc", "primary_domain": domain, "website_url": f"http://www.{domain}",
         "linkedin_url": "http://www.linkedin.com/company/x", "industry": "computer software",
         "estimated_num_employees": 120, "founded_year": 2011, "annual_revenue_printed": "12M",
         "city": "Pune", "state": "Maharashtra", "country": "India", "raw_address": "1 Road, Pune",
         "sanitized_phone": "+912012345678", "keywords": [f"k{i}" for i in range(20)],
         "technology_names": ["AWS", "Okta"], "short_description": "Makes\nsoftware. " * 80}
    o.update(extra)
    return o


class FakeSession:
    """answers: domain -> Resp (or a list of Resp). Records every call."""

    def __init__(self, answers=None, health=None):
        self.answers = answers or {}
        self.health = health or Resp(200, {"healthy": True, "is_logged_in": True}, headers={})
        self.calls = []

    def request(self, method, url, params=None, headers=None, timeout=None, **_k):
        path = url.split("/api/v1", 1)[-1]
        self.calls.append({"method": method, "path": path, "params": params or {}, "headers": headers or {}})
        if path == "/auth/health":
            return self.health
        a = self.answers.get((params or {}).get("domain"), Resp(200, {}))
        return a.pop(0) if isinstance(a, list) else a


def client(session):
    return companyinfo.ApolloOrg(KEY, session=session, sleep=lambda _s: None)


def run(tmp_path, session, domains, **opts):
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    state = enrich.State(out / enrich.STATE_FILE)
    logs = []
    counts = companyinfo.run(lf, out, list(domains), companyinfo.Options(**opts), client(session), state, log=logs.append)
    return out, state, counts, logs


def rows(out):
    with open(out / companyinfo.FILE, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_lookup_writes_one_row_per_company(tmp_path):
    s = FakeSession({"acme.com": Resp(200, {"organization": org("acme.com")})})
    out, state, counts, _ = run(tmp_path, s, ["acme.com", "ghost.com"])
    assert counts["lookups"] == 2 and counts["found"] == 1 and counts["not_found"] == 1
    r = rows(out)
    assert [x["domain"] for x in r] == ["acme.com"]
    r = r[0]
    assert r["name"] == "Acme Inc" and r["employees"] == "120" and r["phone"] == "+912012345678"
    assert r["linkedin"].startswith("https://") and r["website"] == "https://www.acme.com"
    assert len(r["keywords"].split("; ")) == companyinfo.MAX_KEYWORDS
    assert len(r["description"]) <= companyinfo.MAX_DESCRIPTION and "\n" not in r["description"]
    assert r["source"] == companyinfo.SOURCE and r["checked_at"] == enrich.today()
    assert list(r.keys()) == companyinfo.FIELDS
    assert not (out / "company.csv").exists()                    # the phone-tier file is left alone


def test_key_only_in_header_and_never_logged(tmp_path):
    s = FakeSession({"acme.com": Resp(200, {"organization": org("acme.com")})})
    out, _, _, logs = run(tmp_path, s, ["acme.com"])
    call = s.calls[0]
    assert call["headers"]["X-Api-Key"] == KEY and KEY not in json.dumps(call["params"])
    assert KEY not in " ".join(logs)
    assert KEY not in (out / enrich.STATE_FILE).read_text(encoding="utf-8")


def test_other_company_is_not_stored(tmp_path):
    s = FakeSession({"acme.com": Resp(200, {"organization": org("bigparent.com")})})
    out, _, counts, _ = run(tmp_path, s, ["acme.com"])
    assert counts["other_company"] == 1 and not (out / companyinfo.FILE).exists()


def test_refresh_window_skips_recent_and_state_survives_reload(tmp_path):
    s = FakeSession({"acme.com": Resp(200, {"organization": org("acme.com")})})
    out, _, _, _ = run(tmp_path, s, ["acme.com"])
    s2 = FakeSession({"acme.com": Resp(200, {"organization": org("acme.com")})})
    _, state, counts, _ = run(tmp_path, s2, ["acme.com"])
    assert counts["lookups"] == 0 and s2.calls == []
    saved = json.loads((out / enrich.STATE_FILE).read_text(encoding="utf-8"))
    assert saved["apollo_org"]["checked"]["acme.com"] == enrich.today()
    assert saved["apollo_org"]["days"][enrich.today()] == 1
    assert saved["apollo_org"]["limits"]["day_limit"] == 600


def test_daily_and_run_caps(tmp_path):
    doms = [f"c{i}.com" for i in range(8)]
    s = FakeSession()
    _, state, counts, _ = run(tmp_path, s, doms, max_lookups=3)
    assert counts["lookups"] == 3
    state.data["apollo_org"]["days"][enrich.today()] = companyinfo.PER_DAY - 1
    state.save()
    s2 = FakeSession()
    _, _, counts2, _ = run(tmp_path, s2, doms)
    assert counts2["lookups"] == 1                               # only 1 left of LeadForge's daily cap


def test_stops_when_apollo_headers_say_the_hour_is_nearly_used(tmp_path):
    low = Resp(200, {}, headers={"x-hourly-usage": "195", "x-rate-limit-hourly": "200",
                                 "x-24-hour-usage": "195", "x-rate-limit-24-hour": "600"})
    s = FakeSession({"a.com": low})
    _, _, counts, _ = run(tmp_path, s, ["a.com", "b.com", "c.com"])
    assert counts["lookups"] == 1 and any("hourly" in x for x in counts["stops"])


@pytest.mark.parametrize("status,word", [(401, "key refused"), (403, "plan"), (429, "rate limit"), (500, "server error")])
def test_errors_stop_apollo_for_the_run(tmp_path, status, word):
    s = FakeSession({"a.com": Resp(status, {})})
    out, _, counts, _ = run(tmp_path, s, ["a.com", "b.com"])
    assert counts["lookups"] == 0 and len(s.calls) == 1
    assert any(word in x for x in counts["stops"]) and not (out / companyinfo.FILE).exists()


def test_refresh_replaces_the_old_row(tmp_path):
    s = FakeSession({"acme.com": Resp(200, {"organization": org("acme.com")})})
    out, state, _, _ = run(tmp_path, s, ["acme.com"])
    state.data["apollo_org"]["checked"]["acme.com"] = "2020-01-01"
    state.save()
    s2 = FakeSession({"acme.com": Resp(200, {"organization": org("acme.com", estimated_num_employees=300)})})
    run(tmp_path, s2, ["acme.com"])
    r = rows(out)
    assert len(r) == 1 and r[0]["employees"] == "300"


def test_formula_cells_are_neutralised(tmp_path):
    s = FakeSession({"acme.com": Resp(200, {"organization": org("acme.com", name="=HYPERLINK(1)")})})
    out, _, _, _ = run(tmp_path, s, ["acme.com"])
    assert rows(out)[0]["name"].startswith("'=")


def test_cli_apollo_key_alone_runs_company_lookups_only(tmp_path, monkeypatch):
    for k in ("HUNTER_API_KEY", "GETPROSPECT_API_KEY", "LUSHA_API_KEY"):
        monkeypatch.delenv(k, raising=False)
        monkeypatch.delenv(k + "_FILE", raising=False)
    monkeypatch.setenv("APOLLO_API_KEY", KEY)
    out = tmp_path / "out"
    out.mkdir()
    lf.Outputs(out).ensure()
    lf.write_csv_atomic(out / "people.csv", [])
    (out / "done.txt").write_text("acme.com\n", encoding="utf-8")
    s = FakeSession({"acme.com": Resp(200, {"organization": org("acme.com")})})
    monkeypatch.setattr(companyinfo, "ApolloOrg", lambda key: REAL(key, session=s, sleep=lambda _x: None))
    assert lf.main(["--enrich", "--out", str(out)]) == 0
    assert [c["path"] for c in s.calls] == ["/organizations/enrich"]    # never a people call
    assert rows(out)[0]["domain"] == "acme.com"
    assert lf.read_csv_rows(out / "people.csv") == []


def test_cli_no_apollo_and_no_credits_skip_it(tmp_path, monkeypatch):
    for k in ("HUNTER_API_KEY", "GETPROSPECT_API_KEY", "LUSHA_API_KEY"):
        monkeypatch.delenv(k, raising=False)
        monkeypatch.delenv(k + "_FILE", raising=False)
    monkeypatch.setenv("APOLLO_API_KEY", KEY)
    out = tmp_path / "out"
    out.mkdir()
    lf.Outputs(out).ensure()
    (out / "done.txt").write_text("acme.com\n", encoding="utf-8")
    for flag in ("--no-apollo", "--no-credits"):
        assert lf.main(["--enrich", flag, "--out", str(out)]) == 0   # the no_network fixture fails any call
    assert not (out / companyinfo.FILE).exists()


def test_apollo_rotates_to_second_key_on_401(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    state = enrich.State(out / enrich.STATE_FILE)
    s1 = FakeSession({"a.com": Resp(401, {})})
    s2 = FakeSession({"a.com": Resp(200, {"organization": org("a.com")}),
                      "b.com": Resp(200, {"organization": org("b.com")})})
    a1 = REAL("apollo-key-one-111", session=s1, sleep=lambda _x: None)
    a2 = REAL("apollo-key-two-222", session=s2, sleep=lambda _x: None)
    counts = companyinfo.run(lf, out, ["a.com", "b.com"], companyinfo.Options(), [a1, a2], state, log=lambda _m: None)
    assert counts["found"] == 2 and counts["lookups"] == 2
    assert any("Apollo #1" in x for x in counts["stops"])
    raw = (out / enrich.STATE_FILE).read_text(encoding="utf-8")
    assert "apollo-key-one-111" not in raw and "apollo-key-two-222" not in raw
