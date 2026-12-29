"""Tests for the email check through a verification API. No network: fakes answer."""

import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import apiverify as av  # noqa: E402
import enrich  # noqa: E402
import leadforge as lf  # noqa: E402
import quota  # noqa: E402

KEY = "test-key-not-real-789"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)


class R:
    def __init__(self, body=None, status=200, headers=None):
        self.status_code, self.headers, self._body = status, headers or {}, body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class Session:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params)))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


def ok(result="valid", reason="accepted_email", accept_all="false", left=None):
    return R({"result": result, "reason": reason, "accept_all": accept_all, "success": "true", "message": ""},
             headers={"X-QEV-Remaining-Credits": str(left)} if left is not None else {})


def qev(answers):
    s = Session(answers)
    return av.QuickEmailVerification(KEY, session=s, sleep=lambda _s: None), s


class Fake:
    """A verification service with scripted answers per address."""
    name, label, per_day = "fake", "Fake", 100

    def __init__(self, table=None, default=("invalid", "rejected_email", False), stop_after=None):
        self.table, self.default, self.asked, self.credits = table or {}, default, [], None
        self.stop_after = stop_after

    def verify(self, email):
        if self.stop_after is not None and len(self.asked) >= self.stop_after:
            raise enrich.ProviderStop("today's free checks are used up")
        self.asked.append(email)
        return av.Answer(*self.table.get(email, self.default))


def person(first, last, domain, status="unverified", pattern="first.last", **kw):
    email = lf.permutations(first, last, domain, pattern)[0]
    return lf.make_row(email=email, first=first, last=last, domain=domain, status=status,
                       source=f"https://{domain}/team; email=guessed:{pattern}", **kw)


def setup(tmp_path, people=(), catchall=(), valid=()):
    out = tmp_path / "out"
    out.mkdir()
    lf.Outputs(out).ensure()
    lf.write_csv_atomic(out / "people.csv", list(people))
    lf.write_csv_atomic(out / "catchall.csv", list(catchall))
    lf.write_csv_atomic(out / "valid.csv", list(valid))
    return out


def go(out, client, **opts):
    state = av.State(out / av.STATE_FILE)
    logs = []
    counts = av.run(lf, out, [client], state, av.Options(**opts), log=logs.append)
    return counts, logs


def rows(out, name):
    return lf.read_csv_rows(out / name)


# ------------------------------------------------------------------ the QuickEmailVerification client
def test_client_sends_key_as_parameter_and_reads_the_answer():
    c, s = qev([ok(left=97)])
    a = c.verify("jane.doe@acme.com")
    assert (a.result, a.reason, a.accept_all) == ("valid", "accepted_email", False)
    assert s.calls == [(av.QEV_URL, {"email": "jane.doe@acme.com", "apikey": KEY})]
    assert c.credits == 97


def test_client_reads_accept_all_and_unknown():
    c, _ = qev([ok(accept_all="true"), ok("unknown", "temporarily_blocked"), ok("weird", "x")])
    assert c.verify("a@b.com").accept_all is True
    assert c.verify("a@b.com").reason == "temporarily_blocked"
    assert c.verify("a@b.com").result == "unknown"


@pytest.mark.parametrize("status,word", [(401, "key refused"), (402, "used up"), (403, "access refused"),
                                         (429, "rate limit"), (503, "server error")])
def test_client_stops_on_http_errors_without_the_key(status, word):
    c, _ = qev([R({"success": "false", "message": f"apikey {KEY} bad"}, status)])
    with pytest.raises(enrich.ProviderStop) as e:
        c.verify("a@b.com")
    assert word in str(e.value) and KEY not in str(e.value)
    if status == 402:
        assert c.credits == 0


def test_client_low_credit_body_and_network_error_stop_without_details():
    c, _ = qev([R({"success": "false", "message": "Low credit. Payment required"})])
    with pytest.raises(enrich.ProviderStop):
        c.verify("a@b.com")
    assert c.credits == 0
    c, _ = qev([RuntimeError(f"https://x/?apikey={KEY}")])
    with pytest.raises(enrich.ProviderStop) as e:
        c.verify("a@b.com")
    assert KEY not in str(e.value) and "RuntimeError" in str(e.value)


def test_client_check_uses_the_free_sandbox_only():
    c, s = qev([ok()])
    c.check()
    assert [u for u, _ in s.calls] == [av.QEV_SANDBOX_URL]
    assert s.calls[0][1]["email"] == "valid@example.com"


# ------------------------------------------------------------------ the pass over the files
def test_valid_answer_confirms_the_row_and_fills_valid_csv(tmp_path):
    p = person("Jane", "Doe", "acme.com")
    out = setup(tmp_path, [p])
    fake = Fake({p["email"]: ("valid", "accepted_email", False)})
    counts, _ = go(out, fake)
    assert counts["valid"] == 1 and counts["checks"] == 1
    r = rows(out, "people.csv")[0]
    assert r["status"] == "valid" and r["email"] == p["email"] and r["verified_at"]
    assert [x["email"] for x in rows(out, "valid.csv")] == [p["email"]]


def test_next_guess_is_tried_and_the_confirmed_format_goes_first_for_colleagues(tmp_path):
    a, b = person("Jane", "Doe", "acme.com"), person("Raj", "Kumar", "acme.com")
    ca = lf.permutations("Jane", "Doe", "acme.com", "first.last")
    cb = lf.permutations("Raj", "Kumar", "acme.com", "first.last")
    out = setup(tmp_path, [a, b])
    fake = Fake({ca[1]: ("valid", "accepted_email", False), cb[1]: ("valid", "accepted_email", False)})
    counts, _ = go(out, fake)
    assert fake.asked == [ca[0], ca[1], cb[1]]            # the colleague's second guess went first
    assert counts["valid"] == 2 and counts["checks"] == 3
    assert {r["email"] for r in rows(out, "people.csv")} == {ca[1], cb[1]}


def test_all_guesses_rejected_means_invalid_and_no_address_kept(tmp_path):
    out = setup(tmp_path, [person("Jane", "Doe", "acme.com")])
    fake = Fake()
    counts, _ = go(out, fake)
    assert len(fake.asked) == av.MAX_CANDIDATES and counts["invalid"] == 1
    r = rows(out, "people.csv")[0]
    assert (r["status"], r["email"], r["first"]) == ("invalid", "", "Jane")


def test_published_address_is_asked_exactly_once(tmp_path):
    r = lf.make_row(email="jane@acme.com", first="Jane", last="Doe", domain="acme.com",
                    status="unverified", source="https://acme.com/team")
    out = setup(tmp_path, [r])
    fake = Fake()
    go(out, fake)
    assert fake.asked == ["jane@acme.com"]


def test_accept_all_settles_the_whole_company_with_one_check_and_is_remembered(tmp_path):
    a, b = person("Jane", "Doe", "acme.com"), person("Raj", "Kumar", "acme.com")
    out = setup(tmp_path, [a, b])
    fake = Fake(default=("valid", "accepted_email", True))
    counts, _ = go(out, fake)
    assert len(fake.asked) == 1 and counts["catchall"] == 2
    assert rows(out, "people.csv") == [] and len(rows(out, "catchall.csv")) == 2
    # a new person at that company later costs nothing
    lf.write_csv_atomic(out / "people.csv", [person("Ann", "Lee", "acme.com")])
    fake2 = Fake()
    counts, _ = go(out, fake2)
    assert fake2.asked == [] and counts["catchall"] == 1 and counts["checks"] == 0
    assert len(rows(out, "catchall.csv")) == 3


def test_catchall_row_is_promoted_when_the_api_confirms_it(tmp_path):
    c = person("Jane", "Doe", "m365co.com", status="catchall")
    out = setup(tmp_path, [], [c])
    fake = Fake({c["email"]: ("valid", "accepted_email", False)})
    counts, _ = go(out, fake)
    assert counts["valid"] == 1 and rows(out, "catchall.csv") == []
    assert [r["status"] for r in rows(out, "people.csv")] == ["valid"]
    assert len(rows(out, "valid.csv")) == 1


def test_catchall_rows_can_be_left_alone(tmp_path):
    out = setup(tmp_path, [], [person("Jane", "Doe", "m365co.com", status="catchall")])
    fake = Fake()
    go(out, fake, catchall=False)
    assert fake.asked == [] and len(rows(out, "catchall.csv")) == 1


def test_unverified_rows_come_before_greylist_and_catchall(tmp_path):
    g = person("Gary", "Grey", "b.com", status="greylist")
    u = person("Una", "New", "c.com")
    c = person("Cat", "All", "a.com", status="catchall")
    out = setup(tmp_path, [g, u], [c])
    fake = Fake(default=("valid", "accepted_email", False))
    go(out, fake)
    assert fake.asked == [u["email"], g["email"], c["email"]]


def test_each_address_is_asked_once_unless_retry(tmp_path):
    g = person("Gary", "Grey", "b.com", status="greylist")
    out = setup(tmp_path, [g])
    fake = Fake(default=("unknown", "temporarily_blocked", False))
    counts, _ = go(out, fake)
    assert counts["greylist"] == 1 and len(fake.asked) == 1
    go(out, fake)
    assert len(fake.asked) == 1                            # remembered in verify-state.json
    go(out, fake, retry=True)
    assert len(fake.asked) == 2


def test_two_unclear_answers_leave_the_company_for_later(tmp_path):
    ps = [person(f, "Doe", "slow.com") for f in ("Ann", "Bob", "Cy")]
    out = setup(tmp_path, ps)
    fake = Fake(default=("unknown", "timeout", False))
    counts, _ = go(out, fake)
    assert len(fake.asked) == 2 and counts["not_reached"] == 1
    assert {r["status"] for r in rows(out, "people.csv")} == {"unverified"}


def test_no_mail_server_changes_nothing_and_stops_the_company(tmp_path):
    ps = [person(f, "Doe", "gone.com") for f in ("Ann", "Bob")]
    out = setup(tmp_path, ps)
    fake = Fake(default=("invalid", "no_mx_record", False))
    counts, _ = go(out, fake)
    assert len(fake.asked) == 1 and counts["no_mail_server"] == 1
    assert [r["email"] for r in rows(out, "people.csv")] == sorted(p["email"] for p in ps)


def test_daily_allowance_and_run_cap_stop_cleanly(tmp_path):
    ps = [person(f, "Doe", f"{f.lower()}.com") for f in ("Ann", "Bob", "Cy", "Di")]
    out = setup(tmp_path, ps)
    fake = Fake(default=("valid", "accepted_email", False))
    counts, logs = go(out, fake, per_day={"fake": 2})
    assert counts["checks"] == 2 and counts["valid"] == 2 and counts["not_reached"] == 2
    assert any("allowance of 2" in line for line in logs)
    counts, _ = go(out, fake, per_day={"fake": 2})
    assert counts["checks"] == 0                           # usage is kept for the day
    counts, _ = go(out, fake, max_checks=1)
    assert counts["checks"] == 1


def test_provider_stop_keeps_what_was_checked(tmp_path):
    ps = [person(f, "Doe", f"{f.lower()}.com") for f in ("Ann", "Bob")]
    out = setup(tmp_path, ps)
    fake = Fake(default=("valid", "accepted_email", False), stop_after=1)
    counts, logs = go(out, fake)
    assert counts["valid"] == 1 and counts["not_reached"] == 1
    assert sorted(r["status"] for r in rows(out, "people.csv")) == ["unverified", "valid"]
    assert any("used up" in line for line in logs)


def test_logs_never_show_addresses(tmp_path):
    p = person("Jane", "Doe", "acme.com")
    out = setup(tmp_path, [p])
    _, logs = go(out, Fake({p["email"]: ("valid", "accepted_email", False)}))
    assert not any("@" in line or "jane" in line.lower() for line in logs)


def test_state_file_holds_no_addresses(tmp_path):
    p = person("Jane", "Doe", "acme.com")
    out = setup(tmp_path, [p])
    go(out, Fake())
    text = (out / av.STATE_FILE).read_text(encoding="utf-8")
    assert "@" not in text and "jane" not in text.lower()


# ------------------------------------------------------------------ command line and quota row
def test_cli_skips_without_a_key(tmp_path, monkeypatch, capsys):
    for n in ("QUICKEMAILVERIFICATION_API_KEY", "QUICKEMAILVERIFICATION_API_KEY_FILE"):
        monkeypatch.delenv(n, raising=False)
    out = setup(tmp_path, [person("Jane", "Doe", "acme.com")])
    assert lf.main(["--verify-pending", "--verify-api", "--out", str(out)]) == 0
    assert "API check skipped" in capsys.readouterr().err + capsys.readouterr().out


def test_cli_needs_verify_pending(tmp_path):
    with pytest.raises(SystemExit):
        lf.main(["--verify-api", "--out", str(tmp_path)])


def test_quota_row_counts_todays_checks(tmp_path):
    st = av.State(tmp_path / av.STATE_FILE)
    for _ in range(3):
        st.add("quickemailverification")
    st.set_left("quickemailverification", 97)
    st.save()

    class Ok:
        def check(self):
            pass
    rep = quota.report(tmp_path, {"QUICKEMAILVERIFICATION_API_KEY": KEY}, make=lambda n, k: Ok())
    t = {x["name"]: x for x in rep["tools"]}["quickemailverification"]
    assert (t["used"], t["cap"], t["left"], t["status"]) == (3, 100, 97, "ready")
    none = quota.report(tmp_path, {}, make=lambda n, k: Ok())
    assert {x["name"]: x for x in none["tools"]}["quickemailverification"]["status"] == "no_key"


def test_apiverify_rotates_across_multiple_keys(tmp_path):
    ps = [person(f, "Doe", f"{f.lower()}.com") for f in ("Ann", "Bob", "Cy")]
    out = setup(tmp_path, ps)
    f1 = Fake(default=("valid", "accepted_email", False), stop_after=1)
    f1.key = "qev-key-one-111"
    f2 = Fake(default=("valid", "accepted_email", False))
    f2.key = "qev-key-two-222"
    state = av.State(out / av.STATE_FILE)
    counts = av.run(lf, out, [f1, f2], state, av.Options(), log=lambda _m: None)
    assert counts["valid"] == 3 and counts["checks"] == 3
    raw = (out / av.STATE_FILE).read_text(encoding="utf-8")
    assert "qev-key-one-111" not in raw and "qev-key-two-222" not in raw
    assert state.used(f1.name, kid=enrich.key_id("qev-key-one-111")) == 1
    assert state.used(f2.name, kid=enrich.key_id("qev-key-two-222")) == 2


# ------------------------------------------------------------------ the best leads first
def lead(first, last, domain, source, title="", status="unverified"):
    return lf.make_row(email=f"{first}.{last}@{domain}".lower(), first=first, last=last, title=title, domain=domain, status=status, source=source)


def test_published_then_it_people_then_guesses_and_stale_leads_last(tmp_path):
    out = setup(tmp_path, [
        lead("Al", "Guess", "aaa.com", "s; via=research; email=guessed:first.last"), lead("Ed", "Hunter", "hhh.com", "hunter"),
        lead("Ida", "Tee", "aab.com", "s; email=guessed:first.last", "Head of IT"), lead("Pat", "Page", "zzz.com", "s; email=published; via=research"),
        lead("Rae", "Port", "yyy.com", "s; email=reported; via=research"), lead("Old", "News", "ccc.com", "s; email=published; via=research; stale=2016", "CIO"),
        lead("Gus", "Page", "zzz.com", "s; email=guessed:first.last")])
    c = Fake(default=("valid", "accepted_email", False))
    go(out, c)
    assert [e.split("@")[0] for e in c.asked] == ["pat.page", "rae.port", "ida.tee", "ed.hunter", "al.guess", "gus.page", "old.news"]


def test_known_accept_all_companies_are_settled_even_without_checks_left(tmp_path):
    out = setup(tmp_path, [lead("Jane", "Doe", "zall.com", "s; email=published"), lead("Al", "Bee", "aaa.com", "s; email=published")])
    state = av.State(out / av.STATE_FILE)
    state.mark_accept_all("zall.com")
    state.save()
    counts, _ = go(out, Fake(stop_after=0))
    assert counts["catchall"] == 1 and counts["not_reached"] == 1 and counts["checks"] == 0
    assert [r["email"] for r in rows(out, "catchall.csv")] == ["jane.doe@zall.com"] and [r["email"] for r in rows(out, "people.csv")] == ["al.bee@aaa.com"]


def test_a_dead_company_is_asked_once_and_a_wrong_address_is_kept_in_source(tmp_path):
    out = setup(tmp_path, [lead("Jane", "Doe", "dead.com", "s; email=published"), lead("Al", "Bee", "dead.com", "s; email=guessed:first.last"), lead("Cy", "Dee", "ok.com", "s; email=published")])
    c = Fake({"jane.doe@dead.com": ("invalid", "invalid_domain", False)})
    go(out, c)
    assert c.asked == ["jane.doe@dead.com", "cy.dee@ok.com"]
    r = next(r for r in rows(out, "people.csv") if r["last"] == "Dee")
    assert (r["email"], r["status"]) == ("", "invalid") and r["source"].endswith("tried=cy.dee@ok.com")
