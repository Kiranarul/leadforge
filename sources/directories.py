"""Phones on the company's own IndiaMART / TradeIndia listing.

Only listing pages the company's own website links to are read. There is no directory
search and no guessing of listing URLs. Both sites' terms forbid automated extraction;
this is mitigated (not cured) with 1 request every 4 seconds, robots.txt on every
request and a disk cache, and the module only runs when asked for with --only.

* IndiaMART "PNS" numbers are call-forwarding numbers owned by IndiaMART, not the
  seller's own line: they are typed "forwarding", which keeps them out of people.csv.
* Numbers that belong to the platform itself (its own JSON-LD Organization, its help
  line) are dropped.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import phones
from phones import Record

from . import documents

SOURCE = "directories"
INTERVAL_S = 4.0
MAX_LISTINGS_PER_DOMAIN = 2
HOSTS = ("indiamart.com", "tradeindia.com")
PLATFORM_RE = re.compile(r"indiamart|tradeindia", re.I)
PLATFORM_NUMBERS = frozenset({"+919696969696"})      # IndiaMART's own buyer help line
PNS_RE = re.compile(r"""["']?pns(?:Number|_number|No)["']?\s*:\s*["']([+\d][\d\s()+-]{6,20})["']""", re.I)


def is_listing(url: str) -> bool:
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not any(host == h or host.endswith("." + h) for h in HOSTS):
        return False
    path = p.path or "/"
    # A seller page, not search, categories or the platform's own pages.
    if re.search(r"search|/impcat/|/proddetail/|/isearch|/members?/|/login|/help", path, re.I):
        return False
    return path.strip("/") != ""


def listing_links(soup, page_url: str) -> list[str]:
    from urllib.parse import urljoin
    out = []
    for a in soup.find_all("a", href=True):
        u = urljoin(page_url, a["href"].strip()).split("#", 1)[0]
        if is_listing(u) and u not in out:
            out.append(u)
    return out


def _ld_numbers(soup) -> tuple[list[str], set[str]]:
    """(seller telephones, platform telephones) from JSON-LD."""
    seller, platform = [], set()
    for s in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except ValueError:
            continue
        stack = [data]
        while stack:
            o = stack.pop()
            if isinstance(o, list):
                stack.extend(o)
                continue
            if not isinstance(o, dict):
                continue
            tel = o.get("telephone")
            name = o.get("name") if isinstance(o.get("name"), str) else ""
            for t in (tel if isinstance(tel, list) else [tel]):
                if isinstance(t, str):
                    (platform.add(t) if PLATFORM_RE.search(name) else seller.append(t))
            stack.extend(v for v in o.values() if isinstance(v, (dict, list)))
    return seller, platform


def parse_listing(html: str, url: str, domain: str, company: str = "") -> list[Record]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    regions = ("IN",)
    seller, platform = _ld_numbers(soup)
    pns = set()
    for s in soup.find_all("script"):
        for m in PNS_RE.finditer(s.string or s.get_text() or ""):
            ph = phones.normalize(m.group(1), regions)
            if ph:
                pns.add(ph.e164)
    blocked = set(PLATFORM_NUMBERS)
    for t in platform:
        ph = phones.normalize(t, regions)
        if ph:
            blocked.add(ph.e164)
    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    recs = documents.records_from_text(text, url, domain, company, regions=regions, source=SOURCE)
    seen = {r.phone.e164 for r in recs}
    for t in seller:     # JSON-LD number not printed in the text: no position, so no binding
        ph = phones.normalize(t, regions)
        if ph is None or ph.e164 in seen:
            continue
        seen.add(ph.e164)
        recs.append(Record(SOURCE, url, domain, ph, "none", company=company))
    out = []
    for r in recs:
        if r.phone.e164 in blocked:
            continue
        if r.phone.e164 in pns:
            r.phone.phone_type = "forwarding"
            r.phone.line_type, r.phone.line_type_confidence = phones.UNKNOWN, ""
        out.append(r)
    return out


def scan(domain: str, links: list[str], http, company: str = "", deadline: float | None = None) -> list[Record]:
    import time
    recs: list[Record] = []
    for url in links[:MAX_LISTINGS_PER_DOMAIN]:
        if deadline is not None and time.monotonic() > deadline:
            break
        f = http.get_external(url, INTERVAL_S)
        if f is None or f.status != 200 or "html" not in f.ctype:
            continue
        recs += parse_listing(f.text, f.url, domain, company)
    return recs
