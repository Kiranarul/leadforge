"""Phones in public tender documents (GeM, CPPP and state portals).

There is no live portal search: CPPP puts its listings behind a CAPTCHA and session,
and GeM's bid list drops automated connections. Instead, pass --tenders PATH:

* a folder of tender files you saved (.html, .htm, .pdf, .txt), or
* a .txt file with one tender URL per line (fetched at 1 request every 5 seconds,
  robots.txt respected, cached).

The contact block of each tender gives names and numbers: a name within 300 characters
of a number is `same_document`. The domain comes from an email address near the
number; free webmail addresses do not count, and the organisation name is kept as the
company when no domain is found.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import phones
from phones import Record

from . import documents

SOURCE = "tenders"
INTERVAL_S = 5.0
FILE_TYPES = (".html", ".htm", ".pdf", ".txt")
WEBMAIL = frozenset("""gmail.com yahoo.com yahoo.co.in yahoo.in rediffmail.com hotmail.com outlook.com
live.com msn.com aol.com icloud.com protonmail.com proton.me zoho.com zohomail.in ymail.com""".split())
ORG_RE = re.compile(
    r"(?:organi[sz]ation(?:\s+name)?|department(?:\s+name)?|ministry|buyer\s+organi[sz]ation|office\s+name)"
    r"\s*[:\-–]\s*([^\n|]{3,120})", re.I)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\b")
# Government mail often hides the @ and dots: "name[at]nic[dot]in".
OBFUSCATED_RE = re.compile(r"\[\s*at\s*\]|\(\s*at\s*\)", re.I)


def _deobfuscate(text: str) -> str:
    text = OBFUSCATED_RE.sub("@", text)
    return re.sub(r"\[\s*dot\s*\]|\(\s*dot\s*\)", ".", text, flags=re.I)


def organisation(text: str) -> str:
    m = ORG_RE.search(text or "")
    return re.sub(r"\s+", " ", m.group(1)).strip(" ,;:-")[:100] if m else ""


def _domain_near(text: str, start: int, end: int, window: int) -> str:
    best, best_d = "", None
    for m in EMAIL_RE.finditer(text):
        d = m.group(1).lower().rstrip(".")
        if d in WEBMAIL:
            continue
        dist = start - m.end() if m.end() <= start else max(0, m.start() - end)
        if dist <= window and (best_d is None or dist < best_d):
            best, best_d = d, dist
    return best


def parse_tender_text(text: str, url: str, regions: tuple = ("IN",), window: int = phones.PDF_WINDOW) -> list[Record]:
    text = re.sub(r"[ \t\r\f\v]+", " ", _deobfuscate(text or ""))
    org = organisation(text)
    names = phones.find_names(text, (), org, by_line=True)
    recs = []
    for start, end, ph in phones.find_numbers(text, regions):
        n = phones.nearest_name(names, start, end, window=window)
        domain = _domain_near(text, start, end, window)
        recs.append(phones.record_from_name(SOURCE, url, domain, ph, "same_document" if n else "none", n, org))
    return recs


def _file_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return documents.pdf_text(path.read_bytes())
    raw = path.read_text(encoding="utf-8", errors="replace")
    if suffix in (".html", ".htm"):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript", "template", "svg"]):
            tag.decompose()
        return soup.get_text("\n", strip=True)
    return raw


def from_files(folder: str | Path, deadline: float | None = None) -> tuple[list[Record], int]:
    recs, n = [], 0
    for path in sorted(Path(folder).rglob("*")):
        if not path.is_file() or path.suffix.lower() not in FILE_TYPES:
            continue
        if deadline is not None and time.monotonic() > deadline:
            break
        n += 1
        recs += parse_tender_text(_file_text(path), path.name)
    return recs, n


def from_urls(list_file: str | Path, http, deadline: float | None = None) -> tuple[list[Record], int]:
    urls = [l.strip() for l in Path(list_file).read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.strip().startswith("#")]
    recs, n = [], 0
    for url in urls:
        if deadline is not None and time.monotonic() > deadline:
            break
        f = http.get_external(url, INTERVAL_S, convert=_convert)
        if f is None or f.status != 200 or not f.text:
            continue
        n += 1
        recs += parse_tender_text(f.text, f.url)
    return recs, n


def _convert(body: bytes, ctype: str) -> str:
    if "pdf" in ctype or body.lstrip()[:5].startswith(b"%PDF"):
        return documents.pdf_text(body)
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def load(path: str | Path, http, deadline: float | None = None) -> tuple[list[Record], int]:
    p = Path(path)
    if p.is_dir():
        return from_files(p, deadline)
    return from_urls(p, http, deadline)
