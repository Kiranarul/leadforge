"""Company phone line on lead rows. No network: numbers are parsed offline by phonenumbers."""

import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import companyinfo  # noqa: E402
import leadforge as lf  # noqa: E402

pytest.importorskip("phonenumbers")


def site(domain, e164, ptype, url="https://x/contact", **kw):
    return lf.make_row(domain=domain, phone_e164=e164, phone_type=ptype, binding=kw.pop("binding", "none"),
                       source_url=url, tier="D", **kw)


def info(domain, phone):
    return {"domain": domain, "phone": phone}


def test_indian_landline_from_site_wins_and_keeps_plus91():
    picks = lf.pick_company_phones([site("acme.in", "+919845012345", "mobile"),
                                    site("acme.in", "+918022223333", "fixed_line", "https://x/")], [])
    p = picks["acme.in"]
    assert p["company_phone_e164"] == "+918022223333"
    assert p["company_phone"] == "+91 80 2222 3333"
    assert p["company_phone_type"] == "fixed_line"
    assert p["company_phone_source"] == "website: https://x/"


def test_indian_mobile_kept_when_it_is_the_only_number():
    p = lf.pick_company_phones([site("shop.in", "+919845012345", "mobile")], [])["shop.in"]
    assert p["company_phone_e164"] == "+919845012345" and p["company_phone_type"] == "mobile"


def test_in_domain_prefers_indian_mobile_over_foreign_apollo_number():
    p = lf.pick_company_phones([site("shop.in", "+919845012345", "mobile")],
                               [info("shop.in", "+12125550100")])["shop.in"]
    assert p["company_phone_e164"].startswith("+91")


def test_apollo_beats_a_site_mobile_in_the_same_country():
    p = lf.pick_company_phones([site("shop.in", "+919845012345", "mobile")],
                               [info("shop.in", "+918022223333")])["shop.in"]
    assert p["company_phone_source"] == "apollo" and p["company_phone_e164"] == "+918022223333"


def test_site_main_line_beats_apollo():
    p = lf.pick_company_phones([site("acme.com", "+12125550100", "fixed_line_or_mobile")],
                               [info("acme.com", "+14155550123")])["acme.com"]
    assert p["company_phone_e164"] == "+12125550100"
    assert p["company_phone_source"].startswith("website")


def test_com_domain_home_country_follows_apollo():
    # An Indian company on .com: Apollo's +91 number sets the home country, so the
    # Indian landline wins over a US number listed on the same site.
    p = lf.pick_company_phones([site("desi.com", "+12125550100", "fixed_line_or_mobile"),
                                site("desi.com", "+918022223333", "fixed_line", "https://x/about")],
                               [info("desi.com", "+919845012345")])["desi.com"]
    assert p["company_phone_e164"] == "+918022223333"


def test_contact_page_beats_other_pages_and_toll_free_kept():
    picks = lf.pick_company_phones([site("a.com", "+14155550123", "fixed_line_or_mobile", "https://a.com/blog/x"),
                                    site("a.com", "+12125550100", "fixed_line_or_mobile", "https://a.com/contact-us"),
                                    site("b.com", "+18005550199", "toll_free")], [])
    assert picks["a.com"]["company_phone_e164"] == "+12125550100"
    assert picks["b.com"]["company_phone_type"] == "toll_free"


def test_named_landline_and_odd_types_are_not_company_lines():
    picks = lf.pick_company_phones([site("a.com", "+12125550100", "fixed_line_or_mobile",
                                         binding="same_block", first="Jane", last="Doe"),
                                    site("b.com", "+12125550100", "premium_rate"),
                                    site("c.com", "not-a-number", "fixed_line")], [])
    assert picks == {}


def test_apollo_only_company_gets_its_number():
    p = lf.pick_company_phones([], [info("big.com", "+14155550123"), info("none.com", "")])
    assert set(p) == {"big.com"} and p["big.com"]["company_phone_source"] == "apollo"


def read(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_fill_writes_lead_rows_and_upgrades_old_headers(tmp_path):
    out = tmp_path / "out"
    o = lf.Outputs(out)
    o.ensure()
    # an older people.csv without the new columns
    old = lf.FIELDS[:lf.FIELDS.index("company_phone")]
    with open(out / "people.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, old, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        w.writerow(lf.make_row(email="j.doe@acme.in", first="Jane", last="Doe", domain="acme.in", status="valid"))
        w.writerow(lf.make_row(email="a.b@other.com", domain="other.com", status="unverified"))
    o.append("review.csv", [lf.make_row(first="Raj", last="Kumar", domain="ACME.in", status="name_only")])
    o.append("unbound.csv", [site("acme.in", "+918022223333", "fixed_line")])
    companyinfo.write_rows(lf, out / companyinfo.FILE, [{"domain": "big.com", "phone": "+14155550123"}])
    counts = lf.fill_company_phones(out)
    assert counts["people.csv"] == 1 and counts["review.csv"] == 1
    rows = read(out / "people.csv")
    assert list(rows[0]) == lf.FIELDS
    assert rows[0]["company_phone"] == "+91 80 2222 3333"
    assert rows[0]["phone"] == ""                         # the person's own phone stays empty
    assert rows[1]["company_phone"] == ""
    assert read(out / "review.csv")[0]["company_phone_e164"] == "+918022223333"
    assert lf.fill_company_phones(out)["people.csv"] == 1  # idempotent


def test_merge_fills_company_phones(tmp_path):
    out, art = tmp_path / "out", tmp_path / "art" / "out-001"
    a = lf.Outputs(art)
    a.append("people.csv", [lf.make_row(email="j.doe@acme.in", first="Jane", last="Doe", domain="acme.in",
                                        status="unverified")])
    a.append("unbound.csv", [site("acme.in", "+919845012345", "mobile")])
    counts = lf.merge_outputs(out, [art])
    assert counts["company_phone_rows"] == 1
    assert read(out / "people.csv")[0]["company_phone_e164"] == "+919845012345"
    assert read(out / "new-leads.csv")[0]["company_phone_e164"] == "+919845012345"


def test_sanitize_company_phone_columns():
    assert lf.sanitize_cell("company_phone", "=1+2") == ""
    assert lf.sanitize_cell("company_phone_e164", "+91 80") == ""
    assert lf.sanitize_cell("company_phone", "+91 80 2222 3333") == "+91 80 2222 3333"


def test_company_phones_flag(tmp_path, capsys):
    out = tmp_path / "out"
    lf.Outputs(out).ensure()
    assert lf.main(["--company-phones", "--out", str(out)]) == 0
