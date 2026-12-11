"""Phones on the company's own pages.

* tel: links
* JSON-LD telephone on Person (bound to that person) and Organization (company line)
* WhatsApp links (wa.me, api.whatsapp.com, whatsapp://) and chat widgets
  (elfsight, wati, interakt, whatsapp)
* numbers written in the page text

Binding comes from DOM proximity: the element holding the number, then up to two
ancestor levels, looking for a person's name.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urljoin

import phones
from phones import Name, Record, record_from_name

SOURCE = "onpage"
INLINE = frozenset({"a", "span", "strong", "b", "em", "i", "small", "font", "label", "u", "abbr",
                    "bdi", "sup", "sub", "mark", "code", "br", "img", "svg", "button"})
STOP_AT = frozenset({"body", "html", "[document]"})
MAX_BLOCK_CHARS = 600          # bigger than this is a page section, not one contact's block
WIDGET_PHONE_RE = re.compile(r"""["']?(?:phone|phoneNumber|phone_number|number|whatsapp|mobile)["']?\s*[:=]\s*["'](\+?[\d][\d\s().-]{7,18}\d)["']""", re.I)
_SKIP_ANCHOR = re.compile(r"^(?:tel:|whatsapp:)|wa\.me/|whatsapp\.com/send", re.I)


def _walk_ld(data, limit: int = 5000):
    stack, seen = [data], 0
    while stack and seen < limit:
        seen += 1
        o = stack.pop()
        if isinstance(o, list):
            stack.extend(o)
            continue
        if not isinstance(o, dict):
            continue
        t = o.get("@type")
        types = t if isinstance(t, list) else [t]
        if "telephone" in o:
            yield o, ("Person" if "Person" in types else "Org")
        stack.extend(v for v in o.values() if isinstance(v, (dict, list)))


def person_name(name: str, title=None) -> Name | None:
    toks = phones.name_tokens(name or "")
    if not toks:
        return None
    return Name(0, 0, toks, title=title.strip()[:60] if isinstance(title, str) else "", cue="jsonld")


def scan_scripts(soup, url: str, domain: str, company: str = "") -> list[Record]:
    """Run before scripts are stripped: JSON-LD telephones, WhatsApp URLs, widget configs."""
    recs: list[Record] = []
    regions = phones.regions_for(domain)
    for s in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except ValueError:
            continue
        for obj, kind in _walk_ld(data):
            tels = obj.get("telephone")
            for t in (tels if isinstance(tels, list) else [tels]):
                if not isinstance(t, str):
                    continue
                ph = phones.normalize(t, regions)
                if ph is None:
                    continue
                if kind == "Person" and isinstance(obj.get("name"), str):
                    n = person_name(obj["name"], obj.get("jobTitle"))
                    recs.append(record_from_name(SOURCE, url, domain, ph, "same_node" if n else "none", n, company))
                else:
                    recs.append(Record(SOURCE, url, domain, ph, "none", company=company))
    for s in soup.find_all("script"):
        if s.get("type") and "ld+json" in s.get("type", "").lower():
            continue
        text = s.string or s.get_text() or ""
        for m in phones.WA_URL_RE.finditer(text):
            num = phones.parse_whatsapp_url(m.group(0).rstrip("\\"))
            ph = phones.normalize(num, ("US",)) if num else None
            if ph:
                recs.append(Record(SOURCE, url, domain, ph, "none", company=company, whatsapp=True))
        if phones.WIDGET_HOST_RE.search(s.get("src") or "") or phones.WIDGET_HOST_RE.search(text[:20000]):
            for m in WIDGET_PHONE_RE.finditer(text):
                ph = phones.normalize(m.group(1), regions)
                if ph:   # widget number without a wa.me URL: not flagged as WhatsApp
                    recs.append(Record(SOURCE, url, domain, ph, "none", company=company))
    return recs


def _block_of(el):
    node = el
    while node is not None and node.name in INLINE and node.parent is not None:
        node = node.parent
    return node


def _locate(text: str, needle: str) -> int:
    needle = re.sub(r"\s+", " ", needle or "").strip()
    if needle:
        i = text.find(needle)
        if i >= 0:
            return i
        digits = re.sub(r"\D", "", needle)[-4:]
        if digits:
            m = re.search(r"\D*".join(digits), text)
            if m:
                return m.start()
    return len(text)


def bind_dom(el, needle: str, known=(), company: str = "") -> tuple[str, Name | None]:
    """(binding, name) for a number shown in `el`."""
    node = _block_of(el)
    levels = []
    if node is not None:
        levels.append((node, "same_node"))
        p = node.parent
        if p is not None:
            levels.append((p, "same_block"))
            if p.parent is not None:
                levels.append((p.parent, "same_block"))
    for anc, kind in levels:
        if anc is None or anc.name in STOP_AT:
            break
        text = re.sub(r"\s+", " ", anc.get_text(" ", strip=True))
        if len(text) > MAX_BLOCK_CHARS:
            break
        names = phones.find_names(text, known, company)
        if not names:
            continue
        pos = _locate(text, needle)
        end = pos + len(needle or "")
        n = phones.nearest_name(names, pos, end)
        if n is not None and len({x.full for x in names}) > 1 and _number_between(text, n, pos, end):
            # Several people here and another number sits between this name and ours (a
            # listing table, a row of contacts): the name belongs to that number. With one
            # person in the block, all of its numbers stay theirs.
            return "none", None
        if n is not None:
            return kind, n
    return "none", None


_DIGIT_RUN = re.compile(r"\+?\d[\d\s().\-/]{5,}\d")


def _number_between(text: str, n: Name, pos: int, end: int) -> bool:
    gap = text[n.end:pos] if n.end <= pos else text[end:n.start] if n.start >= end else ""
    return any(sum(ch.isdigit() for ch in m.group()) >= 7 for m in _DIGIT_RUN.finditer(gap))


def scan_dom(soup, url: str, domain: str, company: str = "", known=()) -> list[Record]:
    """Run after scripts/styles are stripped: tel: and WhatsApp links, numbers in text."""
    recs: list[Record] = []
    link_regions = phones.regions_for(domain)
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        low = href.lower()
        wa = False
        if low.startswith("tel:"):
            ph = phones.normalize(href, link_regions)
        else:
            num = phones.parse_whatsapp_url(urljoin(url, href)) if (
                low.startswith("whatsapp:") or "wa.me/" in low or "whatsapp.com/send" in low) else None
            ph = phones.normalize(num, ("US",)) if num else None
            wa = ph is not None
        if ph is None:
            continue
        binding, n = bind_dom(a, a.get_text(" ", strip=True), known, company)
        recs.append(record_from_name(SOURCE, url, domain, ph, binding, n, company, whatsapp=wa))

    text_regions = phones.page_regions(domain, soup.get_text(" ", strip=True))
    for node in soup.find_all(string=True):
        s = str(node)
        if sum(c.isdigit() for c in s) < 7 or node.parent is None:
            continue
        if any(p.name == "a" and _SKIP_ANCHOR.search(p.get("href", "") or "") for p in node.parents):
            continue                                        # already taken from the link itself
        for start, end, ph in phones.find_numbers(s, text_regions):
            binding, n = bind_dom(node.parent, s[start:end], known, company)
            recs.append(record_from_name(SOURCE, url, domain, ph, binding, n, company))
    return recs


def security_txt_records(contacts: list[str], url: str, domain: str, company: str = "") -> list[Record]:
    recs = []
    for c in contacts:
        if c.lower().startswith("tel:"):
            ph = phones.normalize(c, phones.regions_for(domain))
            if ph:
                recs.append(Record(SOURCE, url, domain, ph, "none", company=company))
    return recs
