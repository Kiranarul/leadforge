"""Tests for the GetProspect / Lusha API clients. No network: a fake requests session answers."""

import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collect  # noqa: E402
import enrich  # noqa: E402
import freeapis  # noqa: E402
import leadforge as lf  # noqa: E402

KEY = "test-key-not-real-123"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)


class R:
    def __init__(self, body=None, status=200, headers=None):
        self.status_code = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._body = body if body is not None else {}

    def json(self):
        return self._body


class FakeSession:
    """Routes by (method, path). Each route is a list of responses; the last one repeats."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls = []

    def request(self, method, url, json=None, headers=None, timeout=None):
        path = urlparse(url).path
        self.calls.append({"method": method, "path": path, "body": json, "headers": headers})
        seq = self.routes.get((method, path))
        if not seq:
            return R({}, 404)
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        return r(json) if callable(r) else r

    def paths(self):
        return [c["path"] for c in self.calls]


class Sleeps(list):
    def __call__(self, s):
        self.append(s)


def write_people(out: Path, rows=()):
    out.mkdir(parents=True, exist_ok=True)
    lf.Outputs(out).ensure()
    lf.write_csv_atomic(out / "people.csv", [lf.make_row(**r) for r in rows])


def run_pass(tmp_path, clients, domains=("acme.com",), opts=None, state_setup=None):
    out = tmp_path / "out"
    if not (out / "people.csv").exists():
        write_people(out)
    state = enrich.State(out / enrich.STATE_FILE)
    if state_setup:
        state_setup(state)
    logs = []
    res = collect.run(lf, out, list(domains), opts or collect.Options(
        reveals_per_month=dict(freeapis.REVEALS_PER_MONTH)), clients, state, log=logs.append)
    counts = enrich.merge(lf, out, res, res.patterns)
    return out, state, res, counts, logs


# --------------------------------------------------------------------------
# GetProspect
# --------------------------------------------------------------------------
GP_CREDITS = ("GET", "/v2/credits")
GP_SEARCH = ("POST", "/v2/people/search")
GP_ENRICH = ("POST", "/v2/people/enrich")


def gp_person(pid, first, last, title, site="https://www.acme.com", status="valid"):
    return {"id": pid, "first_name": first, "last_name": last, "linkedin_url": "",
            "email": {"status": status, "address": None, "revealed": False},
            "primary_position": {"job_title": title, "company": {"name": "Acme Corp", "website": site}}}


def gp_routes(people, credits=49, reveal=None):
    return {
        GP_CREDITS: [R({"data": {"email_search": {"available": credits}}})],
        GP_SEARCH: [R({"data": people, "metadata": {}})],
        GP_ENRICH: [reveal or R({"success": True, "data": {
            "first_name": "Jane", "last_name": "Doe", "mobile_phone": "+1 555 0100",
            "email": {"status": "valid", "address": "jane.doe@acme.com", "revealed": True}}})],
    }


def gp(routes, sleep=None):
    s = FakeSession(routes)
    return freeapis.GetProspectApi(KEY, session=s, sleep=sleep if sleep is not None else Sleeps()), s


def test_getprospect_search_reveal_and_pattern(tmp_path):
    people = [gp_person("g1", "Jane", "Doe", "Chief Information Security Officer"),
              gp_person("g2", "Bob", "Stone", "Director of IT", status="not_checked"),
              gp_person("g3", "Out", "Sider", "CEO", site="other.com")]
    t, s = gp(gp_routes(people))
    out, state, res, counts, logs = run_pass(tmp_path, [t])
    rows = {r["first"]: r for r in lf.read_csv_rows(out / "people.csv")}
    assert rows["Jane"]["email"] == "jane.doe@acme.com"
    assert rows["Jane"]["source"] == "getprospect:reveal; email=getprospect:verified"
    assert rows["Bob"]["email"] == "bob.stone@acme.com" and "email=guessed:first.last" in rows["Bob"]["source"]
    assert "Out" not in rows
    assert "+1 555 0100" not in (out / "people.csv").read_text(encoding="utf-8")
    assert state.pattern("acme.com") == "first.last"
    assert t.credits == 48 and res.counts["getprospect_reveals"] == 1
    # Only the hinted person is revealed, never a phone; the search asks for the domain and no emails.
    assert s.paths().count(GP_ENRICH[1]) == 1
    enrich_body = next(c["body"] for c in s.calls if c["path"] == GP_ENRICH[1])
    assert enrich_body == {"data": {"id": "g1"}, "enrich_email": True, "enrich_phone": False}
    search_body = next(c["body"] for c in s.calls if c["path"] == GP_SEARCH[1])
    assert search_body["filters"]["company"]["domain"]["include"] == ["acme.com"]
    assert search_body["enrich_email"] is False
    assert all(c["headers"]["x-api-key"] == KEY for c in s.calls)
    assert not any(KEY in line for line in logs)


def test_getprospect_no_credits_mode_only_searches(tmp_path):
    t, s = gp(gp_routes([gp_person("g1", "Jane", "Doe", "CISO")]))
    out, *_ = run_pass(tmp_path, [t], opts=collect.Options(spend_credits=False))
    assert GP_ENRICH[1] not in s.paths()
    row = lf.read_csv_rows(out / "people.csv")[0]
    assert row["first"] == "Jane" and "email=guessed" in row["source"]


def test_getprospect_402_stops_and_zeroes_credits(tmp_path):
    t, s = gp(gp_routes([gp_person("g1", "Jane", "Doe", "CISO")], reveal=R({}, 402)))
    _, _, res, *_ = run_pass(tmp_path, [t])
    assert t.credits == 0
    assert any("out of credits" in m for m in res.stops)


def test_getprospect_not_found_and_accept_all(tmp_path):
    t, _ = gp(gp_routes([], reveal=R({"success": False, "data": {}})))
    assert t.reveal(collect.Person("getprospect", "g1", "Jane", "Doe")) == {"emails": []}
    t, _ = gp(gp_routes([], credits=5, reveal=R({"success": True, "data": {
        "email": {"status": "accept_all", "address": "jane@acme.com"}}})))
    t.check()
    info = t.reveal(collect.Person("getprospect", "g1", "Jane", "Doe"))
    assert info["emails"] == [("jane@acme.com", "accept_all", False)]
    assert t.credits == 5          # only a valid address is charged


def test_getprospect_searching_retries_once():
    sleeps = Sleeps()
    routes = gp_routes([])
    routes[GP_ENRICH] = [R({"success": True, "data": {"email": {"status": "searching", "retry_after": 5}}}),
                         R({"success": True, "data": {"email": {"status": "valid", "address": "a.b@acme.com"}}})]
    t, s = gp(routes, sleep=sleeps)
    info = t.reveal(collect.Person("getprospect", "g1", "A", "B"))
    assert info["emails"] == [("a.b@acme.com", "verified", False)]
    assert s.paths().count(GP_ENRICH[1]) == 2 and 6 in sleeps


def test_429_short_wait_then_ok():
    sleeps = Sleeps()
    routes = gp_routes([])
    routes[GP_CREDITS] = [R({}, 429, {"Retry-After": "10"}),
                          R({"data": {"email_search": {"available": 3}}})]
    t, _ = gp(routes, sleep=sleeps)
    t.check()
    assert t.credits == 3 and 11 in sleeps


@pytest.mark.parametrize("resp", [
    R({"payload": {"code": "monthly_limit_reached"}}, 429, {"Retry-After": "5"}),
    R({}, 429, {"Retry-After": "3600"}),
])
def test_429_plan_limit_or_long_wait_stops(resp):
    sleeps = Sleeps()
    routes = gp_routes([])
    routes[GP_CREDITS] = [resp, R({"data": {"email_search": {"available": 3}}})]
    t, s = gp(routes, sleep=sleeps)
    with pytest.raises(enrich.ProviderStop):
        t.check()
    assert len(s.calls) == 1 and not any(x > 100 for x in sleeps)


def test_refused_key_message_has_no_secret(tmp_path):
    routes = gp_routes([])
    routes[GP_CREDITS] = [R({"error": KEY}, 401)]
    t, _ = gp(routes)
    _, _, res, _, logs = run_pass(tmp_path, [t])
    assert res.stops == ["GetProspect: key refused (HTTP 401)"]
    assert not any(KEY in m for m in res.stops + logs)


def test_getprospect_daily_search_cap(tmp_path):
    t, s = gp(gp_routes([gp_person("g1", "Jane", "Doe", "CISO")]))
    t.max_searches_per_day = 1
    _, _, res, *_ = run_pass(tmp_path, [t], domains=("acme.com", "beta.com"),
                             opts=collect.Options(spend_credits=False))
    assert s.paths().count(GP_SEARCH[1]) == 1
    assert any("daily search cap (1)" in m for m in res.stops)


# --------------------------------------------------------------------------
# Lusha
# --------------------------------------------------------------------------
L_USAGE = ("GET", "/v3/account/usage")
L_SEARCH = ("POST", "/v3/contacts/prospecting")
L_ENRICH = ("POST", "/v3/contacts/enrich")


def lusha_person(pid, first, last, title, domain="acme.com", emails=True):
    return {"id": pid, "firstName": first, "lastName": last, "jobTitle": {"title": title},
            "company": {"name": "Acme Corp", "domain": domain}, "socialLinks": {},
            "has": ["emails"] if emails else ["phones"],
            "canReveal": [{"field": "emails", "credits": 1, "availability": "available"}] if emails else []}


def lusha_routes(people, remaining=39, daily_left=90, reveal=None):
    hdr = {"x-daily-requests-left": str(daily_left)}
    return {
        L_USAGE: [R({"credits": {"total": 40, "used": 40 - (remaining or 0), "remaining": remaining},
                     "rateLimits": {"daily": {"remaining": daily_left}}}, headers=hdr)],
        L_SEARCH: [R({"results": people, "billing": {"creditsCharged": 1}}, headers=hdr)],
        L_ENRICH: [reveal or R({"results": [{"id": "l1", "firstName": "Jane", "lastName": "Doe", "emails": [
            {"email": "jane@gmail.com", "type": "private", "confidence": "A+"},
            {"email": "jane.doe@acme.com", "type": "work", "confidence": "A+"}], "phones": [
            {"number": "+1 555 0100"}]}], "billing": {"creditsCharged": 1}}, headers=hdr)],
    }


def lusha(routes):
    s = FakeSession(routes)
    return freeapis.LushaApi(KEY, session=s, sleep=Sleeps()), s


def test_lusha_search_reveal_keeps_only_work_email(tmp_path):
    t, s = lusha(lusha_routes([lusha_person("l1", "Jane", "Doe", "CISO"),
                               lusha_person("l2", "Bob", "Stone", "Director of IT", emails=False),
                               lusha_person("l3", "Out", "Sider", "CEO", domain="other.com")]))
    out, state, res, *_ = run_pass(tmp_path, [t])
    text = (out / "people.csv").read_text(encoding="utf-8")
    rows = {r["first"]: r for r in lf.read_csv_rows(out / "people.csv")}
    assert rows["Jane"]["email"] == "jane.doe@acme.com"
    assert rows["Jane"]["source"] == "lusha:reveal; email=lusha:found"
    assert rows["Bob"]["email"] == "bob.stone@acme.com"
    assert "Out" not in rows and "gmail" not in text and "555" not in text
    assert t.credits == 37                       # 1 search + 1 reveal
    enrich_body = next(c["body"] for c in s.calls if c["path"] == L_ENRICH[1])
    assert enrich_body == {"ids": ["l1"], "reveal": ["emails"], "waterfallEnabled": False}
    search_body = next(c["body"] for c in s.calls if c["path"] == L_SEARCH[1])
    assert search_body["filters"]["companies"]["include"]["domains"] == ["acme.com"]
    assert all(c["headers"]["api_key"] == KEY for c in s.calls)
    ts = state.data["collect"]["lusha"]
    assert ts["months"][enrich.month_key()] == {"searches": 1, "reveals": 1}


@pytest.mark.parametrize("opts,remaining,msg", [
    (collect.Options(spend_credits=False), 39, "skipped with --no-credits"),
    (None, 0, "no credits left this month"),
])
def test_lusha_search_costs_credits_so_it_is_skipped(tmp_path, opts, remaining, msg):
    t, s = lusha(lusha_routes([lusha_person("l1", "Jane", "Doe", "CISO")], remaining=remaining))
    _, _, res, *_ = run_pass(tmp_path, [t], opts=opts)
    assert s.paths() == [L_USAGE[1]]
    assert any(msg in m for m in res.stops)


def test_lusha_low_daily_window_stops(tmp_path):
    t, s = lusha(lusha_routes([], daily_left=2))
    _, _, res, *_ = run_pass(tmp_path, [t])
    assert s.paths() == [L_USAGE[1]]
    assert any("daily request limit" in m for m in res.stops)


def test_lusha_monthly_search_cap(tmp_path):
    t, s = lusha(lusha_routes([lusha_person("l1", "Jane", "Doe", "CISO")]))

    def preset(state):
        collect.tool_state(state, "lusha")["months"][enrich.month_key()] = {"searches": 100, "reveals": 3}
    _, _, res, *_ = run_pass(tmp_path, [t], state_setup=preset)
    assert L_SEARCH[1] not in s.paths()
    assert any("monthly search cap (100)" in m for m in res.stops)


@pytest.mark.parametrize("remaining,searched", [(29, True), (None, False)])
def test_lusha_live_balance_decides_after_20_searches(tmp_path, remaining, searched):
    t, s = lusha(lusha_routes([lusha_person("l1", "Jane", "Doe", "CISO")], remaining=remaining))

    def preset(state):
        collect.tool_state(state, "lusha")["months"][enrich.month_key()] = {"searches": 20, "reveals": 10}
    _, _, res, *_ = run_pass(tmp_path, [t], state_setup=preset)
    assert (L_SEARCH[1] in s.paths()) is searched
    assert any("monthly search cap (20)" in m for m in res.stops) is not searched


def test_lusha_out_of_credits_status():
    t, _ = lusha(lusha_routes([], reveal=R({"status": "OUT_OF_CREDITS", "results": []})))
    t.check()
    assert t.reveal(collect.Person("lusha", "l1", "Jane", "Doe")) == {"emails": []}
    assert t.credits == 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def test_cli_enrich_with_only_free_api_keys(tmp_path, monkeypatch, capsys):
    for k in ("HUNTER_API_KEY", "HUNTER_API_KEY_FILE",
              "GETPROSPECT_API_KEY_FILE", "LUSHA_API_KEY_FILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GETPROSPECT_API_KEY", KEY)
    monkeypatch.setenv("LUSHA_API_KEY", KEY + "-l")
    sessions = {}

    def make(cls, routes):
        def build(key):
            s = FakeSession(routes)
            sessions[cls.name] = s
            return cls(key, session=s, sleep=Sleeps())
        return build
    monkeypatch.setitem(freeapis.CLIENTS, "getprospect", make(freeapis.GetProspectApi, gp_routes(
        [gp_person("g1", "Jane", "Doe", "CISO")])))
    monkeypatch.setitem(freeapis.CLIENTS, "lusha", make(freeapis.LushaApi, lusha_routes(
        [lusha_person("l9", "Ravi", "Kumar", "VP Engineering")], reveal=R({"results": [
            {"id": "l9", "firstName": "Ravi", "lastName": "Kumar",
             "emails": [{"email": "ravi.kumar@acme.com", "type": "work", "confidence": "A"}]}]}))))
    out = tmp_path / "out"
    write_people(out)
    (tmp_path / "d.txt").write_text("acme.com\n", encoding="utf-8")
    assert lf.main(["--enrich", "--out", str(out), "--domains", str(tmp_path / "d.txt")]) == 0
    emails = {r["email"] for r in lf.read_csv_rows(out / "people.csv")}
    assert {"jane.doe@acme.com", "ravi.kumar@acme.com"} <= emails
    printed = capsys.readouterr()
    assert KEY not in printed.out + printed.err
    assert "GetProspect 1 search(es) and 1 reveal(s) this run" in printed.out + printed.err
    assert set(sessions) == {"getprospect", "lusha"}


def test_cli_no_free_api_flags_skip_them(tmp_path, monkeypatch):
    for k in ("HUNTER_API_KEY", "HUNTER_API_KEY_FILE",
              "GETPROSPECT_API_KEY_FILE", "LUSHA_API_KEY_FILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GETPROSPECT_API_KEY", KEY)
    monkeypatch.setenv("LUSHA_API_KEY", KEY)
    out = tmp_path / "out"
    write_people(out)
    assert lf.main(["--enrich", "--out", str(out), "--no-getprospect", "--no-lusha"]) == 0
    assert not (out / enrich.STATE_FILE).exists()


# --------------------------------------------------------------------------
# Shared people pass (collect.py)
# --------------------------------------------------------------------------
def test_state_keeps_collect_section(tmp_path):
    s = enrich.State(tmp_path / "s.json")
    collect.tool_state(s, "getprospect")["searched"]["acme.com"] = "2026-01-01"
    s.save()
    again = enrich.State(tmp_path / "s.json")
    assert again.data["collect"]["getprospect"]["searched"] == {"acme.com": "2026-01-01"}


def test_hidden_surname_guessed_when_format_needs_only_initial():
    p = collect.Person("lusha", "l9", "Tyler", "B.", "CRO", surname_hidden=True)
    target, row = collect.name_row(lf, "acme.com", p, "Acme", "firstl")
    assert target == "people" and row["email"] == "tylerb@acme.com"
    target, row = collect.name_row(lf, "acme.com", p, "Acme", "first.last")
    assert target == "review" and row["status"] == "name_only"


def test_revealed_email_improves_existing_guess(tmp_path):
    out = tmp_path / "out"
    write_people(out, [dict(email="s.lee@acme.com", first="Sam", last="Lee", company="Acme", domain="acme.com",
                            status="unverified", confidence=0.6, source="website; email=guessed:f.last")])
    p = collect.Person("getprospect", "g7", "Sam", "Lee", "Head of Security")
    row, learned = collect.reveal_row(lf, "acme.com", p, {"emails": [("sam.lee@acme.com", "valid", False)]}, "Acme")
    assert learned == "first.last"
    counts = enrich.merge(lf, out, enrich.Result(new=[row]), {})
    assert counts["updated"] == 1
    r = lf.read_csv_rows(out / "people.csv")[0]
    assert r["email"] == "sam.lee@acme.com" and "email=getprospect:valid" in r["source"]


def test_collect_prioritizes_larger_companies_and_reveals_up_to_default_three(tmp_path):
    out = tmp_path / "out"
    write_people(out)
    import companyinfo
    companyinfo.write_rows(lf, out / companyinfo.FILE, [
        {k: ("tiny.com" if k == "domain" else "4" if k == "employees" else "") for k in companyinfo.FIELDS},
        {k: ("big.org" if k == "domain" else "250" if k == "employees" else "") for k in companyinfo.FIELDS},
    ])
    searched = []

    class MultiGP(freeapis.GetProspectApi):
        def search(self, domain, company):
            searched.append(domain)
            return [collect.Person("getprospect", f"{domain}-{i}", f"Pat{i}", "Lee", "CISO",
                                   company, email_hint=True) for i in range(4)]

        def reveal(self, person):
            return {"emails": [(f"{person.first.lower()}@{searched[-1]}", "valid", False)],
                    "first": person.first, "last": person.last, "title": person.title}

    s = FakeSession({GP_CREDITS: [R({"data": {"email_search": {"available": 20}}})]})
    t = MultiGP(KEY, session=s, sleep=Sleeps())
    state = enrich.State(out / enrich.STATE_FILE)
    opts = collect.Options(reveals_per_domain=collect.REVEALS_PER_DOMAIN, reveals_per_month={"getprospect": 20})
    res = collect.run(lf, out, ["tiny.com", "alpha.com", "big.org"], opts, [t], state, log=lambda _m: None)
    assert searched == ["big.org", "alpha.com", "tiny.com"]
    assert res.counts["getprospect_reveals"] == 9


def test_cmd_enrich_runs_apollo_before_people_apis(tmp_path, monkeypatch):
    import companyinfo
    for k in ("HUNTER_API_KEY", "HUNTER_API_KEY_FILE", "LUSHA_API_KEY", "LUSHA_API_KEY_FILE",
              "GETPROSPECT_API_KEY_FILE", "APOLLO_API_KEY_FILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("APOLLO_API_KEY", KEY)
    monkeypatch.setenv("GETPROSPECT_API_KEY", KEY)
    calls = []

    class FakeApollo:
        def __init__(self, _k):
            self.limits = {}

        def check(self):
            pass

        def lookup(self, domain):
            calls.append(("apollo", domain))
            return {"name": "Big Corp", "primary_domain": domain, "estimated_num_employees": 120 if domain == "big.org" else 3}

        def low(self):
            return None

    class OrderGP(freeapis.GetProspectApi):
        def check(self):
            self.credits = 5

        def search(self, domain, _company):
            calls.append(("getprospect", domain))
            return []

    monkeypatch.setattr(companyinfo, "ApolloOrg", FakeApollo)
    monkeypatch.setitem(freeapis.CLIENTS, "getprospect", lambda key: OrderGP(key, sleep=Sleeps()))
    out = tmp_path / "out"
    write_people(out)
    dfile = tmp_path / "d.txt"
    dfile.write_text("small.com\nbig.org\n", encoding="utf-8")
    assert lf.main(["--enrich", "--out", str(out), "--domains", str(dfile)]) == 0
    assert [c[0] for c in calls[:2]] == ["apollo", "apollo"]
    assert [c[1] for c in calls[2:]] == ["big.org", "small.com"]


def test_collect_rotates_across_two_keys_with_global_domain_dedupe(tmp_path):
    searched = []

    class RotGP(freeapis.GetProspectApi):
        def __init__(self, key, fail_search=False):
            super().__init__(key, sleep=Sleeps())
            self.fail_search = fail_search

        def check(self):
            self.credits = 5

        def search(self, domain, _company):
            searched.append((self.key, domain))
            if self.fail_search:
                raise enrich.ProviderStop("daily limit reached")
            return [collect.Person("getprospect", f"id-{domain}", "Ada", "Lovelace", "CEO", company=domain, email_hint=True)]

        def reveal(self, person):
            return {"emails": [(f"ada@{person.company}", "verified", False)]}

    out = tmp_path / "out"
    write_people(out)
    state = enrich.State(out / enrich.STATE_FILE)
    k1, k2 = "gp-key-one-111", "gp-key-two-222"
    res = collect.run(lf, out, ["acme.com", "beta.com"],
                      collect.Options(reveals_per_domain=1, reveals_per_month={"getprospect": 50}),
                      [RotGP(k1, fail_search=True), RotGP(k2, fail_search=False)], state, log=lambda _m: None)
    assert res.counts["getprospect_searches"] == 2
    assert res.counts["getprospect_reveals"] == 2
    assert [d for k, d in searched if k == k2] == ["acme.com", "beta.com"]
    assert any("GetProspect #1" in s for s in res.stops)
    raw = (out / enrich.STATE_FILE).read_text(encoding="utf-8")
    assert k1 not in raw and k2 not in raw
