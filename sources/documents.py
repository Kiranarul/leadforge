"""Phones in PDFs the company publishes on its own site (brochures, company profiles,
contact sheets, directories).

Binding is `same_document` when a person's name sits within 300 characters of the
number, otherwise `none`. Scanned PDFs (images with no text layer) are skipped:
there is no OCR.
"""

from __future__ import annotations

import io
import re
import time
from urllib.parse import urljoin, urlparse

import phones
from phones import Record, record_from_name

SOURCE = "documents"
MAX_PDF_BYTES = 20_000_000
MAX_PDF_PAGES = 50
MIN_TEXT_CHARS = 20            # less text than this: a scanned PDF, skipped
PRIORITY_RE = re.compile(r"brochure|profile|contact|directory|team|staff|people|about|catalog|company", re.I)
PDF_RE = re.compile(r"\.pdf$", re.I)


def pdf_links(soup, page_url: str, domain: str, host_ok) -> list[str]:
    """Same-site PDF links on a page."""
    out = []
    for a in soup.find_all("a", href=True):
        u = urljoin(page_url, a["href"].strip()).split("#", 1)[0]
        p = urlparse(u)
        if p.scheme in ("http", "https") and PDF_RE.search(p.path) and host_ok(p.hostname, domain):
            if u not in out:
                out.append(u)
    return out


def rank(links: list[str], limit: int) -> list[str]:
    """Likely contact documents first (brochure, profile, contact, directory, team)."""
    ordered = sorted(enumerate(links), key=lambda t: (0 if PRIORITY_RE.search(t[1]) else 1, t[0]))
    return [u for _, u in ordered][: max(0, limit)]


def pdf_text(body: bytes, max_pages: int = MAX_PDF_PAGES) -> str:
    """Text layer of a PDF ("" when it is not a PDF, is broken or is scanned)."""
    if not body or not body.lstrip()[:5].startswith(b"%PDF"):
        return ""
    try:
        import pdfplumber
    except ImportError:          # pragma: no cover
        return ""
    parts = []
    try:
        with pdfplumber.open(io.BytesIO(body)) as pdf:
            for page in pdf.pages[:max_pages]:
                parts.append(page.extract_text() or "")
    except Exception:            # malformed PDFs raise many different errors
        return ""
    text = "\n".join(parts)
    return text if len(text.strip()) >= MIN_TEXT_CHARS else ""


def records_from_text(text: str, url: str, domain: str, company: str = "", known=(),
                      regions: tuple | None = None, source: str = SOURCE,
                      window: int = phones.PDF_WINDOW) -> list[Record]:
    """Numbers in a document; a name within `window` characters gives same_document."""
    text = re.sub(r"[ \t\r\f\v]+", " ", text or "")
    regs = regions or phones.page_regions(domain, text)
    names = phones.find_names(text, known, company)
    recs = []
    for start, end, ph in phones.find_numbers(text, regs):
        n = phones.nearest_name(names, start, end, window=window)
        recs.append(record_from_name(source, url, domain, ph, "same_document" if n else "none", n, company))
    return recs


def scan(domain: str, links: list[str], http, rules, company: str = "", known=(), max_pdfs: int = 25,
         deadline: float | None = None, log=None) -> tuple[list[Record], int]:
    """Fetch up to max_pdfs PDFs (budget checked before each). Returns (records, pdfs read)."""
    recs: list[Record] = []
    read = 0
    for url in rank(links, max_pdfs):
        if deadline is not None and time.monotonic() > deadline:
            if log:
                log("budget reached before all PDFs were read")
            break
        f = http.get_document(domain, url, rules, convert=lambda body, _ctype: pdf_text(body),
                              max_bytes=MAX_PDF_BYTES)
        if f is None or f.status != 200 or not f.text:
            continue
        read += 1
        recs += records_from_text(f.text, f.url, domain, company, known)
    return recs, read
