"""Phones in public professional registries, scoped by vertical.

Only one registry is wired in: the US NPPES NPI Registry (healthcare providers), a
free public API with no key. An organisation's record names its "authorized official"
with a title and a telephone number; that number is bound to the official
(`same_document`). Practice location numbers are company lines (`none`).

US numbers stay line type "unknown" unless a carrier lookup ran, so these rows are
tier D (unbound.csv) unless --carrier-sample promotes them. Other registries (for
example state bar or licensing boards) are not implemented.
"""

from __future__ import annotations

import json
import re
from urllib.parse import quote

import phones
from phones import Name, Record

SOURCE = "registry"
INTERVAL_S = 2.0
NPPES_URL = "https://npiregistry.cms.hhs.gov/api/?version=2.1&enumeration_type=NPI-2&organization_name={q}&limit=20"
VERTICALS = {"healthcare": "nppes"}
_SUFFIX = re.compile(r"\b(?:the|inc|llc|pllc|pc|p\.c|pa|corp|corporation|co|company|ltd|lp|llp|group|dds|md)\b\.?", re.I)


def org_key(name: str) -> str:
    s = _SUFFIX.sub(" ", (name or "").lower().replace("&", " and "))
    return re.sub(r"[^a-z0-9]+", "", s)


def parse_nppes(data: dict, company: str, domain: str, url: str) -> list[Record]:
    """Records for results whose organisation name (or DBA name) matches `company` exactly
    after normalisation. No fuzzy matching: a near miss is a different business."""
    want = org_key(company)
    if not want or not isinstance(data, dict):
        return []
    recs: list[Record] = []
    for res in data.get("results") or []:
        basic = res.get("basic") or {}
        names = [basic.get("organization_name", "")] + [o.get("organization_name", "") for o in res.get("other_names") or []]
        if want not in {org_key(n) for n in names if n}:
            continue
        first = (basic.get("authorized_official_first_name") or "").strip()
        last = (basic.get("authorized_official_last_name") or "").strip()
        title = (basic.get("authorized_official_title_or_position") or "").strip()[:60]
        tel = basic.get("authorized_official_telephone_number") or ""
        ph = phones.normalize(tel, ("US",)) if tel else None
        toks = phones.name_tokens(f"{first.title()} {last.title()}") if first and last else None
        if ph and toks:
            recs.append(phones.record_from_name(SOURCE, url, domain, ph, "same_document",
                                                Name(0, 0, toks, title=title, cue="registry"), company))
        for addr in res.get("addresses") or []:
            ph = phones.normalize(addr.get("telephone_number") or "", ("US",))
            if ph:
                recs.append(Record(SOURCE, url, domain, ph, "none", company=company))
    return recs


def nppes(company: str, domain: str, http) -> list[Record]:
    q = re.sub(r"\s+", " ", company or "").strip()
    if len(org_key(q)) < 4:
        return []
    url = NPPES_URL.format(q=quote(q))
    f = http.get_external(url, INTERVAL_S)
    if f is None or f.status != 200:
        return []
    try:
        data = json.loads(f.text)
    except ValueError:
        return []
    return parse_nppes(data, company, domain, url)


def scan(vertical: str, company: str, domain: str, http) -> list[Record]:
    if VERTICALS.get(vertical) == "nppes":
        return nppes(company, domain, http)
    return []
