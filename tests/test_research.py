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
    assert [d for d, _ in plan] == ["group.org"] and all(c.endswith("@group.org") for _, items in plan for it in items for c in it.cands)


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


def test_published_group_reaches_postroom_marked_and_guesses_do_not(tmp_path):
    base = dict(domain="acme.com", status="catchall", company="Acme", title="CISO", found_at=NOW)
    setup_rows(tmp_path, [], [dict(base, email="jane.doe@acme.com", first="Jane", last="Doe", source="u; email=published; via=research"),
                              dict(base, email="amy.poe@acme.com", first="Amy", last="Poe", source="u; email=guessed:first.last")])
    lf.write_csv_atomic(tmp_path / "valid.csv", [lf.make_row(**dict(base, email="bo.roe@acme.com", first="Bo", last="Roe", status="valid"))])
    assert research.write_published(tmp_path) == 1
    got = {c["email"]: c["evidence"] for c in postroom_sync.verified_contacts(tmp_path / "valid.csv")}
    assert got == {"bo.roe@acme.com": "checked", "jane.doe@acme.com": "published"}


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


def test_known_companies_come_from_every_list(tmp_path):
    setup_rows(tmp_path, [dict(email="", first="A", last="B", domain="acme.com", status="name_only")])
    (tmp_path / "done.txt").write_text("done.org\n", encoding="utf-8")
    f = tmp_path / "domains.txt"
    f.write_text("# list\nhttps://www.queued.net/\nacme.com\n", encoding="utf-8")
    sent = []
    dash = type("D", (), {"call": lambda _s, name, body: sent.append((name, body["domains"]))})()
    research.push_known(dash, tmp_path, str(f))
    assert sent == [("known", ["acme.com", "done.org", "infinitesol.com", "infinitesol.io", "queued.net"])]
