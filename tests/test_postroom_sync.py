"""Tests for LeadForge -> Postroom CRM sync (ignored list, source dates, age filtering)."""

import csv
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import leadforge as lf  # noqa: E402
import postroom_sync  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data or {}

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, ignored=None, post_replies=None):
        self.ignored = ignored or {"emails": [], "domains": []}
        self.post_replies = list(post_replies or [])
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def get(self, url, **_kw):
        self.calls.append(("GET", url, None))
        return FakeResponse(200, self.ignored)

    def post(self, url, json=None, **_kw):
        self.calls.append(("POST", url, json))
        if self.post_replies:
            return self.post_replies.pop(0)
        n = len((json or {}).get("contacts") or [])
        return FakeResponse(200, {"added": n, "skipped": 0, "ignored": 0, "invalid": 0, "companies_created": 1})


def _write_csv(path, fieldnames, rows):
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def test_sync_fetches_ignored_list_and_sends_source_dates(tmp_path, monkeypatch):
    valid = tmp_path / "valid.csv"
    company_info = tmp_path / "company-info.csv"
    _write_csv(company_info, ["domain", "website", "city", "state", "country", "address", "linkedin", "checked_at"], [
        {"domain": "acme.com", "linkedin": "https://www.linkedin.com/company/acme", "website": "https://acme.com", "city": "Pune", "state": "MH", "country": "India", "address": "1 Road", "checked_at": "2026-12-15"},
        {"domain": "blocked.io", "website": "https://blocked.io", "city": "NYC", "state": "NY", "country": "US", "address": "2 Ave", "checked_at": "2026-12-14"},
    ])
    _write_csv(valid, lf.FIELDS, [
        lf.make_row(email="ada@acme.com", first="Ada", last="Lovelace", title="CISO", linkedin="https://www.linkedin.com/in/ada", company="Acme", domain="acme.com", status="valid", verified_at="2026-12-16T10:00:00Z"),
        lf.make_row(email="old@acme.com", first="Old", last="Lead", title="CTO", company="Acme", domain="acme.com", status="valid", found_at="2026-06-01T00:00:00Z", verified_at="2026-12-16T10:00:00Z"),
        lf.make_row(email="skip@acme.com", first="Skip", last="Me", domain="acme.com", status="valid", verified_at="2026-12-16T10:00:00Z"),
        lf.make_row(email="bob@blocked.io", first="Bob", last="Blocked", domain="blocked.io", status="valid", verified_at="2026-12-16T10:00:00Z"),
        lf.make_row(email="sub@mail.blocked.io", first="Sub", last="Blocked", domain="mail.blocked.io", status="valid", verified_at="2026-12-16T10:00:00Z"),
    ])

    session = FakeSession(ignored={"emails": ["skip@acme.com"], "domains": ["blocked.io"]})
    monkeypatch.setattr(postroom_sync.requests, "Session", lambda: session)

    result = postroom_sync.sync(valid, "https://postroom.example.com", "secret-token-value-1234567890")
    assert result == {"added": 2, "skipped": 0, "unchanged": 0, "ignored": 3, "outdated": 0, "invalid": 0, "companies_created": 1}
    assert session.calls[0] == ("GET", "https://postroom.example.com/api/integrations/leadforge/ignored", None)
    sent = sorted((c for call in session.calls[1:] for c in call[2]["contacts"]), key=lambda c: c["email"])
    assert [c["email"] for c in sent] == ["ada@acme.com", "old@acme.com"]
    assert sent[0]["source_date"] == "2026-12-16T10:00:00Z"
    assert (sent[0]["linkedin"], sent[0]["company_linkedin"]) == ("https://www.linkedin.com/in/ada", "https://www.linkedin.com/company/acme")
    assert (sent[1]["linkedin"], sent[1]["company_linkedin"]) == ("", "https://www.linkedin.com/company/acme")
    assert sent[0]["company_source_date"] == "2026-12-15"
    assert sent[1]["source_date"] == "2026-06-01T00:00:00Z"


def test_sync_skips_outdated_leads_when_max_age_days_set(tmp_path, monkeypatch):
    valid = tmp_path / "valid.csv"
    _write_csv(valid, lf.FIELDS, [
        lf.make_row(email="fresh@acme.com", first="Fresh", last="Lead", domain="acme.com", status="valid", verified_at="2026-12-15T10:00:00Z"),
        lf.make_row(email="stale@acme.com", first="Stale", last="Lead", domain="acme.com", status="valid", verified_at="2026-01-01T10:00:00Z"),
    ])
    session = FakeSession()
    monkeypatch.setattr(postroom_sync.requests, "Session", lambda: session)
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    result = postroom_sync.sync(valid, "https://postroom.example.com", "secret-token-value-1234567890", max_age_days=90, now=now)
    assert result == {"added": 1, "skipped": 0, "unchanged": 0, "ignored": 0, "outdated": 1, "invalid": 0, "companies_created": 1}
    assert [c["email"] for c in session.calls[1][2]["contacts"]] == ["fresh@acme.com"]


def test_build_leads_records_found_at():
    h = lf.Harvest("acme.com")
    h.emails["jane@acme.com"] = "https://acme.com/team"
    leads = lf.build_leads(h, "reject", ["mx.acme.com"])
    assert len(leads) == 1
    assert leads[0].row["found_at"].endswith("Z")


def test_masked_surnames_are_left_out(tmp_path):
    valid = tmp_path / "valid.csv"
    with valid.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["email", "domain", "status", "first", "last"])
        w.writeheader()
        w.writerow({"email": "j***@acme.com", "domain": "acme.com", "status": "valid", "first": "Jane", "last": "D***e"})
        w.writerow({"email": "real@acme.com", "domain": "acme.com", "status": "valid", "first": "Jane", "last": "Doe"})
    rows = postroom_sync.contacts_to_send(valid)
    assert [r["email"] for r in rows] == ["real@acme.com"]


def test_unchecked_addresses_go_along_marked_and_each_person_once(tmp_path):
    row = lambda email, first, last, status, source, **kw: lf.make_row(email=email, first=first, last=last, domain="acme.com", company="Acme", status=status, source=source, **kw)
    _write_csv(tmp_path / "valid.csv", lf.FIELDS, [row("ada.l@acme.com", "Ada", "Lovelace", "valid", "x")])
    _write_csv(tmp_path / "people.csv", lf.FIELDS, [
        row("ada.l@acme.com", "Ada", "Lovelace", "valid", "x"), row("bo.roe@acme.com", "Bo", "Roe", "unverified", "email=guessed:first.last"),
        row("cy.poe@acme.com", "Cy", "Poe", "greylist", "email=guessed:first.last"), row("", "Di", "Coe", "invalid", "email=guessed:f.last; tried=dcoe@acme.com"),
        row("a.medical@acme.com", "Associate", "Medical", "unverified", "x"), row("info@acme.com", "", "", "role", "x"), row("gone@acme.com", "Ed", "Foe", "unverified", "x; stale=closed"), row("", "Al", "Noe", "name_only", "x")])
    _write_csv(tmp_path / "catchall.csv", lf.FIELDS, [
        row("a.lovelace@acme.com", "Ada", "Lovelace", "catchall", "x"),         # the same person, verified above
        row("flo.moe@acme.com", "Flo", "Moe", "catchall", "x; email=published"), row("gus.loe@acme.com", "Gus", "Loe", "catchall", "email=guessed:first.last")])
    _write_csv(tmp_path / "published.csv", lf.FIELDS, [row("flo.moe@acme.com", "Flo", "Moe", "catchall", "x; email=published")])
    got = postroom_sync.contacts_to_send(tmp_path / "valid.csv")
    assert {c["email"]: c["evidence"] for c in got} == {"ada.l@acme.com": "checked", "flo.moe@acme.com": "published", "bo.roe@acme.com": "unchecked",
                                                       "cy.poe@acme.com": "unchecked", "gus.loe@acme.com": "unchecked", "dcoe@acme.com": "dead"}
    assert sum(len(r) for _, _, r in postroom_sync.parts(got)) == 6


def _leads(path, n):
    _write_csv(path, lf.FIELDS, [lf.make_row(email=f"p{i}@acme.com", first="P", last=f"Q{i}", company="Acme", domain="acme.com", status="valid") for i in range(n)])


def test_a_passing_server_error_is_tried_again(tmp_path, monkeypatch):
    _leads(tmp_path / "valid.csv", 150)
    s, waits = FakeSession(post_replies=[FakeResponse(500), FakeResponse(503)]), []
    monkeypatch.setattr(postroom_sync.requests, "Session", lambda: s)
    assert postroom_sync.sync(tmp_path / "valid.csv", "https://crm.example", "t", sleep=waits.append)["added"] == 150
    assert waits == [3, 10]


def test_one_failing_batch_does_not_hold_up_the_others(tmp_path, monkeypatch):
    _leads(tmp_path / "valid.csv", 250)
    s = FakeSession(post_replies=[FakeResponse(500)] * 4)
    monkeypatch.setattr(postroom_sync.requests, "Session", lambda: s)
    with pytest.raises(ValueError, match="HTTP 500 on batch 1; the other batches were saved"):
        postroom_sync.sync(tmp_path / "valid.csv", "https://crm.example", "t", sleep=lambda _s: None)
    posts = [c[2] for c in s.calls if c[0] == "POST"]
    assert posts[0] == posts[1] == posts[2] == posts[3] != posts[4] and sum(len(p["contacts"]) for p in posts[3:]) == 250


def test_a_refusal_stops_at_once(tmp_path, monkeypatch):
    _leads(tmp_path / "valid.csv", 250)
    s = FakeSession(post_replies=[FakeResponse(401)])
    monkeypatch.setattr(postroom_sync.requests, "Session", lambda: s)
    with pytest.raises(ValueError, match="HTTP 401 on batch 1"):
        postroom_sync.sync(tmp_path / "valid.csv", "https://crm.example", "t", sleep=lambda _s: None)
    assert sum(c[0] == "POST" for c in s.calls) == 1


def _sync(tmp_path, monkeypatch, **kw):
    s = FakeSession(**kw)
    monkeypatch.setattr(postroom_sync.requests, "Session", lambda: s)
    totals = postroom_sync.sync(tmp_path / "valid.csv", "https://crm.example", "t", sleep=lambda _s: None)
    return totals, [c[2] for c in s.calls if c[0] == "POST"]


def test_only_changed_contacts_are_sent_again(tmp_path, monkeypatch):
    _leads(tmp_path / "valid.csv", 700)
    first, posts = _sync(tmp_path, monkeypatch)
    synced = {name: fingerprint for p in posts for name, fingerprint in p["parts"].items()}
    assert first["added"] == 700 and all(len(p["contacts"]) <= 50 for p in posts) and len(posts) < 20 and len(synced) > 100
    same, posts = _sync(tmp_path, monkeypatch, ignored={"emails": [], "domains": [], "synced": synced})
    assert (same["unchanged"], same["added"], posts) == (700, 0, [])
    _leads(tmp_path / "valid.csv", 701)                                       # one new lead: only its part goes
    more, posts = _sync(tmp_path, monkeypatch, ignored={"emails": [], "domains": [], "synced": synced})
    assert len(posts) == 1 and "p700@acme.com" in {c["email"] for c in posts[0]["contacts"]} and len(posts[0]["contacts"]) < 25
    assert more["unchanged"] == 701 - len(posts[0]["contacts"])
    _leads(tmp_path / "valid.csv", 700)                                       # one now ignored in Postroom: only its part goes
    ignored, posts = _sync(tmp_path, monkeypatch, ignored={"emails": ["p5@acme.com"], "domains": [], "synced": synced})
    assert ignored["ignored"] == 1 and len(posts) == 1 and "p5@acme.com" not in {c["email"] for c in posts[0]["contacts"]}


def test_a_request_names_exactly_the_parts_it_holds():
    rows = [{"email": f"p{i}@acme.com", "n": i} for i in range(300)]
    every = list(postroom_sync.parts(rows))
    batches = list(postroom_sync.requests_of(every))
    size = {name: len(r) for name, _, r in every}
    assert all(len(b) == sum(size[n] for n in names) and len(b) <= postroom_sync.BATCH for b, names in batches)
    assert sorted(r["n"] for b, _ in batches for r in b) == list(range(300)) and len(size) == sum(len(names) for _, names in batches)
    assert [len(b) for b, _ in postroom_sync.requests_of([("8:0", "f", rows[:70]), ("8:1", "e", rows[70:75])])] == [70, 5]
    assert list(postroom_sync.requests_of([])) == []


def test_the_sync_waits_when_postroom_is_near_its_daily_limit(tmp_path, monkeypatch, capsys):
    _leads(tmp_path / "valid.csv", 250)
    totals, posts = _sync(tmp_path, monkeypatch, ignored={"emails": [], "domains": [], "paused": True})
    assert totals["paused"] and posts == []
    totals, posts = _sync(tmp_path, monkeypatch, post_replies=[FakeResponse(200, {"added": 9}), FakeResponse(429)])
    assert totals["paused"] and totals["added"] == 9 and len(posts) == 2
    monkeypatch.setattr(postroom_sync, "sync", lambda *a, **k: {"added": 9, "paused": True})
    assert postroom_sync.main(["x", str(tmp_path / "valid.csv")]) == 0 and "daily database limit" in capsys.readouterr().out
