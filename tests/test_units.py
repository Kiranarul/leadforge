"""Unit tests for LeadForge. They must pass with zero network access."""

import concurrent.futures as cf
import csv
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import leadforge as lf  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail loudly if any test touches the network."""
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)


# ---------------------------------------------------------------- security.txt
def test_security_txt_contact_and_hiring():
    text = (
        "# comment\n"
        "Contact: mailto:security@acme.com\n"
        "Contact: https://acme.com/report\n"
        "contact: tel:+1-201-555-0123\n"
        "Hiring: https://acme.com/jobs/security\n"
        "Expires: 2030-01-01T00:00:00.000Z\n"
    )
    r = lf.parse_security_txt(text)
    assert r["contact"] == ["mailto:security@acme.com", "https://acme.com/report", "tel:+1-201-555-0123"]
    assert r["hiring"] == ["https://acme.com/jobs/security"]
    assert r["emails"] == ["security@acme.com"]


def test_security_txt_pgp_signed():
    text = (
        "-----BEGIN PGP SIGNED MESSAGE-----\n"
        "Hash: SHA256\n"
        "\n"
        "Contact: mailto:psirt@acme.com?subject=report\n"
        "- Contact: mailto:cert@acme.com\n"
        "-----BEGIN PGP SIGNATURE-----\n"
        "Contact: mailto:inside-signature@acme.com\n"
        "-----END PGP SIGNATURE-----\n"
    )
    r = lf.parse_security_txt(text)
    assert r["emails"] == ["psirt@acme.com", "cert@acme.com"]


# ---------------------------------------------------------------- robots.txt
def test_robots_only_star_and_own_groups():
    text = (
        "User-agent: Googlebot\nDisallow: /google-only\n\n"
        "User-agent: *\nDisallow: /private\nAllow: /public\n\n"
        "User-agent: LeadForge\nDisallow: /team\nCrawl-delay: 5\n"
    )
    rules, delay = lf.parse_robots_full(text)
    assert rules == ["/private", "/team"]
    assert delay == 5.0
    assert lf.robots_allows(rules, "/google-only")
    assert not lf.robots_allows(rules, "/private/x")
    assert not lf.robots_allows(rules, "/team")


def test_robots_grouped_agents_and_empty_disallow():
    text = "User-agent: bingbot\nUser-agent: *\nDisallow:\n"
    rules = lf.parse_robots(text)
    assert rules == []
    assert lf.robots_allows(rules, "/anything")


def test_robots_wildcards():
    rules = ["/*.pdf$", "/admin*", "/search"]
    assert not lf.robots_allows(rules, "/files/report.pdf")
    assert lf.robots_allows(rules, "/files/report.pdf?x=1")
    assert not lf.robots_allows(rules, "/administrator")
    assert not lf.robots_allows(rules, "/search?q=1")
    assert lf.robots_allows(rules, "/about")
    assert not lf.robots_allows(lf.DISALLOW_ALL, "/")


# ---------------------------------------------------------------- patterns
def test_pattern_order_in_domain():
    got = lf.permutations("Ravi", "Sharma", "acme.in")
    assert got[:2] == ["ravi.sharma@acme.in", "ravi@acme.in"]
    assert len(got) == 6


def test_pattern_order_co_in_domain():
    got = lf.permutations("Priya", "Nair", "example.co.in")
    assert got[0] == "priya.nair@example.co.in"
    assert got[1] == "priya@example.co.in"


def test_pattern_order_other_domains():
    got = lf.permutations("Jane", "Doe", "acme.com")
    assert got[:3] == ["jane.doe@acme.com", "jdoe@acme.com", "jane@acme.com"]
    assert "j.doe@acme.com" in got
    assert len(got) <= 6


def test_patterns_fold_accents_and_cap():
    got = lf.permutations("José", "Núñez-Pérez", "acme.de", limit=10)
    assert got[0] == "jose.nunezperez@acme.de"
    assert len(got) == 6
    assert len(set(got)) == len(got)


@pytest.mark.parametrize("first, last, want", [
    ("Carey M.", "Howard", "carey.howard"), ("Noel A.", "Garcia Jr.", "noel.garcia"),
    ("Emily", "Weber DNP", "emily.weber"), ("Mary Ann", "Lee", "maryann.lee"),
    ("C. Shane", "Smith", "cshane.smith"), ("Wei", "Ma", "wei.ma"), ("Lan", "Do", "lan.do")])
def test_middle_initials_and_degrees_stay_out_of_addresses(first, last, want):
    assert lf.permutations(first, last, "acme.com")[0] == want + "@acme.com"
    assert lf.infer_pattern(first, last, want) == "first.last"


def test_learned_pattern_goes_first():
    got = lf.permutations("Jane", "Doe", "acme.com", learned="firstl")
    assert got[0] == "janed@acme.com"
    assert len(got) == 6


# ---------------------------------------------------------------- roles
@pytest.mark.parametrize("addr", ["info@acme.com", "IT@acme.com", "sales@x.io", "support",
                                  "admin@a.b", "hr@a.b", "careers@a.b", "press@a.b", "info+web@a.b"])
def test_role_detected(addr):
    assert lf.is_role(addr)


def test_person_not_role_and_roles_excluded_from_patterns():
    assert not lf.is_role("jane.doe@acme.com")
    assert lf.infer_pattern("Info", "Desk", "info") is None
    assert "it@acme.com" not in lf.permutations("It", "Smith", "acme.com")


# ---------------------------------------------------------------- names and scoring
def test_name_tokens():
    assert lf.split_name("Jane Doe") == (["Jane", "Doe"], "")
    assert lf.split_name("Ravi Kumar Sharma")[0] == ["Ravi", "Kumar", "Sharma"]
    assert lf.split_name("Jane Doe, CISO") == (["Jane", "Doe"], "CISO")
    assert lf.split_name("Dr. Mary O'Brien - Head of GRC") == (["Mary", "O'Brien"], "Head of GRC")
    assert lf.split_name("jane doe") is None
    assert lf.split_name("Our Leadership Team") is None
    assert lf.split_name("Information Security") is None
    assert lf.split_name("CISO") is None


def test_extract_people_relations_and_scores():
    lines = ["Leadership", "Jane Doe", "Chief Information Security Officer",
             "Sam Lee, SOC Manager", "Welcome to Acme", "Contact Sales"]
    people = {p.full: p for p in lf.extract_people(lines, on_team_page=False)}
    assert set(people) == {"Jane Doe", "Sam Lee"}
    assert people["Jane Doe"].relation == "next_line"
    assert people["Jane Doe"].confidence == 0.80          # 0.35 + 0.30 + senior 0.15
    assert people["Sam Lee"].relation == "same_line"
    assert people["Sam Lee"].confidence == 0.65


def test_no_title_no_person_and_threshold():
    assert lf.extract_people(["Jane Doe", "Loves hiking"]) == []
    low = lf.score_candidate("prev_line", "SOC Analyst Lead")
    assert low < lf.CONFIDENCE_THRESHOLD                      # goes to review.csv
    assert lf.score_candidate("prev_line", "SOC Lead", on_team_page=True) >= lf.CONFIDENCE_THRESHOLD
    assert lf.score_candidate("same_line", "Barista") == 0.0


# ---------------------------------------------------------------- catch-all cache
def test_catchall_cache_probes_once_per_domain_concurrently():
    calls = []
    lock = threading.Lock()

    def probe(domain):
        with lock:
            calls.append(domain)
        time.sleep(0.05)
        return "catchall"

    cache = lf.CatchAllCache()
    with cf.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda d: cache.get(d, probe), ["a.com"] * 6 + ["b.com"] * 4))
    assert results == ["catchall"] * 10
    assert sorted(calls) == ["a.com", "b.com"]


class ScriptedVerifier(lf.Verifier):
    """Verifier whose SMTP sessions are scripted; no sockets involved."""

    def __init__(self, script):
        super().__init__(proxy=None, helo="test.local", sleep=self._sleep)
        self.script = list(script)
        self.sessions = []
        self.sleeps = 0

    def _sleep(self, _s):
        self.sleeps += 1

    def session(self, mx, addrs):
        self.sessions.append(list(addrs))
        step = self.script.pop(0)
        if step == "down":
            raise lf.SmtpUnavailable("ConnectionRefusedError")
        return step(addrs) if callable(step) else step


def test_greylist_retries_then_valid():
    v = ScriptedVerifier([
        lambda a: [(a[0], "retry")],
        lambda a: [(a[0], "valid")],
    ])
    outcome = v.probe(["mx.acme.com"], ["j.doe@acme.com"], time.monotonic() + 600)
    assert outcome == ("valid", "j.doe@acme.com")
    assert v.sleeps == 1


def test_greylist_gives_up_after_two_retries():
    v = ScriptedVerifier([lambda a: [(a[0], "retry")]] * 3)
    assert v.probe(["mx"], ["x@acme.com"], time.monotonic() + 600) == ("greylist", None)
    assert v.sleeps == 2 and len(v.sessions) == 3


def test_verify_domain_splits_valid_invalid_and_caches_catchall():
    def rcpt(addrs):
        if addrs[0].startswith("lf-"):
            return [(addrs[0], "invalid")]          # random address rejected: not catch-all
        if addrs[0] == "j.doe@acme.com":
            return [(addrs[0], "invalid"), (addrs[1], "valid")]
        return [(a, "invalid") for a in addrs]

    v = ScriptedVerifier([rcpt] * 10)
    leads = [
        lf.Lead(lf.make_row(email="j.doe@acme.com", status="unverified"), "people",
                ["j.doe@acme.com", "jane.doe@acme.com"], True),
        lf.Lead(lf.make_row(email="s.lee@acme.com", status="unverified"), "people",
                ["s.lee@acme.com"], True),
    ]
    with cf.ThreadPoolExecutor(3) as pool:
        v.verify_domain("acme.com", ["mx.acme.com"], leads, pool, time.monotonic() + 600)
        later = lf.Lead(lf.make_row(email="x.y@acme.com", status="unverified"), "people", ["x.y@acme.com"], True)
        v.verify_domain("acme.com", ["mx.acme.com"], [later], pool, time.monotonic() + 600)
    assert leads[0].row["status"] == "valid" and leads[0].row["email"] == "jane.doe@acme.com"
    assert leads[1].row["status"] == "invalid"
    assert sum(1 for s in v.sessions if s[0].startswith("lf-")) == 1
    routed = lf.route_leads(leads)
    assert len(routed["valid.csv"]) == 1 and len(routed["people.csv"]) == 2


def test_m365_and_catchall_domains_marked_catchall():
    assert lf.is_m365(["acme-com.mail.protection.outlook.com"])
    assert not lf.is_m365(["aspmx.l.google.com"])
    v = ScriptedVerifier([lambda a: [(a[0], "valid")]])        # random address accepted
    lead = lf.Lead(lf.make_row(email="j.doe@acme.com", status="unverified"), "people", ["j.doe@acme.com"], True)
    with cf.ThreadPoolExecutor(1) as pool:
        v.verify_domain("acme.com", ["mx.acme.com"], [lead], pool, time.monotonic() + 60)
    assert lead.row["status"] == "catchall"
    assert lf.route_leads([lead])["catchall.csv"] == [lead.row]


def test_smtp_classification_and_breaker():
    assert lf.classify_rcpt(250, "OK") == "valid"
    assert lf.classify_rcpt(451, "try later") == "retry"
    assert lf.classify_rcpt(550, "5.1.1 user unknown") == "invalid"
    assert lf.classify_rcpt(554, "blocked using Spamhaus") == "blocked"
    v = ScriptedVerifier(["down"] * 20)
    for _ in range(lf.SMTP_BREAKER):
        assert v.probe(["mx"], ["a@b.com"], time.monotonic() + 60) == ("error", None)
    assert v.disabled


# ---------------------------------------------------------------- CSV dedupe and outputs
def test_dedupe_email_then_name_domain():
    rows = [
        lf.make_row(email="J.Doe@acme.com", first="Jane", last="Doe", domain="acme.com", status="valid"),
        lf.make_row(email="j.doe@acme.com", first="Jane", last="Doe", domain="acme.com", status="unverified"),
        lf.make_row(email="jane.doe@acme.com", first="jane", last="DOE", domain="acme.com"),
        lf.make_row(email="", first="Jane", last="Doe", domain="other.com", status="name_only"),
        lf.make_row(email="info@acme.com", domain="acme.com", status="role"),
    ]
    out = lf.dedupe_rows(rows)
    assert [r["email"] for r in out] == ["J.Doe@acme.com", "", "info@acme.com"]
    assert out[0]["status"] == "valid"


def test_merge_keeps_existing_rows_and_unions_done(tmp_path):
    out, art = tmp_path / "out", tmp_path / "artifacts" / "out-001"
    o = lf.Outputs(out)
    o.ensure()
    o.append("people.csv", [lf.make_row(email="j.doe@acme.com", first="Jane", last="Doe",
                                        domain="acme.com", status="valid")])
    o.mark_done("acme.com")
    a = lf.Outputs(art)
    a.append("people.csv", [lf.make_row(email="j.doe@acme.com", domain="acme.com", status="unverified"),
                            lf.make_row(email="a.b@zed.io", first="Al", last="Bee", domain="zed.io",
                                        title="=cmd()", status="unverified")])
    a.mark_done("zed.io")
    lf.merge_outputs(out, [art])
    with open(out / "people.csv", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["email"] for r in rows] == ["j.doe@acme.com", "a.b@zed.io"]
    assert rows[0]["status"] == "valid"
    assert rows[1]["title"] == "'=cmd()"                     # formula injection neutralised
    assert (out / "done.txt").read_text().split() == ["acme.com", "zed.io"]
    with open(out / "new-leads.csv", newline="", encoding="utf-8") as fh:
        assert [r["email"] for r in csv.DictReader(fh)] == ["a.b@zed.io"]   # only genuinely new rows
    lf.merge_outputs(out, [art])                                           # same artifact again
    with open(out / "new-leads.csv", newline="", encoding="utf-8") as fh:
        assert list(csv.DictReader(fh)) == []
    with open(out / "people.csv", newline="", encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh))) == 2


def test_domain_masking_in_logs(monkeypatch):
    monkeypatch.delenv("LEADFORGE_MASK_DOMAINS", raising=False)
    assert lf.dlabel("acme.com") == "acme.com"
    monkeypatch.setenv("LEADFORGE_MASK_DOMAINS", "1")
    label = lf.dlabel("acme.com")
    assert label.startswith("d:") and "acme" not in label and label == lf.dlabel("acme.com")


# ---------------------------------------------------------------- misc pure helpers
def test_parse_proxy_formats():
    p = lf.parse_proxy("10.0.0.1:1080")
    assert (p.host, p.port, p.username) == ("10.0.0.1", 1080, None)
    p = lf.parse_proxy("socks5://us:p@ss@proxy.example:9050")
    assert (p.host, p.port, p.username, p.password) == ("proxy.example", 9050, "us", "p@ss")
    assert "p@ss" not in repr(p)
    for bad in ("", "host", "host:abc", "user@host:1", "host:70000"):
        assert lf.parse_proxy(bad) is None


def test_plan_batches_and_domains(tmp_path):
    f = tmp_path / "d.txt"
    f.write_text("# list\nAcme.com\nhttps://www.zed.io/team\nacme.com\nnot a domain\nb.co.in\nc.org\n")
    doms = lf.load_domains(f)
    assert doms == ["acme.com", "zed.io", "b.co.in", "c.org"]
    assert lf.plan_batches(doms, {"zed.io"}, max_domains=2, batch_size=1) == [["acme.com"], ["b.co.in"]]
    assert lf.plan_batches(doms, set(), 300, 3) == [["acme.com", "zed.io", "b.co.in"], ["c.org"]]


def test_decode_body_without_declared_charset():
    assert lf.decode_body("Tenable®".encode("utf-8"), None) == "Tenable®"
    assert lf.decode_body("Café".encode("cp1252"), None) == "Café"
    assert lf.decode_body("Café".encode("latin-1"), "iso-8859-1") == "Café"


def test_dmarc_budget_and_email_extraction():
    assert lf.parse_dmarc(["v=spf1 -all", "v=DMARC1; p=Reject; rua=mailto:x@y"]) == "p=reject"
    assert lf.parse_dmarc([]) == "missing"
    assert not lf.budget_exceeded(0, 10_000, None)
    assert lf.budget_exceeded(0, 75 * 60, 75)
    assert not lf.budget_exceeded(0, 74 * 60, 75)
    text = "Mail jane.doe@acme.com or x@mail.acme.com, not logo@2x.png or bob@other.com."
    assert lf.extract_emails(text, "acme.com") == {"jane.doe@acme.com", "x@mail.acme.com"}


# ---------------------------------------------------------------- offline end-to-end
class FakeHttp:
    def __init__(self, pages):
        self.pages = pages
        self.requested = []
        self.robots_cache = {}

    def remaining(self, _domain):
        return 100

    def set_crawl_delay(self, _host, _delay):
        pass

    def get(self, domain, url, rules=None):
        path = url.split("://", 1)[1].split("/", 1)
        path = "/" + (path[1] if len(path) > 1 else "")
        if rules is not None and not lf.robots_allows(rules, path):
            return None
        self.requested.append(url)
        if url not in self.pages:
            return lf.Fetched(url, 404, "text/html", "not found")
        status, ctype, body = self.pages[url]
        return lf.Fetched(url, status, ctype, body)


@pytest.mark.skipif(lf.BeautifulSoup is None, reason="beautifulsoup4 not installed")
def test_harvest_only_pipeline_offline():
    pages = {
        "https://acme.com/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /private\n"),
        "https://acme.com/.well-known/security.txt": (200, "text/plain", "Contact: mailto:psirt@acme.com\n"),
        "https://acme.com/": (200, "text/html", """
            <html><head><meta property="og:site_name" content="Acme Corp"></head><body>
            <a href="/our-people">Our people</a> <a href="/private/team">Private team</a>
            <a href="mailto:info@acme.com">Email us</a> <a href="tel:+1 201 555 0100">Call</a>
            </body></html>"""),
        "https://acme.com/our-people": (200, "text/html", """
            <html><body><section>
              <div class="card"><h3>Jane Doe</h3><p>Chief Information Security Officer</p>
                <a href="https://www.linkedin.com/in/Jane-Doe-123">LinkedIn</a></div>
              <div class="card"><h3>John Smith</h3><p>VP Engineering</p>
                <a href="mailto:john.smith@acme.com">email</a></div>
              <div class="card"><h3>Ravi Kumar Sharma</h3><p>Head of DevSecOps</p></div>
              <p>Pat Kim</p><p>Loves sailing</p>
            </section></body></html>"""),
    }
    http = FakeHttp(pages)
    routed = lf.process_domain("acme.com", http, dns_fn=lambda d: (["mx.acme.com"], "p=reject"))
    assert not any("/private" in u for u in http.requested)
    people = {(r["first"], r["last"]): r for r in routed["people.csv"] if r["first"]}
    roles = sorted(r["email"] for r in routed["people.csv"] if r["status"] == "role")
    assert roles == ["info@acme.com", "psirt@acme.com"]        # security.txt contacts are role mailboxes
    assert routed["review.csv"] == []
    assert set(people) == {("Jane", "Doe"), ("John", "Smith"), ("Ravi", "Sharma")}
    assert all(r["status"] == "unverified" and r["company"] == "Acme Corp" for r in people.values())
    assert people[("John", "Smith")]["email"] == "john.smith@acme.com"
    # Published john.smith@ teaches first.last, which then leads for the others.
    assert people[("Jane", "Doe")]["email"] == "jane.doe@acme.com"
    assert people[("Jane", "Doe")]["linkedin"] == "https://www.linkedin.com/in/jane-doe-123"
    assert people[("Ravi", "Sharma")]["email"] == "ravi.sharma@acme.com"
    assert routed["catchall.csv"] == [] and routed["valid.csv"] == []


def test_run_twice_does_not_reprocess(tmp_path, monkeypatch):
    domains = tmp_path / "domains.txt"
    domains.write_text("acme.com\nzed.io\n")
    seen = []

    def fake_process(domain, *_a, **_k):
        seen.append(domain)
        return {name: [] for name in lf.CSV_FILES}

    class DummyHttp:
        def __init__(self, *_a, **_k):
            pass

    monkeypatch.setattr(lf, "process_domain", fake_process)
    monkeypatch.setattr(lf, "HttpClient", DummyHttp)
    monkeypatch.delenv("SOCKS5_PROXY", raising=False)
    argv = ["--domains", str(domains), "--out", str(tmp_path / "out"), "--proxy-env"]
    assert lf.main(argv) == 0
    assert lf.main(argv) == 0
    assert sorted(seen) == ["acme.com", "zed.io"]
    assert (tmp_path / "out" / "people.csv").read_text().startswith("email,first,last")


def test_run_crawls_sites_in_parallel_and_writes_every_result(tmp_path, monkeypatch):
    import threading as th
    names = [f"site{i}.com" for i in range(12)]
    domains = tmp_path / "domains.txt"
    domains.write_text("\n".join(names) + "\n")
    active, peak, lock = [0], [0], th.Lock()

    def fake_process(domain, *_a, **_k):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        if domain == "site3.com":
            raise RuntimeError("boom")
        return {name: [] for name in lf.CSV_FILES}

    class DummyHttp:
        def __init__(self, *_a, **_k):
            pass

    monkeypatch.setattr(lf, "process_domain", fake_process)
    monkeypatch.setattr(lf, "HttpClient", DummyHttp)
    out = tmp_path / "out"
    assert lf.main(["--domains", str(domains), "--out", str(out), "--workers", "4"]) == 0
    assert 1 < peak[0] <= 4
    done = set((out / lf.DONE_FILE).read_text().split())
    assert done == set(names) - {"site3.com"}      # a failing site is not marked done


def test_run_budget_stops_starting_new_sites(tmp_path, monkeypatch):
    domains = tmp_path / "domains.txt"
    domains.write_text("a.com\nb.com\nc.com\n")
    seen = []
    calls = [0]

    def clock():                                # start, then every check is over budget
        calls[0] += 1
        return 0.0 if calls[0] == 1 else 10_000.0

    def fake_process(domain, *_a, **_k):
        seen.append(domain)
        return {name: [] for name in lf.CSV_FILES}

    class DummyHttp:
        def __init__(self, *_a, **_k):
            pass

    monkeypatch.setattr(lf, "process_domain", fake_process)
    monkeypatch.setattr(lf, "HttpClient", DummyHttp)
    monkeypatch.setattr(lf.time, "monotonic", clock)
    assert lf.main(["--domains", str(domains), "--out", str(tmp_path / "out"),
                    "--budget-minutes", "1", "--workers", "2"]) == 0
    assert seen == []


# ---------------------------------------------------------------- verify-only mode
def _people_out(tmp_path, rows):
    out = tmp_path / "out"
    o = lf.Outputs(out)
    o.ensure()
    o.append("people.csv", rows)
    lf.write_csv_atomic(out / lf.NEW_FILE, rows)
    return out


def _read(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_pending_leads_rebuilds_candidates_and_skips_done_rows():
    rows = [
        lf.make_row(email="j.doe@acme.com", first="Jane", last="Doe", domain="acme.com",
                    status="unverified", source="https://acme.com/team; email=guessed:f.last"),
        lf.make_row(email="sam@acme.com", first="Sam", last="Lee", domain="acme.com",
                    status="unverified", source="https://acme.com/team; email=published"),
        lf.make_row(email="t.tried@acme.com", first="Tom", last="Tried", domain="acme.com",
                    status="unverified", source="x; email=guessed:f.last", verified_at="2026-01-01T00:00:00Z"),
        lf.make_row(email="v.ok@acme.com", first="Val", last="Ok", domain="acme.com", status="valid"),
        lf.make_row(email="info@acme.com", domain="acme.com", status="role"),
    ]
    groups = lf.pending_leads(rows)
    cands = {l.row["email"]: l.candidates for l in groups["acme.com"]}
    assert set(cands) == {"j.doe@acme.com", "sam@acme.com"}
    assert cands["j.doe@acme.com"][0] == "j.doe@acme.com" and len(cands["j.doe@acme.com"]) == 6
    assert "jane.doe@acme.com" in cands["j.doe@acme.com"]
    assert cands["sam@acme.com"] == ["sam@acme.com"]                     # published: exactly that one
    assert len(lf.pending_leads(rows, retry=True)["acme.com"]) == 3     # retry includes tried rows


def test_verify_pending_logs_progress_for_every_domain(tmp_path, capsys):
    rows = [lf.make_row(email=f"j.doe@d{i}.com", first="Jane", last="Doe", domain=f"d{i}.com",
                        status="unverified", source="p; email=published") for i in range(3)]
    out = _people_out(tmp_path, rows)
    mx = {"d0.com": ["mx.d0.com"], "d1.com": None, "d2.com": ["mx.d2.com"]}
    rcpt = lambda a: [(x, "invalid" if x.startswith("lf-") else "valid") for x in a]
    with cf.ThreadPoolExecutor(1) as pool:
        lf.verify_pending(out, ScriptedVerifier([rcpt] * 10), pool, dns_fn=lambda d: (mx[d], ""))
    err = capsys.readouterr().err
    assert [l for l in err.splitlines() if l.startswith("PROGRESS")] == \
        ["PROGRESS 1/3", "PROGRESS 2/3", "PROGRESS 3/3"]


def test_verify_pending_updates_files_and_is_idempotent(tmp_path):
    out = _people_out(tmp_path, [
        lf.make_row(email="j.doe@acme.com", first="Jane", last="Doe", domain="acme.com",
                    status="unverified", source="p; email=guessed:f.last"),
        lf.make_row(email="a.b@zed.io", first="Al", last="Bee", domain="zed.io",
                    status="unverified", source="p; email=guessed:f.last"),
        lf.make_row(email="info@acme.com", domain="acme.com", status="role"),
    ])

    def rcpt(addrs):
        if addrs[0].startswith("lf-"):
            return [(addrs[0], "invalid")]                            # acme.com is not catch-all
        return [(a, "valid" if a == "jane.doe@acme.com" else "invalid") for a in addrs]

    mx = {"acme.com": ["mx.acme.com"], "zed.io": ["zed-io.mail.protection.outlook.com"]}
    v = ScriptedVerifier([rcpt] * 10)
    with cf.ThreadPoolExecutor(1) as pool:
        counts = lf.verify_pending(out, v, pool, dns_fn=lambda d: (mx[d], "p=reject"))
    assert counts == {"valid": 1, "for_service": 1}      # Microsoft 365 is never asked from here
    people = _read(out / "people.csv")
    assert {(r["email"], r["status"]) for r in people} == {("info@acme.com", "role"), ("jane.doe@acme.com", "valid"), ("a.b@zed.io", "unverified")}
    assert {r["first"]: bool(r["verified_at"]) for r in people if r["first"]} == {"Jane": True, "Al": False}
    assert [r["email"] for r in _read(out / "valid.csv")] == ["jane.doe@acme.com"]
    assert _read(out / "catchall.csv") == []
    new = {r["first"]: r["status"] for r in _read(out / lf.NEW_FILE) if r["first"]}
    assert new == {"Jane": "valid", "Al": "unverified"}
    before = {n: (out / n).read_bytes() for n in ("people.csv", "valid.csv", "catchall.csv", lf.NEW_FILE)}
    with cf.ThreadPoolExecutor(1) as pool:
        assert lf.verify_pending(out, ScriptedVerifier([]), pool, dns_fn=lambda d: (mx[d], "")) == {"for_service": 1}
    assert before == {n: (out / n).read_bytes() for n in before}       # nothing pending: no rewrite


def test_verify_pending_marks_inconclusive_but_not_when_smtp_down(tmp_path):
    row = dict(email="j.doe@acme.com", first="Jane", last="Doe", domain="acme.com",
               status="unverified", source="p; email=guessed:f.last")
    out = _people_out(tmp_path / "a", [lf.make_row(**row)])
    blocked = lambda a: [(a[0], "invalid")] if a[0].startswith("lf-") else [(a[0], "blocked")]
    with cf.ThreadPoolExecutor(1) as pool:
        lf.verify_pending(out, ScriptedVerifier([blocked] * 5), pool, dns_fn=lambda d: (["mx"], ""))
    r = _read(out / "people.csv")[0]
    assert r["status"] == "unverified" and r["verified_at"]           # tried; skipped next time
    assert lf.pending_leads([r]) == {}

    out2 = _people_out(tmp_path / "b", [lf.make_row(**row)])
    with cf.ThreadPoolExecutor(1) as pool:
        lf.verify_pending(out2, ScriptedVerifier(["down"] * 20), pool, dns_fn=lambda d: (["mx"], ""))
    r2 = _read(out2 / "people.csv")[0]
    assert r2["status"] == "unverified" and not r2["verified_at"]     # never reached: stays pending


def test_verify_pending_checks_domains_side_by_side(tmp_path):
    rows = [lf.make_row(email=f"j.doe@d{i}.com", first="Jane", last="Doe", domain=f"d{i}.com",
                        status="unverified", source="p; email=published") for i in range(4)]
    out = _people_out(tmp_path, rows)

    def slow_dns(_d):                      # stands in for a slow mail server or greylist wait
        time.sleep(0.4)
        return None, ""

    t = time.monotonic()
    with cf.ThreadPoolExecutor(1) as pool:
        counts = lf.verify_pending(out, ScriptedVerifier([]), pool, dns_fn=slow_dns)
    assert counts == {"dns_error": 4}
    assert time.monotonic() - t < 1.2        # one after another would take 1.6 s


def test_dead_dns_server_is_skipped(monkeypatch):
    dns_resolver = pytest.importorskip("dns.resolver")

    class FakeResolver:
        def __init__(self, configure=True):
            self.nameservers = ["10.0.0.1", "8.8.8.8"] if configure else []
            self.timeout = self.lifetime = 0

        def resolve(self, *_a):
            if self.nameservers == ["10.0.0.1"]:
                raise dns_resolver.LifetimeTimeout(timeout=1.5, errors=[])
            return []

    monkeypatch.setattr(dns_resolver, "Resolver", FakeResolver)
    monkeypatch.setattr(lf, "_RESOLVER", None)
    assert lf._resolver().nameservers == ["8.8.8.8"]
    assert lf._resolver() is lf._resolver()                           # probed once per run
    monkeypatch.setattr(lf, "_RESOLVER", None)


def test_verify_pending_cli_requires_smtp_path(tmp_path, monkeypatch):
    monkeypatch.delenv("SOCKS5_PROXY", raising=False)
    assert lf.main(["--verify-pending", "--out", str(tmp_path / "out")]) == 2


# ---------------------------------------------------------------- a listed internet address
@pytest.mark.parametrize("code, text, want", [
    (550, "5.1.1 The email account that you tried to reach does not exist", "invalid"), (550, "5.1.1 User Unknown", "invalid"),
    (550, "No such user here", "invalid"), (550, "Requested action not taken: mailbox unavailable", "invalid"), (550, "Invalid Recipient", "invalid"),
    (550, "5.7.1 Service unavailable, client host [1.2.3.4] blocked using zen.spamhaus.org", "blocked"),
    (550, "5.7.1 Message could not be accepted", "blocked"), (554, "5.4.1 Recipient address rejected: Access denied", "blocked"), (554, "", "blocked")])
def test_only_a_plain_no_such_mailbox_makes_an_address_invalid(code, text, want):
    assert lf.classify_rcpt(code, text) == want


def test_on_a_blocklist_only_trusted_mail_systems_are_asked(tmp_path, capsys):
    v = ScriptedVerifier([lambda a: [(a[0], "valid")]])
    for _ in range(lf.LISTED_LIMIT):
        assert not v.narrow
        v._heard(554, b"Client host blocked, see https://check.spamhaus.org")
    v._heard(250, b"spamhaus says hi")
    assert v.narrow and capsys.readouterr().err.count("blocklist") == 1
    lead = lambda d: lf.Lead(lf.make_row(email=f"j.doe@{d}", domain=d, status="unverified"), "people", [f"j.doe@{d}"], True)
    a, b, c = lead("own.com"), lead("goog.com"), lead("ms.com")
    with cf.ThreadPoolExecutor(1) as pool:
        out = [v.verify_domain(x.row["domain"], [mx], [x], pool, time.monotonic() + 60) for x, mx in
               ((a, "mail.own.com"), (b, "aspmx.l.google.com"), (c, "ms-com.mail.protection.outlook.com"))]
    assert out == ["for_service", "catchall", "for_service"] and v.accepting == {"goog.com"}
    assert [x.row["status"] for x in (a, b, c)] == ["unverified", "catchall", "unverified"] and not a.row["verified_at"]


def test_an_invalid_address_stays_readable():
    r = lf.make_row(email="j.doe@acme.com", status="unverified", source="p; email=published")
    lf.mark_invalid(r)
    assert (r["email"], r["status"], r["source"]) == ("", "invalid", "p; email=published; tried=j.doe@acme.com")
    lf.mark_invalid(r)
    assert r["source"].count("tried=") == 1
