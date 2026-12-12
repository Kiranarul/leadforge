"""Tests for the browser collectors (Apollo / ContactOut). No browser, no network: a fake driver answers."""

import json
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collect  # noqa: E402
import enrich  # noqa: E402
import leadforge as lf  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)


def J(body, status=200, headers=None, url=""):
    return collect.Resp(status, url, headers or {}, json.dumps(body))


TURNSTILE = collect.Resp(200, "", {}, '<html><head><script src="https://challenges.cloudflare.com/turnstile/v0/api.js">'
                                       '</script></head><body><div class="cf-turnstile"></div></body></html>')


class FakeDriver:
    """Routes by (method, path without query). Each route is a list of responses (last one repeats)."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls = []
        self.visits = []

    def fetch(self, host, home, req):
        path = req["path"].split("?", 1)[0]
        self.calls.append(dict(req, host=host))
        seq = self.routes.get((req.get("method", "GET"), path))
        if not seq:
            return J({}, 404)
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        return r(req) if callable(r) else r

    def visit(self, host, home, url, wait_s):
        self.visits.append(url)

    def paths(self):
        return [c["path"].split("?", 1)[0] for c in self.calls]


def no_sleep(_s):
    pass


TEAM = "a" * 24
P1, P2, P3, P4 = "1" * 24, "2" * 24, "3" * 24, "4" * 24
CID = "c" * 24


def apollo_person(pid, first, last, title, domain="acme.com", status="verified", obf=None):
    p = {"id": pid, "first_name": first, "last_name": last, "title": title, "email_status": status,
         "organization": {"name": "Acme Corp", "primary_domain": domain}}
    if obf:
        p["last_name_obfuscated"] = obf
    return p


def apollo_routes(people, credits=(12, 2), contact=None):
    return {
        ("GET", "/api/v1/auth/check"): [J({"is_logged_in": True, "bootstrapped_data": {"user": {"team_id": TEAM}}})],
        ("GET", f"/api/v1/teams/{TEAM}/credit_usage_summary"): [
            J({"team": {"effective_num_lead_credits": credits[0], "total_unified_credits_used": credits[1]}})],
        ("POST", "/api/v1/mixed_people/search"): [J({"people": people})],
        ("POST", "/api/v1/mixed_people/safety_check"): [J({"show_warning": False})],
        ("POST", "/api/v1/mixed_people/add_to_my_prospects"): [J({"contact_ids": [CID]})],
        ("GET", f"/api/v1/contacts/{CID}"): [J({"contact": contact or {
            "first_name": "Jane", "last_name": "Doe", "title": "CISO", "email": "jane.doe@acme.com",
            "email_status": "verified",
            "contact_emails": [{"email": "jane.doe@acme.com", "email_status": "verified"}]}})],
    }


def co_item(vanity, full, title, domain="acme.com", work_hint=True):
    emails = [{"type": 1, "value": f"***@{domain}", "isGuess": False}] if work_hint else []
    emails.append({"type": 2, "value": "***@gmail.com"})
    return {"fullName": full, "title": title, "company": "Acme", "companyDomain": domain, "liVanity": vanity,
            "contactInfo": {"emails": emails, "phones": []}}


def co_props(items=(), credit=1, user=True):
    props = {"credit": credit, "auth": {"user": {"id": 5} if user else None},
             "results": {"data": list(items), "meta": {"current_page": 1, "last_page": 1, "total": len(items)}}}
    return {"component": "search", "props": props}


def co_routes(items, credit=1, reveal=None):
    return {
        ("GET", "/dashboard/search"): [J(co_props(credit=credit)), J(co_props(items, credit=credit))],
        ("POST", "/dashboard/search/reveal_profile"): [J(reveal or {
            "status": 200, "credit": max(0, credit - 1),
            "profile": {"emails": [{"value": "priv@hotmail.com", "type": 2, "isGuess": False},
                                   {"value": "sam.lee@acme.com", "type": 1, "isGuess": True}], "phones": []}})],
    }


def write_people(out: Path, rows=()):
    out.mkdir(parents=True, exist_ok=True)
    lf.Outputs(out).ensure()
    lf.write_csv_atomic(out / "people.csv", [lf.make_row(**r) for r in rows])


def run_pass(tmp_path, tools_routes, rows=(), domains=("acme.com",), opts=None):
    """tools_routes: list of (adapter class, routes). Returns out, drivers, state, res, counts, logs."""
    out = tmp_path / "out"
    if not (out / "people.csv").exists():
        write_people(out, rows)
    drivers, tools = [], []
    for cls, routes in tools_routes:
        d = FakeDriver(routes)
        drivers.append(d)
        tools.append(cls(d, sleep=no_sleep))
    state = enrich.State(out / enrich.STATE_FILE)
    logs = []
    res = collect.run(lf, out, list(domains), opts or collect.Options(), tools, state, log=logs.append)
    counts = enrich.merge(lf, out, res, res.patterns)
    return out, drivers, state, res, counts, logs


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
@pytest.mark.parametrize("full,expected", [
    ("Jane Doe", ("Jane", "Doe")),
    ("Dr. Jane Mary Doe, PhD", ("Jane", "Doe")),
    ("Jane Doe (She/Her)", ("Jane", "Doe")),
    ("John Smith Jr.", ("John", "Smith")),
    ("Cher", ("Cher", "")),
    ("", ("", "")),
])
def test_split_full_name(full, expected):
    assert collect.split_full_name(full) == expected


def test_retry_after():
    assert collect.retry_after_s({"retry-after": "30"}) == 30
    assert collect.retry_after_s({"x-ratelimit-reset": "1100"}, now=1000) == 100
    assert collect.retry_after_s({}) == 60


def test_state_keeps_collect_section(tmp_path):
    s = enrich.State(tmp_path / "s.json")
    collect.tool_state(s, "apollo")["searched"]["acme.com"] = "2026-01-01"
    s.save()
    again = enrich.State(tmp_path / "s.json")
    assert again.data["collect"]["apollo"]["searched"] == {"acme.com": "2026-01-01"}


# --------------------------------------------------------------------------
# Apollo
# --------------------------------------------------------------------------
def test_apollo_search_reveal_and_pattern(tmp_path):
    people = [apollo_person(P1, "Jane", "Doe", "Chief Information Security Officer"),
              apollo_person(P2, "Bob", "Stone", "Director of IT", status="unavailable"),
              apollo_person(P3, "Li", "W.", "VP Security", obf="W***g"),
              apollo_person(P4, "Out", "Sider", "CEO", domain="other.com")]
    out, (drv,), state, res, counts, logs = run_pass(tmp_path, [(collect.ApolloWeb, apollo_routes(people))])
    rows = {r["first"]: r for r in lf.read_csv_rows(out / "people.csv")}
    assert rows["Jane"]["email"] == "jane.doe@acme.com"
    assert "apollo-web:reveal; email=apollo:verified" in rows["Jane"]["source"]
    # The unlocked address taught the format, so Bob is guessed with it (default would be b.stone).
    assert rows["Bob"]["email"] == "bob.stone@acme.com"
    assert "email=guessed:first.last" in rows["Bob"]["source"]
    assert "Out" not in rows
    review = lf.read_csv_rows(out / "review.csv")
    assert [r["first"] for r in review] == ["Li"] and review[0]["status"] == "name_only"
    assert state.pattern("acme.com") == "first.last"
    ts = state.data["collect"]["apollo"]
    assert P1 in ts["revealed"] and "acme.com" in ts["searched"]
    assert drv.paths().count("/api/v1/mixed_people/add_to_my_prospects") == 1
    search = next(c for c in drv.calls if c["path"] == "/api/v1/mixed_people/search")
    assert search["body"]["q_organization_domains_list"] == ["acme.com"]
    assert search["csrfCookie"] == "X-CSRF-TOKEN"
    assert res.counts["apollo_reveals"] == 1


def test_hidden_surname_guessed_when_format_needs_only_initial():
    p = collect.Person("apollo", P3, "Tyler", "B.", "CRO", surname_hidden=True)
    target, row = collect.name_row(lf, "acme.com", p, "Acme", "firstl")
    assert target == "people" and row["email"] == "tylerb@acme.com"
    target, row = collect.name_row(lf, "acme.com", p, "Acme", "first.last")
    assert target == "review" and row["status"] == "name_only"


def test_apollo_no_credits_mode_never_reveals(tmp_path):
    people = [apollo_person(P1, "Jane", "Doe", "CISO")]
    out, (drv,), *_ = run_pass(tmp_path, [(collect.ApolloWeb, apollo_routes(people))],
                               opts=collect.Options(spend_credits=False))
    assert "/api/v1/mixed_people/add_to_my_prospects" not in drv.paths()
    assert lf.read_csv_rows(out / "people.csv")[0]["email"] == "j.doe@acme.com"


def test_apollo_zero_credits_never_reveals(tmp_path):
    people = [apollo_person(P1, "Jane", "Doe", "CISO")]
    _, (drv,), *_ = run_pass(tmp_path, [(collect.ApolloWeb, apollo_routes(people, credits=(10, 10)))])
    assert "/api/v1/mixed_people/add_to_my_prospects" not in drv.paths()


def test_apollo_monthly_cap(tmp_path):
    people = [apollo_person(P1, "Jane", "Doe", "CISO")]
    out = tmp_path / "out"
    write_people(out)
    s = enrich.State(out / enrich.STATE_FILE)
    collect.tool_state(s, "apollo")["months"][enrich.month_key()] = {"reveals": 40}
    s.save()
    _, (drv,), *_ = run_pass(tmp_path, [(collect.ApolloWeb, apollo_routes(people))])
    assert "/api/v1/mixed_people/add_to_my_prospects" not in drv.paths()


def test_apollo_challenge_clears_after_page_load(tmp_path):
    people = [apollo_person(P1, "Jane", "Doe", "CISO")]
    routes = apollo_routes(people)
    routes[("POST", "/api/v1/mixed_people/search")] = [TURNSTILE, J({"people": people})]
    out, (drv,), _, res, *_ = run_pass(tmp_path, [(collect.ApolloWeb, routes)],
                                       opts=collect.Options(spend_credits=False))
    assert len(drv.visits) == 1 and "acme.com" in drv.visits[0]
    assert not res.stops
    assert lf.read_csv_rows(out / "people.csv")


def test_apollo_challenge_that_stays_stops(tmp_path):
    routes = apollo_routes([])
    routes[("POST", "/api/v1/mixed_people/search")] = [TURNSTILE]
    out, (drv,), _, res, *_ = run_pass(tmp_path, [(collect.ApolloWeb, routes)], domains=("acme.com", "beta.com"))
    assert len(drv.visits) == 1
    assert any("human check" in s for s in res.stops)
    assert drv.paths().count("/api/v1/mixed_people/search") == 2     # no third try, no second domain
    assert not lf.read_csv_rows(out / "people.csv")


def test_apollo_signed_out_stops_before_searching(tmp_path):
    routes = apollo_routes([])
    routes[("GET", "/api/v1/auth/check")] = [J({"is_logged_in": False})]
    _, (drv,), _, res, *_ = run_pass(tmp_path, [(collect.ApolloWeb, routes)])
    assert any("signed out" in s for s in res.stops)
    assert "/api/v1/mixed_people/search" not in drv.paths()


def test_known_person_is_skipped(tmp_path):
    people = [apollo_person(P2, "Bob", "Stone", "Director of IT", status="unavailable")]
    rows = [dict(email="bob.stone@acme.com", first="Bob", last="Stone", company="Acme", domain="acme.com",
                 status="valid", confidence=0.9, source="published")]
    out, _, _, res, counts, _ = run_pass(tmp_path, [(collect.ApolloWeb, apollo_routes(people))], rows=rows)
    assert counts["added"] == 0
    assert len(lf.read_csv_rows(out / "people.csv")) == 1


def test_daily_cap_and_refresh(tmp_path):
    people = [apollo_person(P2, "Bob", "Stone", "Director", status="unavailable")]
    opts = collect.Options(searches_per_day=1)
    _, (drv,), state, res, *_ = run_pass(tmp_path, [(collect.ApolloWeb, apollo_routes(people))],
                                         domains=("acme.com", "beta.com"), opts=opts)
    assert drv.paths().count("/api/v1/mixed_people/search") == 1
    assert any("daily search cap" in s for s in res.stops)
    # Second run the same day: acme.com was searched recently and the cap is still used up.
    _, (drv2,), *_ = run_pass(tmp_path, [(collect.ApolloWeb, apollo_routes(people))],
                              domains=("acme.com",), opts=opts)
    assert "/api/v1/mixed_people/search" not in drv2.paths()


# --------------------------------------------------------------------------
# ContactOut
# --------------------------------------------------------------------------
def test_contactout_search_and_reveal_keeps_only_work_email(tmp_path):
    items = [co_item("sam-lee-1", "Sam Lee", "Head of Security"),
             co_item("x-y", "Xavier Young", "CTO", domain="else.com")]
    out, (drv,), state, res, *_ = run_pass(tmp_path, [(collect.ContactOutWeb, co_routes(items))])
    rows = lf.read_csv_rows(out / "people.csv")
    assert [r["email"] for r in rows] == ["sam.lee@acme.com"]
    assert "email=contactout:guess" in rows[0]["source"]
    assert rows[0]["linkedin"] == "https://www.linkedin.com/in/sam-lee-1"
    assert "hotmail" not in (out / "people.csv").read_text(encoding="utf-8")
    assert state.pattern("acme.com") is None             # a ContactOut guess teaches nothing
    search = next(c for c in drv.calls if "company=" in c["path"])
    assert "company=Acme" in search["path"] and "seniority=founder|c_suite" in search["path"]
    assert search["inertia"] is True
    reveal = next(c for c in drv.calls if c["path"] == "/dashboard/search/reveal_profile")
    assert reveal["body"] == {"liVanity": "sam-lee-1"} and reveal["csrfHeader"] == "X-XSRF-TOKEN"


def test_contactout_no_credit_writes_guess(tmp_path):
    items = [co_item("sam-lee-1", "Sam Lee", "Head of Security")]
    out, (drv,), *_ = run_pass(tmp_path, [(collect.ContactOutWeb, co_routes(items, credit=0))])
    assert "/dashboard/search/reveal_profile" not in drv.paths()
    r = lf.read_csv_rows(out / "people.csv")[0]
    assert r["email"] == "s.lee@acme.com" and "ContactOut has a work email" in r["source"]


def test_contactout_signed_out(tmp_path):
    routes = co_routes([])
    routes[("GET", "/dashboard/search")] = [J({}, 200, url="https://contactout.com/login")]
    _, _, _, res, *_ = run_pass(tmp_path, [(collect.ContactOutWeb, routes)])
    assert any("signed out" in s for s in res.stops)


def test_contactout_429_short_wait_then_ok(tmp_path):
    slept = []
    items = [co_item("sam-lee-1", "Sam Lee", "Head of Security")]
    routes = co_routes(items, credit=0)
    routes[("GET", "/dashboard/search")] = [J(co_props(credit=0)), J({}, 429, {"retry-after": "30"}),
                                            J(co_props(items, credit=0))]
    out = tmp_path / "out"
    write_people(out)
    drv = FakeDriver(routes)
    t = collect.ContactOutWeb(drv, sleep=slept.append)
    state = enrich.State(out / enrich.STATE_FILE)
    res = collect.run(lf, out, ["acme.com"], collect.Options(), [t], state, log=lambda *_: None)
    assert 32 in [round(s) for s in slept]
    assert res.counts["contactout_names"] == 1


def test_contactout_429_long_wait_stops(tmp_path):
    routes = co_routes([])
    routes[("GET", "/dashboard/search")] = [J(co_props()), J({}, 429, {"retry-after": "900"})]
    _, _, _, res, *_ = run_pass(tmp_path, [(collect.ContactOutWeb, routes)])
    assert any("rate limit" in s for s in res.stops)


def test_unlocked_email_improves_existing_guess(tmp_path):
    out = tmp_path / "out"
    write_people(out, [dict(email="s.lee@acme.com", first="Sam", last="Lee", company="Acme", domain="acme.com",
                            status="unverified", confidence=0.6, source="website; email=guessed:f.last")])
    p = collect.Person("contactout", "sam-lee-1", "Sam", "Lee", "Head of Security")
    row, learned = collect.reveal_row(lf, "acme.com", p, {"emails": [("sam.lee@acme.com", "found", False)]}, "Acme")
    assert learned == "first.last"
    res = enrich.Result(new=[row])
    counts = enrich.merge(lf, out, res, {})
    assert counts["updated"] == 1
    r = lf.read_csv_rows(out / "people.csv")[0]
    assert r["email"] == "sam.lee@acme.com" and "email=contactout:found" in r["source"]


def test_two_tools_do_not_duplicate_a_person(tmp_path):
    people = [apollo_person(P1, "Sam", "Lee", "Head of Security", status="unavailable")]
    items = [co_item("sam-lee-1", "Sam Lee", "Head of Security", work_hint=False)]
    out, *_ = run_pass(tmp_path, [(collect.ApolloWeb, apollo_routes(people)),
                                  (collect.ContactOutWeb, co_routes(items, credit=0))])
    assert [r["first"] for r in lf.read_csv_rows(out / "people.csv")] == ["Sam"]


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def test_cli_collect_without_chrome_is_a_clean_skip(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    write_people(out)

    def boom(_url):
        raise enrich.ProviderStop("no collector Chrome is listening")
    monkeypatch.setattr(collect, "CdpDriver", boom)
    assert lf.main(["--collect", "--out", str(out)]) == 0
    cap = capsys.readouterr()
    assert "Collect skipped" in cap.out + cap.err


def test_cli_rejects_unknown_tool(tmp_path):
    with pytest.raises(SystemExit):
        lf.main(["--collect", "--out", str(tmp_path), "--collect-tools", "lusha"])
