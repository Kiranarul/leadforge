"""Phone extraction tests. No network: every socket call fails loudly."""

import csv
import socket
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import leadforge as lf  # noqa: E402
import phones  # noqa: E402
import sources  # noqa: E402
from cache import DiskCache  # noqa: E402
from sources import directories, documents, onpage, registry, tenders  # noqa: E402

bs4 = pytest.importorskip("bs4")
BeautifulSoup = bs4.BeautifulSoup

IN_MOBILE = "+91 98765 43210"
IN_MOBILE_E164 = "+919876543210"
IN_LANDLINE = "022 2345 6789"
US_NUMBER = "+1 212 736 5000"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def guard(*_a, **_k):
        raise RuntimeError("network access attempted in a unit test")
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)


def ph(raw, regions=("IN",)):
    p = phones.normalize(raw, regions)
    assert p is not None, raw
    return p


def rec(binding="same_node", raw=IN_MOBILE, first="Asha", last="Rao", domain="acme.in", regions=("IN",)):
    return phones.Record("onpage", "https://acme.in/", domain, ph(raw, regions), binding,
                         first=first if binding != "none" else "", last=last if binding != "none" else "")


# ---------------------------------------------------------------- normalisation and line type
def test_india_mobile_vs_landline_from_numbering_plan():
    m = ph("98765 43210")
    assert (m.e164, m.phone_type, m.line_type, m.line_type_confidence) == (IN_MOBILE_E164, "mobile", "mobile", "high")
    land = ph(IN_LANDLINE)
    assert (land.phone_type, land.line_type, land.line_type_confidence) == ("fixed_line", "fixed_line", "high")
    assert phones.normalize("1800 123 4567", ("IN",)).phone_type == "toll_free"
    assert phones.normalize("12345", ("IN",)) is None                      # invalid: rejected
    assert phones.normalize("98765 43210", ("US",)) is None                # not a valid US number


def test_us_numbers_are_never_mobile_without_carrier_lookup():
    us = ph(US_NUMBER, ("US",))
    assert us.line_type == "unknown" and us.line_type_confidence == ""
    r = phones.Record("onpage", "u", "acme.com", us, "same_node", first="Jane", last="Doe")
    assert r.tier == "D"                                                   # bound, but line type unknown
    soup = BeautifulSoup(f"<p>Jane Doe, Owner: <a href='tel:{US_NUMBER}'>call</a></p>", "html.parser")
    for r in onpage.scan_dom(soup, "https://acme.com/", "acme.com", "Acme", ("Jane Doe",)):
        assert r.phone.line_type != "mobile"


def test_extension_is_split_before_parsing():
    assert phones.split_extension("+91 22 2345 6789 ext. 12") == ("+91 22 2345 6789", "12")
    assert phones.split_extension("tel:+12127365000;ext=9") == ("+12127365000", "")   # tel params dropped
    assert phones.split_extension("(212) 736-5000 x204") == ("(212) 736-5000", "204")
    assert phones.split_extension("022 2345 6789 #5")[1] == "5"
    assert phones.split_extension("022 2345 6789,3")[1] == "3"
    assert phones.split_extension("98765 43210")[1] == ""
    p = ph("022 2345 6789 extn 101")
    assert (p.e164, p.ext) == ("+912223456789", "101")


def test_regions_from_tld():
    assert phones.regions_for("acme.co.in") == ("IN",)
    assert phones.regions_for("acme.co.uk") == ("GB",)
    assert phones.regions_for("acme.us") == ("US",)
    assert phones.regions_for("acme.com") == ("US", "IN")
    assert phones.page_regions("acme.com", "Order 9876543210 shipped") == ("US",)    # no India cue
    assert phones.page_regions("acme.com", "Pune, India") == ("US", "IN")


# ---------------------------------------------------------------- WhatsApp
def test_whatsapp_url_parsing_and_flag():
    assert phones.parse_whatsapp_url("https://wa.me/919876543210?text=hi") == IN_MOBILE_E164
    assert phones.parse_whatsapp_url("https://api.whatsapp.com/send?phone=919876543210") == IN_MOBILE_E164
    assert phones.parse_whatsapp_url("whatsapp://send?phone=+919876543210") == IN_MOBILE_E164
    assert phones.parse_whatsapp_url("https://example.com/send?phone=919876543210") is None
    assert phones.parse_whatsapp_url("https://wa.me/123") is None
    html = (f"<div><p>Mr. Asha Rao</p><a href='https://wa.me/919876543210'>Chat</a></div>"
            f"<p><a href='tel:+919812345678'>Call</a></p>")
    recs = onpage.scan_dom(BeautifulSoup(html, "html.parser"), "https://acme.in/", "acme.in")
    by = {r.phone.e164: r for r in recs}
    assert by[IN_MOBILE_E164].whatsapp is True                     # only from a WhatsApp URL
    assert by["+919812345678"].whatsapp is False


# ---------------------------------------------------------------- binding
def test_binding_same_node_same_block_none():
    html = f"""<html><body>
      <p id="a">Mr. Asha Rao: <a href="tel:{IN_MOBILE}">{IN_MOBILE}</a></p>
      <div class="card"><h4>Vikram Shah</h4><p>Director</p><p>Mobile: 98123 45678</p></div>
      <footer><p>Call us: 98111 22233</p></footer></body></html>"""
    soup = BeautifulSoup(html, "html.parser")
    recs = {r.phone.e164: r for r in onpage.scan_dom(soup, "https://acme.in/", "acme.in", "Acme", ("Vikram Shah",))}
    assert recs[IN_MOBILE_E164].binding == "same_node"
    assert (recs[IN_MOBILE_E164].first, recs[IN_MOBILE_E164].last) == ("Asha", "Rao")
    assert recs["+919812345678"].binding == "same_block"
    assert recs["+919811122233"].binding == "none"


def test_job_titles_and_abbreviations_are_not_names():
    # Real shapes seen on an institute's HR page during testing.
    text = ("Contact person: Assistant Registrar (Recruitment) Contact No: 022-2576 7935. "
            "Contact person: AR HR2 HCM1 Contact No: 022-2576 4056. "
            "Name of the person: Sourabh Mayekar Name of the person: Ms. Geeta Khare")
    names = [n.full for n in phones.find_names(text)]
    assert "Sourabh Mayekar" in names and "Geeta Khare" in names
    assert not any("Registrar" in n or "HR" in n or n.endswith("Name") for n in names)
    # A cue word in front of a titled name is trimmed, not fatal.
    (n,) = phones.find_names("Contact Rajesh Kumar, Director")
    assert (n.full, n.title) == ("Rajesh Kumar", "Director")
    assert phones.name_tokens("Assistant Registrar") is None
    assert [n.full for n in phones.find_names("Name: Dharmendra Designation: Clerk")] == []


def test_listing_row_number_does_not_steal_a_neighbours_name():
    html = f"""<table><tbody>
      <tr><td>Mr. Asha Rao</td><td>{IN_MOBILE}</td></tr>
      <tr><td>Mr. Vikram Shah</td><td>98123 45678</td></tr>
      <tr><td>Front desk</td><td>98111 22233</td></tr></tbody></table>"""
    soup = BeautifulSoup(html, "html.parser")
    recs = {r.phone.e164: r for r in onpage.scan_dom(soup, "https://acme.in/", "acme.in", "Acme")}
    assert (recs[IN_MOBILE_E164].first, recs["+919812345678"].first) == ("Asha", "Vikram")
    assert recs["+919811122233"].binding == "none"
    # One person with two numbers keeps both, whatever the order.
    one = f"<div><p>Mr. Asha Rao</p><p>Office 022 2345 6789</p><p>Mobile {IN_MOBILE}</p></div>"
    recs = onpage.scan_dom(BeautifulSoup(one, "html.parser"), "https://acme.in/", "acme.in", "Acme")
    assert {r.first for r in recs} == {"Asha"}


def test_jsonld_person_telephone_is_same_node_and_org_is_none():
    html = """<script type="application/ld+json">{"@type":"Organization","telephone":"022 2345 6789",
      "employee":{"@type":"Person","name":"Asha Rao","jobTitle":"Owner","telephone":"+91 98765 43210"}}</script>"""
    recs = {r.phone.e164: r for r in onpage.scan_scripts(BeautifulSoup(html, "html.parser"), "u", "acme.in")}
    assert recs[IN_MOBILE_E164].binding == "same_node" and recs[IN_MOBILE_E164].tier == "A"
    assert recs["+912223456789"].binding == "none"


def test_pdf_text_window_is_300_characters():
    filler = "x" * 250
    near = f"Contact person: Asha Rao {filler} Mobile {IN_MOBILE}"
    far = f"Contact person: Asha Rao {'x' * 350} Mobile {IN_MOBILE}"
    (r1,) = documents.records_from_text(near, "https://acme.in/a.pdf", "acme.in")
    (r2,) = documents.records_from_text(far, "https://acme.in/a.pdf", "acme.in")
    assert (r1.binding, r1.tier, r1.first) == ("same_document", "B", "Asha")
    assert (r2.binding, r2.tier) == ("none", "D")


def make_pdf(*lines):
    """A one-page PDF with each (x, y, text) drawn in the given order."""
    ops = "".join(f"BT /F1 11 Tf 1 0 0 1 {x} {y} Tm ({t}) Tj ET\n" for x, y, t in lines).encode("latin-1")
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>stream\n%s\nendstream" % (len(ops), ops),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, at = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (i, o)
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % a for a in at)
    return out + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref


def test_pdf_columns_keep_each_name_with_its_number():
    body = make_pdf((50, 700, "Dr. Bharath Chhabria"), (50, 680, "Contact: 9902555000"),
                    (320, 700, "Dr. Harshith Rao"), (320, 680, "Contact: 9845012345"))
    recs = documents.records_from_text(documents.pdf_text(body), "https://acme.in/a.pdf", "acme.in")
    assert {r.phone.e164: f"{r.first} {r.last}" for r in recs} == {
        "+919902555000": "Bharath Chhabria", "+919845012345": "Harshith Rao"}


def test_unreadable_pdfs_give_no_text(monkeypatch):
    good = make_pdf((50, 700, "Contact person: Asha Rao, reception desk"))
    assert "Asha Rao" in documents.pdf_text(good)
    assert documents.pdf_text(b"%PDF-1.4 this is not really a PDF") == ""
    assert documents.pdf_text(b"<html>") == "" and documents.pdf_text(b"") == ""

    def hangs(*a, **k):
        raise documents.subprocess.TimeoutExpired("pdftext", 60)
    monkeypatch.setattr(documents.subprocess, "run", hangs)
    assert documents.pdf_text(good) == ""


def test_pdf_reader_cleans_control_characters():
    from sources import pdftext
    assert pdftext.clean("Asha\r\nRao 442\x028500\x15") == "Asha\nRao 442-8500"


def test_document_rows_do_not_swap_names():
    text = ("1 Dr. Rajni Mittal M.D Nodal Officer\nDeptt. of Gynaecology\n9810501531\n"
            "2 Dr. Harsh Vardhan Singh Senior Biochemist\n(IT)\n9810910824\n"
            "3\nMrs. Sulakshna Chopra\nTutor 9811279934\n4 Mr. Sameer Khan")
    recs = documents.records_from_text(text, "https://acme.in/a.pdf", "acme.in")
    assert [(r.phone.e164[3:], r.first, r.last) for r in recs] == [
        ("9810501531", "Rajni", "Mittal"), ("9810910824", "Harsh", "Singh"), ("9811279934", "Sulakshna", "Chopra")]


def test_labelled_name_after_the_number_still_counts():
    text = "(323) 442-8958\nAttn: Rod Hanners, CEO\nKeck Hospital\n(323) 865-6924\nAttn: Marty Sargeant, CEO"
    recs = documents.records_from_text(text, "https://acme.com/a.pdf", "acme.com")
    assert [r.last for r in recs] == ["Hanners", "Sargeant"]


def test_by_line_keeps_wrapped_names_and_leaves_web_pages_alone():
    assert [n.full for n in phones.find_names("Dr. Asha\nRao", by_line=True)] == ["Asha Rao"]
    assert [n.full for n in phones.find_names("Mumbai Office\nAsha Rao, Director", by_line=True)] == ["Asha Rao"]
    assert [n.full for n in phones.find_names("Mrs. Asha Rao\nTutor")] == ["Asha Rao Tutor"]      # unchanged


# ---------------------------------------------------------------- tiers and assignment
def test_tier_rules_including_d():
    t = phones.compute_tier
    assert t("same_node", "mobile") == "A" and t("same_block", "mobile") == "A"
    assert t("same_document", "mobile") == "B"
    assert t("none", "fixed_line", "12") == "C" and t("same_node", "fixed_line", "12") == "C"
    assert t("same_node", "fixed_line", "") == "D"            # landline without extension: not a person line
    assert t("none", "mobile") == "D" and t("same_node", "unknown") == "D"
    assert t("same_node", "mobile", phone_type="toll_free") == "D"
    assert t("same_node", "voip") == "D"


def test_assign_d_never_in_people_and_c_only_without_ab():
    a_rec = rec("same_node")
    c_rec = rec("none", raw="022 2345 6789 ext 12")
    d_rec = rec("none", raw="98111 22233")
    res = phones.assign([a_rec, c_rec, d_rec])
    assert [r.tier for r in res.people] == ["A"]                 # C held back: the domain has an A
    assert [r.tier for r in res.company] == ["C"]
    assert [r.tier for r in res.unbound] == ["D"]
    res2 = phones.assign([rec("none", raw="022 2345 6789 ext 12"), rec("none", raw="98111 22233")])
    assert [r.tier for r in res2.people] == ["C"]                # no A/B: C may enter people


def test_shared_number_loses_binding_and_whatsapp_is_merged():
    r1 = rec("same_node", first="Asha", last="Rao")
    r2 = rec("same_node", first="Vikram", last="Shah")
    r3 = rec("none")
    r3.whatsapp = True
    (only,) = phones.dedupe_records([r1, r2, r3])
    assert only.binding == "none" and only.tier == "D" and only.whatsapp


def test_carrier_promotes_mobile_and_demotes_voip():
    us = ph(US_NUMBER, ("US",))
    phones.apply_carrier(us, {"valid": True, "line_type": "mobile", "carrier": "Verizon Wireless"})
    assert (us.line_type, us.carrier_checked) == ("mobile", True)
    assert phones.Record("onpage", "u", "acme.com", us, "same_node", first="Jane", last="Doe").tier == "A"
    v = ph(US_NUMBER, ("US",))
    phones.apply_carrier(v, {"valid": True, "line_type": "mobile", "carrier": "Bandwidth.com CLEC"})
    assert v.line_type == "voip"
    assert phones.Record("onpage", "u", "acme.com", v, "same_node", first="Jane", last="Doe").tier == "D"
    t = ph(US_NUMBER, ("US",))
    phones.apply_carrier(t, {"valid": True, "line_type": "voip", "carrier": "Twilio"})
    assert t.line_type == "voip"


def test_carrier_lookup_caps_and_uses_cache(tmp_path):
    from carrier import CarrierLookup
    calls = []

    class Sess:
        def get(self, url, params, timeout):
            calls.append(url)

            class R:
                def json(self_inner):
                    return {"valid": True, "line_type": "mobile", "carrier": "AT&T Mobility"}
            return R()
    cache = DiskCache(tmp_path)
    cl = CarrierLookup("k", 1, cache, session_factory=Sess, log=lambda m: None)
    r1 = phones.Record("onpage", "u", "a.com", ph(US_NUMBER, ("US",)), "same_node", first="Jane", last="Doe")
    r2 = phones.Record("onpage", "u", "a.com", ph("+1 650 253 0000", ("US",)), "same_node", first="John", last="Roe")
    assert cl.enrich([r1]) == 1 and r1.tier == "A"
    assert calls and calls[0].startswith("https://")             # HTTPS first
    assert cl.lookup(r2.phone) is None and len(calls) == 1       # limit of 1 reached
    cl2 = CarrierLookup("k", 0, cache, session_factory=Sess, log=lambda m: None)
    r3 = phones.Record("onpage", "u", "a.com", ph(US_NUMBER, ("US",)), "same_node", first="Jane", last="Doe")
    assert cl2.enrich([r3]) == 1 and len(calls) == 1             # served from cache, no new call
    assert lf.CarrierLookup("k", 500).limit == 100                # hard cap per run


# ---------------------------------------------------------------- cache and dedupe
def test_cache_round_trip_and_expiry(tmp_path):
    c = DiskCache(tmp_path / "c", max_age_days=30)
    assert c.get("page:https://a.com/") is None
    c.put("page:https://a.com/", {"status": 200, "text": "héllo"})
    got = c.get("page:https://a.com/")
    assert got["status"] == 200 and got["text"] == "héllo"
    old = DiskCache(tmp_path / "c", max_age_days=-1)                # no expiry
    assert old.get("page:https://a.com/") is not None
    p = c._path("page:https://a.com/")
    import os
    os.utime(p, (time.time() - 40 * 86400,) * 2)
    assert c.get("page:https://a.com/") is None                    # older than 30 days


def test_dedupe_order_email_linkedin_phone_name():
    base = dict(first="Asha", last="Rao", domain="acme.in")
    rows = [
        lf.make_row(email="asha@acme.in", **base),
        lf.make_row(email="asha@acme.in", first="Other", last="Person", domain="acme.in"),     # same email
        lf.make_row(linkedin="https://www.linkedin.com/in/x", first="L", last="One", domain="b.in"),
        lf.make_row(linkedin="https://www.linkedin.com/in/x", first="L", last="Two", domain="b.in"),
        lf.make_row(phone_e164=IN_MOBILE_E164, first="P", last="One", domain="c.in"),
        lf.make_row(phone_e164=IN_MOBILE_E164, first="P", last="Two", domain="c.in"),
        lf.make_row(phone_e164=IN_MOBILE_E164, phone_ext="5", first="P", last="Three", domain="c.in"),
        lf.make_row(email="asha.rao@acme.in", **base),                                         # same name
    ]
    out = lf.dedupe_rows(rows)
    assert [(r["first"], r["last"]) for r in out] == [("Asha", "Rao"), ("L", "One"), ("P", "One"), ("P", "Three")]
    assert lf.dedupe_keys(rows[0])[0] == ("email", "asha@acme.in")


# ---------------------------------------------------------------- --only and CLI
def test_only_selects_sources_and_rejects_unknown(tmp_path, capsys):
    assert sources.parse_only(None) == ("onpage", "documents")
    assert sources.parse_only("tenders, registry") == ("tenders", "registry")
    with pytest.raises(ValueError):
        sources.parse_only("onpage,linkedin")
    args = lf.build_parser().parse_args(["--domains", "x", "--only", "onpage,documents", "--no-documents"])
    assert lf.phone_options(args, 0.0, None).sources == frozenset({"onpage"})
    args = lf.build_parser().parse_args(["--domains", "x", "--no-phones"])
    assert lf.phone_options(args, 0.0, None).sources == frozenset()
    d = tmp_path / "d.txt"
    d.write_text("acme.in\n")
    with pytest.raises(SystemExit):
        lf.main(["--domains", str(d), "--out", str(tmp_path / "o"), "--only", "serp"])
    with pytest.raises(SystemExit):
        lf.main(["--domains", str(d), "--out", str(tmp_path / "o"), "--carrier-sample", "500"])


def test_only_onpage_does_not_read_pdfs():
    h = lf.Harvest(domain="acme.in", phone_sources=frozenset({"onpage"}))
    page = lf.Fetched("https://acme.in/", 200, "text/html",
                      f"<a href='/profile.pdf'>Profile</a><p>Mr. Asha Rao {IN_MOBILE}</p>")
    lf.process_page(h, page, "https://acme.in")
    assert h.pdf_links == [] and len(h.phone_records) == 1
    h2 = lf.Harvest(domain="acme.in", phone_sources=frozenset({"documents"}))
    lf.process_page(h2, page, "https://acme.in")
    assert h2.pdf_links == ["https://acme.in/profile.pdf"] and h2.phone_records == []


# ---------------------------------------------------------------- offline pipeline (acceptance)
class FakeHttp:
    def __init__(self, pages, docs=None):
        self.pages, self.docs = pages, docs or {}
        self.requested, self.robots_cache = [], {}

    def remaining(self, _d):
        return 100

    def set_crawl_delay(self, *_a):
        pass

    def get(self, domain, url, rules=None):
        self.requested.append(url)
        if url not in self.pages:
            return lf.Fetched(url, 404, "text/html", "")
        return lf.Fetched(url, 200, "text/html" if not url.endswith(".txt") else "text/plain", self.pages[url])

    def get_document(self, domain, url, rules, convert, max_bytes):
        self.requested.append(url)
        return lf.Fetched(url, 200, "application/pdf", self.docs[url]) if url in self.docs else None


def run_site(pages, domain="acme.in", docs=None, opts=None):
    pages = {f"https://{domain}/robots.txt": "User-agent: *\nDisallow:\n", **pages}
    http = FakeHttp(pages, docs)
    return lf.process_domain(domain, http, dns_fn=lambda d: ([], ""), opts=opts), http


def test_acceptance_switchboard_only_gives_c_row_and_no_ab(capsys):
    routed, _ = run_site({"https://acme.in/contact": "<p>Reception: 022 2345 6789 ext. 101</p>"})
    tiers = [r["tier"] for r in routed["people.csv"] if r["tier"]]
    assert tiers == ["C"]
    assert [r["tier"] for r in routed["company.csv"]] == ["C"]
    assert routed["company.csv"][0]["phone_ext"] == "101"
    assert "6789" not in capsys.readouterr().err                   # logs hold counts, not numbers


def test_acceptance_in_mobile_in_same_node_is_tier_a():
    routed, _ = run_site({"https://acme.in/contact": f"<p>Contact person: Mr. Asha Rao, Mobile {IN_MOBILE}</p>"})
    (row,) = [r for r in routed["people.csv"] if r["tier"]]
    assert (row["first"], row["last"], row["tier"], row["binding"], row["line_type"]) == \
        ("Asha", "Rao", "A", "same_node", "mobile")
    assert row["phone_e164"] == IN_MOBILE_E164 and row["dnd_status"] == "" and row["status"] == "name_only"
    assert row["source_url"] == "https://acme.in/contact"


def test_acceptance_d_rows_land_in_unbound_only():
    routed, _ = run_site({"https://acme.com/contact": f"<p>Jane Doe, Owner: {US_NUMBER}</p><p>98111 22233</p>"},
                         domain="acme.com")
    assert all(r["tier"] in ("", "A", "B", "C") for r in routed["people.csv"])
    assert routed["company.csv"] == []
    assert {r["tier"] for r in routed["unbound.csv"]} == {"D"}
    assert any(r["phone_e164"] == "+12127365000" for r in routed["unbound.csv"])


def test_person_row_gets_phone_and_documents_are_read():
    pages = {"https://acme.in/team": "<div><h3>Asha Rao</h3><p>Chief Information Security Officer</p>"
                                     "<a href='/files/company-profile.pdf'>Profile</a></div>",
             "https://acme.in/": "<a href='/team'>Team</a>"}
    docs = {"https://acme.in/files/company-profile.pdf": f"Asha Rao, CISO. Mobile: {IN_MOBILE}"}
    routed, http = run_site(pages, docs=docs)
    assert "https://acme.in/files/company-profile.pdf" in http.requested
    (row,) = [r for r in routed["people.csv"] if r["first"] == "Asha"]
    assert row["tier"] == "B" and row["binding"] == "same_document" and row["phone_e164"] == IN_MOBILE_E164


def test_budget_is_checked_before_each_pdf():
    http = FakeHttp({}, {"https://acme.in/a.pdf": "x"})
    recs, n = documents.scan("acme.in", ["https://acme.in/a.pdf"], http, None, deadline=time.monotonic() - 1)
    assert (recs, n, http.requested) == ([], 0, [])
    assert documents.rank(["https://a.in/x.pdf", "https://a.in/brochure.pdf"], 1) == ["https://a.in/brochure.pdf"]


# ---------------------------------------------------------------- cache: second run is free
class FakeResponse:
    def __init__(self, status, body, ctype="text/html; charset=utf-8", location=None):
        self.status_code, self._body = status, body.encode()
        self.headers = {"Content-Type": ctype}
        if location:
            self.headers["Location"] = location
        self.is_redirect = location is not None
        self.encoding = "utf-8"

    def iter_content(self, _n):
        yield self._body

    def close(self):
        pass


class FakeSession:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, **_k):
        self.calls.append(url)
        if url in self.pages:
            return FakeResponse(*self.pages[url])
        return FakeResponse(404, "nope")


def test_second_run_makes_zero_http_requests_for_cached_urls(tmp_path, monkeypatch):
    monkeypatch.setattr(lf, "utc_now", lambda: "2026-12-29T00:00:00Z")     # rows carry the time they were found
    monkeypatch.setattr(lf.HostThrottle, "wait", lambda self, host: None)
    pages = {
        "https://acme.in/robots.txt": (200, "User-agent: *\nDisallow:\n", "text/plain"),
        "https://acme.in/": (301, "", "text/html", "https://acme.in/contact"),
        "https://acme.in/contact": (200, f"<p>Mr. Asha Rao {IN_MOBILE}</p>"),
    }

    def run():
        http = lf.HttpClient(12, url="https://example.org/", cache=DiskCache(tmp_path / "cache"))
        sess = FakeSession(pages)
        http._local.session = sess
        routed = lf.process_domain("acme.in", http, dns_fn=lambda d: ([], ""),
                                   opts=lf.PhoneOptions(sources=frozenset({"onpage"})))
        return http, sess, routed

    http1, sess1, routed1 = run()
    assert http1.network_requests == len(sess1.calls) > 0
    http2, sess2, routed2 = run()
    assert http2.network_requests == 0 and sess2.calls == []
    assert routed1 == routed2


# ---------------------------------------------------------------- other sources
def test_directory_listing_pns_is_forwarding_and_platform_number_dropped():
    html = """<script type="application/ld+json">[{"@type":"LocalBusiness","name":"Coldwire","telephone":"+91-8043836711"},
      {"@type":"Organization","name":"IndiaMART InterMESH","contactPoint":{"telephone":"+91-96-9696-9696"}}]</script>
      <script>window.__COMPANY_DATA__={"pnsNumber":"+91-8043836711"}</script>
      <p>Mr. Amrish Sharma (Director)</p><p>Call +91 98765 43210</p><p>Help: +91-96-9696-9696</p>"""
    recs = {r.phone.e164: r for r in directories.parse_listing(html, "https://www.indiamart.com/x/", "coldwire.in")}
    assert "+919696969696" not in recs
    assert recs["+918043836711"].phone.phone_type == "forwarding" and recs["+918043836711"].tier == "D"
    assert recs[IN_MOBILE_E164].binding == "same_document" and recs[IN_MOBILE_E164].tier == "B"
    assert directories.is_listing("https://www.indiamart.com/coldwire-technologies/")
    assert not directories.is_listing("https://dir.indiamart.com/search.mp?ss=cctv")


def test_tender_contact_block():
    text = ("Organisation Name: Public Works Department\nTender Inviting Authority\n"
            "Contact person: Shri Ramesh Gupta, Executive Engineer\nMobile: 98765 43210\n"
            "Email: ee-pwd[at]pwd[dot]gov[dot]in\nHelpdesk: someone@gmail.com 1800 233 7315")
    recs = {r.phone.e164: r for r in tenders.parse_tender_text(text, "t1.html")}
    r = recs[IN_MOBILE_E164]
    assert (r.first, r.last, r.binding, r.tier) == ("Ramesh", "Gupta", "same_document", "B")
    assert r.domain == "pwd.gov.in" and r.company == "Public Works Department"
    assert all(x.tier == "D" for k, x in recs.items() if k != IN_MOBILE_E164)


def test_registry_exact_org_match_only():
    data = {"results": [{"basic": {"organization_name": "FAMILY DENTAL CARE PC",
                                   "authorized_official_first_name": "ROBERT", "authorized_official_last_name": "SMITH",
                                   "authorized_official_title_or_position": "President",
                                   "authorized_official_telephone_number": "2127365000"},
                         "addresses": [{"telephone_number": "212-736-5001"}]}]}
    recs = registry.parse_nppes(data, "Family Dental Care", "fdc.com", "u")
    named = [r for r in recs if r.named]
    assert [(r.first, r.last, r.binding) for r in named] == [("Robert", "Smith", "same_document")]
    assert all(r.tier == "D" for r in recs)                        # US: unknown line type
    assert registry.parse_nppes(data, "Family Dental Studio", "x.com", "u") == []


def test_old_csv_headers_are_migrated(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    old = lf.FIELDS[:13]
    with open(out / "people.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, old)
        w.writeheader()
        w.writerow({**{k: "" for k in old}, "email": "a@b.com", "first": "A"})
    lf.Outputs(out).ensure()
    assert lf.csv_header(out / "people.csv") == lf.FIELDS
    assert lf.read_csv_rows(out / "people.csv")[0]["email"] == "a@b.com"
    assert lf.csv_header(out / "unbound.csv") == lf.FIELDS
