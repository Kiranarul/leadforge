"""Tests for the research assistant's results, its work list and the US register."""

import csv
import socket
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import apiverify  # noqa: E402
import automation  # noqa: E402
import enrich  # noqa: E402
import leadforge as lf  # noqa: E402
import postroom_sync  # noqa: E402
import register  # noqa: E402
import research  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)


NOW = "2026-12-29T10:00:00Z"
PAGES = {
    "https://acme.com/team": ("ok", "Jane Doe, CISO. Write to jane.doe@acme.com. Raj Kumar, Head of IT, raj.kumar@acme.com"),
    "https://acme.com/old": ("gone", ""), "https://shy.com/x": ("blocked", ""),
    "https://acme.com/other": ("ok", "Contact Mary Major at the front desk"),
}


def person(name="Jane Doe", email="jane.doe@acme.com", page="https://acme.com/team", **kw):
    return {"name": name, "title": "CISO", "email": email, "page_link": page, "email_page_link": page, "page_year": "", "email_page_year": "", **kw}


def result(people=(), kind="find_person", site="acme.com", outcome="found", n=1, item=None, **kw):
    return {"id": n, "type": kind, "item": {"organisation": "Acme", "website": site, **(item or {})}, "result": {"outcome": outcome, "people": list(people), **kw}}


def setup_rows(out, people=(), catchall=(), review=()):
    for name, rows in (("people.csv", people), ("catchall.csv", catchall), ("review.csv", review)):
        lf.write_csv_atomic(out / name, [lf.make_row(**r) for r in rows])


def merge(out, *results):
    return research.apply(list(results), out, open_page=lambda u: PAGES[u], now=NOW)


def rows(out, name="people.csv"):
    return {r["last"]: r for r in lf.read_csv_rows(out / name)}


def test_only_what_stands_on_the_page_is_accepted(tmp_path):
    setup_rows(tmp_path)
    handled, _, c = merge(tmp_path, result([
        person(), person("Mary Major", "mary.major@acme.com", "https://acme.com/other"),      # she is there, the address is not
        person("John Ghost", "john.ghost@acme.com"), person("Old Link", "old.link@acme.com", "https://acme.com/old"),
        person("Raj Kumar", "info@acme.com")]))
    got = rows(tmp_path)
    assert set(got) == {"Doe", "Major", "Kumar"}
    assert (got["Doe"]["email"], got["Doe"]["status"]) == ("jane.doe@acme.com", "unverified")        # still has to pass the check
    assert "email=published" in got["Doe"]["source"] and "guessed" in got["Major"]["source"] and "guessed" in got["Kumar"]["source"]
    assert (c["not_on_page"], c["email_not_on_page"]) == (2, 1)
    assert handled[0]["verdict"] == "added"


def test_a_page_that_refuses_us_is_marked_and_never_counts_as_published(tmp_path):
    setup_rows(tmp_path)
    merge(tmp_path, result([person("Ann Shy", "ann.shy@shy.com", "https://shy.com/x")], site="shy.com"))
    r = rows(tmp_path)["Shy"]
    assert "email=reported" in r["source"] and "email=published" not in r["source"]


def test_a_verified_lead_is_never_changed(tmp_path):
    old = dict(email="jdoe@acme.com", first="Jane", last="Doe", title="Boss", domain="acme.com", status="valid", verified_at="2026-12-01T00:00:00Z", source="hunter")
    setup_rows(tmp_path, [old])
    handled, _, _ = merge(tmp_path, result([person()]), result([], "check_person", n=2, still_there="no", item={"person": {"name": "Jane Doe"}}))
    assert {k: rows(tmp_path)["Doe"][k] for k in old} == old
    assert [h["verdict"] for h in handled] == ["known", "look"]


def test_two_matching_addresses_teach_the_format_and_fix_open_guesses(tmp_path):
    guess = lambda f, l, s: dict(email=f"{f[0].lower()}.{l.lower()}@acme.com", first=f, last=l, domain="acme.com", status=s, source="site; email=guessed:f.last", verified_at="x")
    setup_rows(tmp_path, [guess("Amy", "Poe", "unverified"), {**guess("Bo", "Roe", "valid"), "verified_at": "2026-12-01"}], [guess("Cy", "Loe", "catchall")])
    _, _, c = merge(tmp_path, result([person(), person("Raj Kumar", "raj.kumar@acme.com")]))
    assert c["formats"] == 2
    assert rows(tmp_path)["Poe"]["email"] == "amy.poe@acme.com" and rows(tmp_path)["Poe"]["verified_at"] == ""
    assert rows(tmp_path)["Roe"]["email"] == "b.roe@acme.com" and rows(tmp_path, "catchall.csv")["Loe"]["email"] == "cy.loe@acme.com"
    assert enrich.State(tmp_path / "enrich-state.json").pattern("acme.com") == "first.last"


@pytest.mark.parametrize("samples, want", [
    ([("Jane", "Doe", "jane.doe@a.com")], None),
    ([("Jane", "Doe", "jane.doe@a.com"), ("Raj", "Kumar", "rkumar@a.com")], None),
    ([("Jane", "Doe", "jane.doe@b.org"), ("Raj", "Kumar", "raj.kumar@b.org")], ("first.last", "b.org")),
    ([("Marisol", "Hernandez-Martinez", "marisol.hernandez-martinez@a.com"), ("Tara", "Murphy", "tara.murphy@a.com")], ("first.last", "a.com")),
    ([("Jill", "O'Hara", "johara1@a.com"), ("Margarita", "Oksenkrug", "moksenkrug@a.com")], ("flast", "a.com")),
    ([("Lori-Ann", "Perrault", "lori_perrault@a.com"), ("Jennifer", "Riekert", "jennifer_riekert@a.com")], ("first_last", "a.com"))])
def test_a_format_needs_two_people_who_agree(samples, want):
    assert research.learn(samples) == want


def test_staff_mail_on_another_domain_is_checked_there(tmp_path):
    setup_rows(tmp_path, [], [dict(email="a.poe@acme.com", first="Amy", last="Poe", domain="acme.com", status="catchall", source="s; email=guessed:f.last")])
    PAGES["https://acme.com/mail"] = ("ok", "Jane Doe jane.doe@group.org Raj Kumar raj.kumar@group.org")
    merge(tmp_path, result([person(email="jane.doe@group.org", page="https://acme.com/mail"), person("Raj Kumar", "raj.kumar@group.org", "https://acme.com/mail")]))
    assert rows(tmp_path, "catchall.csv")["Poe"]["email"] == "amy.poe@group.org"
    plan = apiverify.plan(lf, lf.read_csv_rows(tmp_path / "people.csv"), lf.read_csv_rows(tmp_path / "catchall.csv"), apiverify.State(tmp_path / "v.json"), apiverify.Options())
    assert {d for d, _ in plan} == {"group.org"} and all(c.endswith("@group.org") for _, items in plan for it in items for c in it.cands)


def test_someone_who_left_is_dropped_and_the_successor_added(tmp_path):
    setup_rows(tmp_path, [dict(email="mary.major@acme.com", first="Mary", last="Major", domain="acme.com", status="unverified", source="x; email=guessed:first.last")])
    merge(tmp_path, result([person()], "check_person", still_there="no", item={"person": {"name": "Mary Major", "title": "CIO"}}))
    got = rows(tmp_path)
    assert (got["Major"]["status"], got["Major"]["email"]) == ("invalid", "") and got["Doe"]["email"] == "jane.doe@acme.com"
    assert "person:acme.com:marymajor" not in {i["key"] for i in research.build_queue(tmp_path, [])}


def test_new_websites_go_to_the_list_once(tmp_path):
    setup_rows(tmp_path)
    f = tmp_path / "domains.txt"
    f.write_text("acme.com\n", encoding="utf-8")
    _, pairs, _ = merge(tmp_path, result(kind="register_contact", site="", website="https://www.new-clinic.org/about", website_link="https://acme.com/team"),
                        result([person(page="https://acme.com/team", website="acme.com", organisation="Acme")], "find_companies", site="", n=2))
    assert research.add_domains(f, pairs, set()) == 1 and research.add_domains(f, pairs, set()) == 0
    assert f.read_text(encoding="utf-8").split() [-1] == "new-clinic.org"


def test_published_group_and_guesses_reach_postroom_marked(tmp_path):
    base = dict(domain="acme.com", status="catchall", company="Acme", title="CISO", found_at=NOW)
    setup_rows(tmp_path, [], [dict(base, email="jane.doe@acme.com", first="Jane", last="Doe", source="u; email=published; via=research"),
                              dict(base, email="amy.poe@acme.com", first="Amy", last="Poe", source="u; email=guessed:first.last")])
    lf.write_csv_atomic(tmp_path / "valid.csv", [lf.make_row(**dict(base, email="bo.roe@acme.com", first="Bo", last="Roe", status="valid"))])
    assert research.write_published(tmp_path) == 1
    got = {c["email"]: c["evidence"] for c in postroom_sync.contacts_to_send(tmp_path / "valid.csv")}
    assert got == {"bo.roe@acme.com": "checked", "jane.doe@acme.com": "published", "amy.poe@acme.com": "unchecked"}


def test_work_list_mixes_the_jobs_and_leaves_out_opt_outs(tmp_path):
    setup_rows(tmp_path, [dict(email="a.b@acme.com", first="Al", last="Bo", title="Chief Information Officer", domain="acme.com", status="unverified", source="email=guessed:f.last"),
                          dict(email="c.d@opt.com", first="Cy", last="Do", title="CIO", domain="opt.com", status="unverified", source="email=guessed:f.last"),
                          dict(email="", first="Ed", last="Fo", title="Dean", domain="stuck.org", status="invalid", source="x")])
    (tmp_path / "done.txt").write_text("empty.org\ntiny.org\nsub.opt.com\n", encoding="utf-8")
    register.write_rows(tmp_path / register.FILE, [{"npi": "1", "company": "BIG HOSPITAL", "type": "Hospital", "city": "Boston", "state": "MA", "first": "Ann", "last": "Lee", "title": "COO", "phone": "+16175550100", "sites": "2"}])
    q = research.build_queue(tmp_path, [{"domain": "empty.org", "name": "Empty Hospital", "size": "201-1000"}, {"domain": "tiny.org", "name": "Tiny", "size": "1-10"}], (), ("opt.com",))
    keys = [i["key"] for i in q]
    assert {"person:acme.com:albo", "find:empty.org", "find:stuck.org", "style:stuck.org", "npi:1"} <= set(keys)
    assert not any("opt.com" in k or "tiny" in k for k in keys) and len(keys) == len(set(keys))
    assert {i["type"] for i in q[:12]} == set(research.SHARE)
    assert not any("@" in str(i["payload"]) for i in q)                     # stored addresses never leave LeadForge


@pytest.mark.parametrize("url", ["http://127.0.0.1/x", "http://169.254.169.254/latest", "http://localhost/x", "file:///etc/passwd", "http://db.internal/x", "http://[::1]/"])
def test_pages_on_private_addresses_are_never_opened(url):
    assert research.fetch(url, session=None)[0] == "blocked"


def npi(n, first="ANN", last="LEE", title="COO", org="Big Hospital", updated="2026-01-02", phone="6175550100", status="A"):
    return {"number": n, "addresses": [{"address_purpose": "LOCATION", "city": "BOSTON", "state": "MA"}],
            "basic": {"organization_name": org, "status": status, "last_updated": updated, "authorized_official_first_name": first, "authorized_official_last_name": last,
                      "authorized_official_title_or_position": title, "authorized_official_telephone_number": phone}}


def test_register_keeps_recent_decision_makers_once():
    H = "General Acute Care Hospital"
    got = register.pick([(H, npi(1)), (H, npi(2)), (H, npi(3, "BO", "ROE", "BILLING MANAGER")), (H, npi(4, "CY", "LOE", updated="2015-01-01")), (H, npi(5, "DI", "MOE", status="D")),
                         (H, npi(6, "ED", "POE", "OWNER")), (H, npi(7, "FI", "ZOE", org="COUNTY OF X")), (H, npi(8, "GI", "YOE", phone="12")), ("Home Health", npi(9, "HI", "XOE"))], date(2026, 12, 29))
    assert [(r["first"], r["last"], r["sites"], r["phone"], r["title"]) for r in got] == [("Ann", "Lee", "2", "+16175550100", "COO")]


class NpiSession:
    def __init__(self):
        self.n = 0

    def get(self, *_a, params=None, **_k):
        self.n += 1
        recs = [npi(self.n * 1000 + i, f"A{chr(97 + self.n % 26)}{chr(97 + i % 26)}", f"Lee{chr(97 + i // 26)}{chr(97 + self.n % 26)}", org=f"Org {self.n} {i}", phone=f"{6170000000 + self.n * 1000 + i}") for i in range(120)]
        return type("R", (), {"status_code": 200, "json": lambda _s: {"results": recs}})()


def test_register_stops_at_the_day_target_and_goes_on_the_next_day(tmp_path, monkeypatch):
    monkeypatch.setattr(register, "GAP_S", 0)
    s, day = NpiSession(), datetime(2026, 12, 29, 4, tzinfo=timezone.utc)
    assert register.run(tmp_path, 150, s, now=day)["new"] == 150
    asked = s.n
    assert register.run(tmp_path, 150, s, now=day)["new"] == 0 and s.n == asked            # a second run on the same day adds nothing
    assert register.run(tmp_path, 150, s, now=day.replace(day=30))["new"] == 150
    with open(tmp_path / register.FILE, encoding="utf-8") as fh:
        got = list(csv.DictReader(fh))
    assert len(got) == 300 == len({(r["first"], r["last"], r["phone"]) for r in got})


def test_backlog_fills_the_day_from_earlier_searches():
    calls = []

    def session(op, body=None, *, params=None):
        calls.append((op, body))
        if op == "backlog":
            row = lambda d, fit, size, sid: {"domain": d, "fit": fit, "size": size, "search_id": sid, "mail": "Other", "status": "new", "locations": 1}
            return {"candidates": [row("a.com", 5, "51-200", 1), row("b.com", 3, "11-50", 2), row("c.com", 3, "1-10", 2), row("d.com", 4, "201-1000", 1), row("a.com", 5, "51-200", 3)]}
        return {"added": len(body["domains"])}
    assert automation.add_backlog(session, 3, {"min_fit": 3, "sizes": ["11-50", "51-200", "201-1000"]}) == 3
    assert [b for op, b in calls if op == "add"] == [{"id": 1, "domains": ["a.com", "d.com"]}, {"id": 2, "domains": ["b.com"]}]


def test_company_searches_cover_the_us_first_and_name_their_city(tmp_path):
    setup_rows(tmp_path, [])
    q = [i for i in research.build_queue(tmp_path, []) if i["type"] == "find_companies"]
    assert len(q) == len({i["key"] for i in q}) == research.OPEN_SEARCHES
    assert q[0]["key"] == "companies:new york:hospitals and health systems" and q[0]["payload"]["city"] == "New York"
    assert q[0]["payload"]["search"].endswith("in and around New York, New York, USA")
    assert [i["key"] for i in research.build_queue(tmp_path, [], finished={q[0]["key"]}) if i["type"] == "find_companies"][0] == q[1]["key"]


def test_company_searches_refill_themselves_and_mix_hospitals_manufacturers_and_india(tmp_path):
    setup_rows(tmp_path, [])
    every = research.company_searches()
    keys = [k for k, _ in every]
    assert len(keys) == len(set(keys)) > 1500 and max(map(len, keys)) <= 200
    old = [f"companies:{c}:{k}".lower() for c in research.US for k in research.US_KINDS] + [f"companies:{c}:{k}".lower() for c in research.INDIA for k in research.KINDS]
    assert set(old) <= set(keys)                          # what was done before keeps its name, so it is not done again
    for i in range(40, 440, 4):                           # after the hospitals of the largest US cities
        four = [p["search"] for _, p in every[i:i + 4]]
        assert sum(s.endswith("India") for s in four) == 1 and sum("manufacturers" in s and s.endswith("USA") for s in four) == 1
    cities = [p["city"] for _, p in every]                # one city twice in a run was mixed up by Meta AI
    assert all(len(set(cities[i:i + 8])) == 8 for i in range(len(cities) - 200))
    ask = lambda **kw: [i for i in research.build_queue(tmp_path, [], **kw) if i["type"] == "find_companies"]
    first, later = ask(), ask(finished=set(keys[:300]))
    assert len(later) == research.OPEN_SEARCHES and later[0]["key"] == keys[300] and not {i["key"] for i in first} & {i["key"] for i in later}
    assert {i["key"]: i["priority"] for i in ask(finished={keys[0]})}[keys[5]] == first[5]["priority"]      # its place never moves
    # New York is due again: it waits behind the next searches, but comes before the smallest cities.
    again = [i["key"] for i in ask(finished=set(keys[1:350]), rounds={k: 1 for k in keys[:350]})]
    assert again[:50] == keys[350:400] and set(again[50:52]) == {keys[0], keys[400]}


def test_people_we_have_are_named_so_nobody_brings_them_again(tmp_path):
    base = dict(domain="acme.com", email="", status="name_only", company="Acme")
    setup_rows(tmp_path, [dict(base, first="Al", last="Bo", title="Chief Executive Officer"), dict(base, first="Cy", last="Do", title="Chairman"), dict(base, first="Di", last="Ek", title="Physician Recruiter"),
                          dict(base, first="Ed", last="Fo", title="President", status="invalid"), dict(base, first="Gi", last="Ha", title="Recruiter", domain="solo.com")])
    q = {i["key"]: i["payload"] for i in research.build_queue(tmp_path, []) if i["type"] == "find_person"}
    assert q["find:acme.com"]["have"] == ["Al Bo (Chief Executive Officer)", "Cy Do (Chairman)"] and "have" not in q["find:solo.com"]


def test_a_clinic_is_accepted_under_the_name_on_its_door(tmp_path):
    x = dict(npi(7), other_names=[{"code": "3", "organization_name": "OAK KNOLL CENTER"}, {"code": "4", "organization_name": "OLD NAME INC"}, {"code": "3", "organization_name": "GENERAL HOSPITAL INC"}])
    x["basic"]["organization_name"] = "General Hospital"
    assert register.trading_names(x) == ["OAK KNOLL CENTER"]
    setup_rows(tmp_path)
    pages = {"https://oakknoll.com/": ("ok", "Oak Knoll Rehabilitation Center, Framingham"), "https://oakknoll.com/team": ("ok", "Anil Rao, CEO"), "https://landlord.com/": ("ok", "A trust that owns buildings")}
    run = lambda item, site: research.apply([meta([person("Anil Rao", "", "https://oakknoll.com/team", title="CEO")], "register_contact", "", website=site, website_link=f"https://{site}/", item=item)], tmp_path,
                                            open_page=lambda u: pages.get(u, ("blocked", "")), now=NOW, open_copy=lambda u: ("blocked", "", ""))
    ask = {"organisation": "SNF OPERATIONS LLC", "website": "", "person": {"name": "Anil Rao", "title": "CEO"}}
    assert run(ask, "oakknoll.com")[0][0]["verdict"] == "unproven"
    pages["https://firstaid.com/"] = ("ok", "First aid courses and aid for everyone")
    assert run({**ask, "also": ["AID"]}, "firstaid.com")[0][0]["verdict"] == "unproven"
    named = {**ask, "also": ["OAK KNOLL CENTER"]}
    assert run(named, "landlord.com")[0][0]["verdict"] == "unproven" and rows(tmp_path) == {}
    handled, domains, _ = run(named, "oakknoll.com")
    assert handled[0]["verdict"] == "added" and domains == [("oakknoll.com", "OAK KNOLL CENTER")] and rows(tmp_path)["Rao"]["company"] == "OAK KNOLL CENTER"


def test_register_looks_up_trading_names_once(tmp_path, monkeypatch):
    monkeypatch.setattr(register, "GAP_S", 0)
    row = lambda n, **kw: {**dict.fromkeys(register.FIELDS, ""), "npi": str(n), "company": f"Org {n}", "type": "Hospital", "sites": "1", "first": "A", "last": f"B{n}", "phone": f"+1617555{n:04d}", **kw}
    register.write_rows(tmp_path / register.FILE, [row(1), row(2), row(3, website="has.com"), row(4, type="Imaging centre")])
    asked = []

    class S:
        def get(self, _u, params=None, **_k):
            asked.append(params["number"])
            return type("R", (), {"status_code": 200, "json": lambda _s: {"results": [{"basic": {"organization_name": "Org"}, "other_names": [{"code": "3", "organization_name": "DOOR NAME"}] if params["number"] == "1" else []}]}})()
    for _ in range(2):
        register.run(tmp_path, 0, S())
    assert asked == ["1", "2"] and register.known_names(tmp_path) == {"1": ["DOOR NAME"], "2": []}
    setup_rows(tmp_path)
    q = {i["key"]: i["payload"] for i in research.build_queue(tmp_path, []) if i["type"] == "register_contact"}
    assert q["npi:1"]["also"] == ["DOOR NAME"] and "also" not in q["npi:2"]


def test_companies_that_must_not_be_contacted_count_as_known(tmp_path):
    setup_rows(tmp_path, [])
    sent = []
    research.push_known(type("D", (), {"call": lambda _s, name, body: sent.extend(body["domains"])})(), tmp_path, None, {"stop.org"})
    assert "stop.org" in sent


def test_known_companies_come_from_every_list(tmp_path):
    setup_rows(tmp_path, [dict(email="", first="A", last="B", domain="acme.com", status="name_only")])
    (tmp_path / "done.txt").write_text("done.org\n", encoding="utf-8")
    f = tmp_path / "domains.txt"
    f.write_text("# list\nhttps://www.queued.net/\nacme.com\n", encoding="utf-8")
    sent = []
    dash = type("D", (), {"call": lambda _s, name, body: sent.append((name, body["domains"]))})()
    research.push_known(dash, tmp_path, str(f))
    assert sent == [("known", ["acme.com", "done.org", "infinitesol.com", "infinitesol.io", "queued.net"])]


# ------------------------------------------------------------------ pages that cannot be read, old evidence, closed companies
class Page:
    is_redirect = False

    def __init__(self, body=b"", status=200, data=None, kind="text/html"):
        self.body, self.status_code, self.data, self.headers = body, status, data, {"Content-Type": kind}

    def json(self):
        return self.data

    def iter_content(self, n):
        yield self.body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class Web:
    def __init__(self, page):
        self.page, self.asked = page, []

    def get(self, url, **kw):
        self.asked.append((url, kw.get("params")))
        return self.page


TEXT = b"<p>" + b"Our hospital group runs twelve clinics and a teaching hospital in the city. " * 40 + b"</p>"


@pytest.mark.parametrize("body, want", [
    (b"<title>Team</title>" + TEXT, "ok"), (b"<title>Contact</title>" + TEXT + b"<small>This site is protected by reCAPTCHA</small>", "ok"),
    (b"<title>Pardon Our Interruption</title>" + TEXT, "thin"), (b"<title>Just a moment...</title><p>" + b"x " * 150 + b"</p>", "thin"),
    (b"<title>Checking your browser - reCAPTCHA</title><script>" + b"var a=1;" * 900 + b"</script>", "thin"),
    (b"<title>Shop</title><div id=root></div><script>" + b"var a=1;" * 900 + b"</script>", "thin")])
def test_a_page_that_tests_its_visitor_proves_nothing(monkeypatch, body, want):
    monkeypatch.setattr(lf, "_read_limited", lambda r, limit, s: r.body)
    assert research.fetch("https://acme.com/team", Web(Page(body)))[0] == want


def test_register_links_are_read_from_the_register():
    web = Web(Page(data={"results": [{"basic": {"authorized_official_last_name": "SALVO"}}]}))
    state, text = research.fetch("https://npiregistry.cms.hhs.gov/provider-view/1881030120", web)
    assert web.asked == [(register.URL, {"version": "2.1", "number": "1881030120"})]
    assert research.name_on(state, text, "Salvo") is True and research.name_on(state, text, "Smith") is False
    assert research.fetch("https://npiregistry.cms.hhs.gov/provider-view/1881030120", Web(Page(data={"results": []}))) == ("blocked", "")


def test_names_and_addresses_are_found_as_people_write_them():
    assert research.name_on("ok", "Nick O\u2019Connor, CIO", "O'Connor") and research.name_on("ok", "SMITH - JONES, CFO", "Smith-Jones")
    assert research.name_on("ok", "The Li Clinic", "Lima") is False and research.name_on("ok", "belief", "Lief") is True
    assert research.email_on("ok", "jane.doe [at] acme [dot] com", "jane.doe@acme.com") and research.email_on("ok", "jane.doe@acme.com", "john.doe@acme.com") is False
    assert research.name_on("thin", "nothing", "Doe") is None and research.email_on("thin", "nothing", "a@b.com") is None


def test_a_contact_is_kept_when_the_page_could_not_be_read(tmp_path):
    setup_rows(tmp_path)
    PAGES["https://acme.com/wall"] = ("thin", "Pardon our interruption")
    handled, _, c = merge(tmp_path, result([person(page="https://acme.com/wall")]))
    assert "email=reported" in rows(tmp_path)["Doe"]["source"] and c["not_on_page"] == 0 and handled[0]["verdict"] == "added"


def test_old_evidence_is_marked_kept_and_cleared_by_newer_evidence(tmp_path):
    setup_rows(tmp_path)
    merge(tmp_path, result([person(page_year="2016", email_page_year="2016"), person("Raj Kumar", "raj.kumar@acme.com", page_year="2016", email_page_year="2026")]))
    got = rows(tmp_path)
    assert got["Doe"]["source"].endswith("; stale=2016") and got["Doe"]["email"] and "stale" not in got["Kumar"]["source"]
    merge(tmp_path, result([person(page_year="2026")]))
    assert "stale" not in rows(tmp_path)["Doe"]["source"]


def test_a_second_merge_marks_what_the_first_one_missed(tmp_path):
    setup_rows(tmp_path, [dict(email="jane.doe@acme.com", first="Jane", last="Doe", title="CISO", domain="acme.com", status="unverified", source="https://acme.com/team; email=published-old; via=research", verified_at="x")])
    old = result([person(page_year="2016", email_page_year="2016", title="Clerk")], notes="old page")
    merge(tmp_path, old)
    merge(tmp_path, old)
    r = rows(tmp_path)["Doe"]
    assert r["source"].count("stale=2016") == 1 and r["title"] == "CISO"
    assert len(research.lf_notes(tmp_path / research.NOTES_FILE)) == 1


def test_leads_of_a_closed_organisation_are_marked_not_deleted(tmp_path):
    ok = dict(email="jane.doe@acme.com", first="Jane", last="Doe", domain="acme.com", status="valid", source="hunter", verified_at="x")
    pub = dict(email="raj.kumar@acme.com", first="Raj", last="Kumar", domain="acme.com", status="catchall", source="p; email=published; via=research; stale=2019")
    setup_rows(tmp_path, [ok, dict(email="x.y@other.com", first="Xi", last="Yo", domain="other.com", status="unverified", source="s")], [pub])
    handled, _, c = merge(tmp_path, result([], "find_person", outcome="not_found", organisation_status="closed"))
    got = {**rows(tmp_path), **rows(tmp_path, "catchall.csv")}
    assert got["Doe"]["email"] == ok["email"] and got["Doe"]["status"] == "valid" and got["Doe"]["source"] == "hunter; stale=closed"
    assert got["Kumar"]["source"] == "p; email=published; via=research; stale=closed" and got["Yo"]["source"] == "s"
    assert c["marked"] == 2 and handled[0]["verdict"] == "look"
    assert research.write_published(tmp_path) == 0
    lf.write_csv_atomic(tmp_path / "valid.csv", [r for r in lf.read_csv_rows(tmp_path / "people.csv") if r["status"] == "valid"])
    assert [c["email"] for c in postroom_sync.contacts_to_send(tmp_path / "valid.csv")] == ["x.y@other.com"]     # nobody of the closed one
    assert not [i for i in research.build_queue(tmp_path, []) if i["payload"].get("website") == "acme.com"]
    merged = merge(tmp_path, result([], "find_person", outcome="partial", organisation_status="merged", site="other.com"))
    assert "stale" not in rows(tmp_path)["Yo"]["source"] and merged[2]["marked"] == 0


def test_people_the_assistant_found_are_not_sent_back_to_it(tmp_path):
    row = lambda last, source, found: dict(email=f"a.{last}@acme.com".lower(), first="Ann", last=last, title="CIO", domain="acme.com", status="unverified", source=source, found_at=found)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
    setup_rows(tmp_path, [row("New", "p; via=research; email=guessed:f.last", today), row("Old", "p; via=research; email=guessed:f.last", "2025-01-01T00:00:00Z"), row("Site", "p; email=guessed:f.last", today)])
    keys = {i["key"] for i in research.build_queue(tmp_path, []) if i["type"] == "check_person"}
    assert keys == {"person:acme.com:annold", "person:acme.com:annsite"}


def test_finished_work_takes_no_place_on_the_list(tmp_path, monkeypatch):
    setup_rows(tmp_path)
    (tmp_path / "done.txt").write_text("\n".join(f"c{i:04}.com" for i in range(700)), encoding="utf-8")
    first = [i["key"] for i in research.build_queue(tmp_path, []) if i["type"] == "find_person"]
    rest = [i["key"] for i in research.build_queue(tmp_path, [], finished=set(first)) if i["type"] == "find_person"]
    assert len(first) == 600 and len(rest) == 100 and not set(first) & set(rest)


def test_every_merged_result_is_confirmed_in_small_pages(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(research.Dashboard, "call", lambda self, name, body=None: sent.append((name, len(body["handled"]))) or {})
    monkeypatch.setenv("LEADFORGE_DASHBOARD_URL", "https://dash.example")
    monkeypatch.setenv("FINDER_AUTOMATION_TOKEN", "t")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    (tmp_path / research.PENDING_FILE).write_text("[" + ",".join(["{}"] * 900) + "]", encoding="utf-8")
    assert research.main(["--out", str(tmp_path), "--confirm"]) == 0
    assert sent == [("handled", 400), ("handled", 400), ("handled", 100)] and not (tmp_path / research.PENDING_FILE).exists()


# ------------------------------------------------------------------ Meta AI through the Google Sheet: a stricter check
META = {
    "https://acme.com/": ("ok", "Welcome to Acme Hospitals"), "https://other.org/": ("ok", "Best pizza in town"), "https://www.grove.com/": ("ok", "Oak Grove Avenue, home of Shut Radiology"), "https://grove.com/": ("gone", ""), "https://srisai.in/": ("ok", "<title>SriSai Hospital</title> care for all"),
    "https://srisai.in/team": ("ok", "Dr. Anil Rao, Chief Information Officer, SriSai Hospital"),
    "https://acme.com/board": ("ok", "Jane Doe runs the bakery. " + "x " * 400 + "Our CISO is Tom Ray"), "https://acme.com/js": ("thin", "loading"),
}


COPIES = {"https://shy.com/team": ("ok", "Shy Labs. Jane Doe, CISO, jane.doe@shy.com", "2026"), "https://shy.com/2019": ("ok", "Shy Labs. Jane Doe, CISO", "2019"),
          "https://shut.com/": ("ok", "Shut Radiology, open every day", "2025")}


def meta(people=(), kind="find_person", site="acme.com", outcome="found", **kw):
    return result(people, kind, site, outcome, by="meta", **kw)


def merge_meta(out, *results):
    return research.apply(list(results), out, open_page=lambda u: {**PAGES, **META}.get(u, ("blocked", "")), now=NOW, open_copy=lambda u: COPIES.get(u, ("blocked", "", "")))


def test_meta_ai_needs_name_and_job_on_a_page_we_can_open(tmp_path):
    setup_rows(tmp_path)
    good, wrong_job, closed, script, invented = (meta([person(page=u, name=n)], n=i) for i, (u, n) in enumerate((
        ("https://acme.com/team", "Jane Doe"), ("https://acme.com/board", "Jane Doe"), ("https://shy.com/x", "Jane Doe"), ("https://acme.com/js", "Jane Doe"), ("https://acme.com/team", "Peter Doe")), 1))
    for one, verdict in ((wrong_job, "unproven"), (closed, "unproven"), (script, "unproven"), (invented, "refused")):
        assert merge_meta(tmp_path, one)[0][0]["verdict"] == verdict
        assert rows(tmp_path) == {}
    handled, _, _ = merge_meta(tmp_path, good)
    got = rows(tmp_path)["Doe"]
    assert handled[0]["verdict"] == "added" and got["email"] == "jane.doe@acme.com" and "email=published" in got["source"] and "via=research; by=meta" in got["source"]
    assert merge_meta(tmp_path, good)[0][0]["verdict"] in ("known", "updated")


def test_job_titles_match_in_short_and_long_form():
    for text, title, want in (("Anil Rao, Chief Information Officer", "CIO", ""), ("A. Rao - CIO", "Chief Information Officer", ""), ("Rao Anil, IT Head", "Head of Information Technology", ""),
                              ("Anil Rao, Chief Nursing Officer", "Chief Information Security Officer", "title"), ("Sunil Raman, CIO", "CIO", "name"), ("Anil Rao", "", "")):
        assert research.person_on(text, "Anil", "Rao", title) == want, (text, title)


def test_meta_ai_cannot_bring_in_a_website_of_someone_else(tmp_path):
    setup_rows(tmp_path)
    ask = {"organisation": "Sri Sai Hospital", "website": "", "person": {"name": "Anil Rao", "title": "CIO"}}
    p = person("Anil Rao", "", "https://srisai.in/team", title="CIO")
    handled, domains, _ = merge_meta(tmp_path, meta([p], "register_contact", "", website="other.org", website_link="https://srisai.in/team", item=ask))
    assert handled[0]["verdict"] == "unproven" and domains == [] and rows(tmp_path) == {}
    handled, domains, _ = merge_meta(tmp_path, meta([p], "register_contact", "", website="www.srisai.in", website_link="https://srisai.in/team", item=ask))
    assert handled[0]["verdict"] == "added" and domains == [("srisai.in", "Sri Sai Hospital")] and rows(tmp_path)["Rao"]["domain"] == "srisai.in"
    new = [dict(p, website="other.org", organisation="Sunrise Labs"), dict(p, website="srisai.in", organisation="Sri Sai Hospital")]
    assert merge_meta(tmp_path, meta(new, "find_companies", "", item={"search": "x"}))[1] == [("srisai.in", "Sri Sai Hospital")]


def test_meta_ai_cannot_drop_a_contact_without_a_proven_successor(tmp_path):
    setup_rows(tmp_path, [dict(email="mary.major@acme.com", first="Mary", last="Major", domain="acme.com", status="unverified", source="x; email=guessed:first.last")])
    ask = {"person": {"name": "Mary Major", "title": "CIO"}}
    merge_meta(tmp_path, meta([person(page="https://shy.com/x")], "check_person", still_there="no", item=ask))
    assert rows(tmp_path)["Major"]["email"] == "mary.major@acme.com"
    merge_meta(tmp_path, meta([person()], "check_person", still_there="no", item=ask))
    assert rows(tmp_path)["Major"]["status"] == "invalid" and rows(tmp_path)["Doe"]["email"] == "jane.doe@acme.com"


def test_a_page_that_refuses_us_can_be_proven_from_the_public_archive(tmp_path):
    setup_rows(tmp_path)
    p = person(email="jane.doe@shy.com", page="https://shy.com/team", organisation="Shy Labs", website="shy.com")
    handled, domains, _ = merge_meta(tmp_path, meta([p], "find_companies", "", item={"search": "x"}))
    got = rows(tmp_path)["Doe"]
    assert handled[0]["verdict"] == "added" and domains == [("shy.com", "Shy Labs")] and "email=published" in got["source"] and "stale" not in got["source"]
    old = tmp_path / "old"
    old.mkdir()
    setup_rows(old)
    merge_meta(old, meta([person(email="", page="https://shy.com/2019")], site="shy.com"))
    assert "stale=2019" in rows(old)["Doe"]["source"]


def test_the_archive_is_asked_only_for_an_exact_copy(monkeypatch):
    class Answer:
        status_code = 200

        def json(self):
            return {"archived_snapshots": {"closest": {"timestamp": self.stamp}}}
    asked = []
    monkeypatch.setattr(research.requests.Session, "get", lambda *_a, **_k: Answer())
    monkeypatch.setattr(research, "fetch", lambda url, *_a: asked.append(url) or ("ok", "text"))
    Answer.stamp = "20260102030405"
    assert research.archive_copy("https://a.com/x") == ("ok", "text", "2026") and asked == ["https://web.archive.org/web/20260102030405id_/https://a.com/x"]
    Answer.stamp = "../evil"
    assert research.archive_copy("https://a.com/x") == ("blocked", "", "")


def test_a_website_that_refuses_us_can_be_proven_from_the_public_archive(tmp_path):
    setup_rows(tmp_path)
    ask = {"organisation": "Shut Radiology", "website": "", "person": {"name": "Jane Doe", "title": "CISO"}}
    p = person(email="", page="https://acme.com/team")
    for site, verdict, found in (("other.com", "unproven", []), ("shut.com", "added", [("shut.com", "Shut Radiology")]), ("grove.com", "added", [("grove.com", "Shut Radiology")])):
        handled, domains, _ = merge_meta(tmp_path, meta([p], "register_contact", "", website=site, website_link=f"https://{site}/", item=ask))
        assert (handled[0]["verdict"], domains) == (verdict, found)


def test_a_job_title_is_never_researched_as_a_person(tmp_path):
    base = dict(domain="acme.com", status="unverified", source="x; email=guessed:first.last")
    setup_rows(tmp_path, [dict(base, email="o.s@acme.com", first="Orthopedic", last="Surgeon", title="Director of Information Technology"), dict(base, email="m.n@acme.com", first="Marlon", last="Nurse", title="Chief Information Officer")])
    assert [i["payload"]["person"]["name"] for i in research.build_queue(tmp_path, []) if i["type"] == "check_person"] == ["Marlon Nurse"]
    assert not enrich.is_it("Director of Robotic Technology") and enrich.is_it("Director of Information Technology")


def test_copies_of_the_register_are_looked_up_in_the_official_one(monkeypatch):
    class Answer:
        status_code = 200

        def json(self):
            return {"results": [{"number": "1629823844", "basic": {"authorized_official_first_name": "ARVINDER", "authorized_official_last_name": "UPPAL", "authorized_official_title_or_position": "President"}}]}
    asked = []
    monkeypatch.setattr(research.requests.Session, "get", lambda _s, url, params=None, **_k: asked.append((url, params["number"])) or Answer())
    for link in ("https://opennpi.com/provider/1629823844", "https://npiregistry.cms.hhs.gov/provider-view/1629823844"):
        state, text = research.fetch(link)
        assert state == "ok" and research.person_on(text, *research.split_person("DR. ARVINDER UPPAL"), "PRESIDENT") == ""
    assert asked == [(register.URL, "1629823844")] * 2
    assert not research.NPI_LINK.match("https://evil.com/opennpi.com/1629823844") and not research.NPI_LINK.match("https://opennpi.com/provider/16298238441")


def test_an_answer_to_a_task_about_a_job_title_adds_nobody(tmp_path):
    setup_rows(tmp_path)
    merge_meta(tmp_path, meta([person()], "check_person", item={"person": {"name": "Orthopedic Surgeon", "title": "Director"}}))
    assert rows(tmp_path) == {}


def test_names_in_capitals_are_written_normally():
    assert research.split_person("MR. NACHUM ROKEACH") == ("Nachum", "Rokeach") and research.split_person("Jane McDonald, MD") == ("Jane", "McDonald") and research.split_person("J. B. Roe") == ("J. B.", "Roe")


def test_an_answer_in_the_wrong_row_does_not_reach_that_company(tmp_path):
    setup_rows(tmp_path)
    other = {"organisation": "Zenith Labs", "website": "zenithlabs.in"}
    p = person(email="", page="https://acme.com/team")
    handled, _, _ = merge_meta(tmp_path, meta([p], site="zenithlabs.in", item=other))
    assert handled[0]["verdict"] == "unproven" and "do not name the company" in handled[0]["note"] and rows(tmp_path) == {}
    page = "Panel: Anil Rao, CIO, Zenith Laboratories"
    assert research.names_company(page, "Zenith Labs Pvt Ltd", "zenithlabs.in", "https://news.com/x") and research.names_company("", "Zenith Labs", "zenithlabs.in", "https://www.zenithlabs.in/team")
    assert not research.names_company(page, "City General Hospital", "cgh.org", "https://news.com/x") and not research.names_company(page, "", "", "https://news.com/x")
