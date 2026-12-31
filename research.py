"""Work list and results of the outside research assistant.

  python research.py --out data/out --domains data/domains.txt --apply     merge waiting results
  python research.py --out data/out --published                            rewrite published.csv (after the email check)
  python research.py --out data/out --confirm                              tell the dashboard what was merged (after the push)
  python research.py --out data/out --queue                                refill the work list

Nothing the assistant hands in is trusted. Every email must be found on the page it names before it
counts as published, and every address still goes through the normal email check. A verified lead is
never changed or removed here. Logs show counts only, because the run log is public.

Results marked by=meta come from Meta AI through the Google Sheet. It is free but guesses more, so it takes a
stricter check: full name, job title and website must be on pages LeadForge can open itself. What is not
proven goes to the other assistant instead of into the leads.
"""

from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import os
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit

import requests

import enrich
import leadforge as lf
from enrich import STALE_RE, is_it
import register
from sources import documents

PUBLISHED = "published.csv"         # own address on a live page, at a company whose server cannot confirm it
PENDING_FILE = "research-handled.json"
NOTES_FILE = "research-notes.csv"
UA = "Mozilla/5.0 (compatible; LeadForge/1.0)"
MAX_PAGE, MAX_PDF = 3_000_000, 20_000_000
MARK = "via=research"
META = "; by=meta"                  # the free first pass, see STRICT below
RECHECK_DAYS = 120                  # a person the assistant found is not asked about again before this
# Register pages are empty without a browser and its copies refuse us. The number is looked up in the official register instead.
NPI_LINK = re.compile(r"^https?://(?:www\.)?(?:npiregistry\.cms\.hhs\.gov|opennpi\.com|npidb\.org|npiprofile\.com|npino\.com)/\S*?(?<!\d)(\d{10})(?!\d)", re.I)
# A page that tests its visitor instead of showing its content.
WALL = re.compile(r"pardon our interruption|checking your browser|just a moment|attention required|access denied|captcha|unusual traffic|request unsuccessful|"
                  r"(?:are you|verify(?:ing)? (?:that )?you are|you're) (?:a |not a )?(?:human|robot)|(?:enable|requires?|turn on) javascript", re.I)
CLOSED = re.compile(r"\b(closed|ceased|defunct|dissolved)\b", re.I)
NOT_A_NAME = re.compile(r"\b(hospitals?|department|surgeon|physician|director|officer|manager|non-executive|nominee|independent|committee)\b", re.I)   # a job title read as a name
FREE_MAIL = re.compile(r"@(gmail|googlemail|yahoo|ymail|hotmail|outlook|live|msn|aol|icloud|rediffmail|proton(mail)?|gmx)\.")
TITLES = re.compile(r"^(?:(?:dr|mr|mrs|ms|prof|col|capt|shri|smt|er|ca)\b\.?\s+)+", re.I)
CREDENTIAL = re.compile(r",.*$|\((?:[^)]*)\)|[\"“”].*?[\"“”]")


# ------------------------------------------------------------------ dashboard
class Dashboard:
    def __init__(self, url: str, token: str, session=None) -> None:
        parts = urlsplit(url or "")
        if parts.scheme != "https" or not parts.hostname or parts.path.strip("/") or parts.query or not token:
            raise ValueError("The dashboard address or its automation token is missing.")
        self.base, self.s = url.rstrip("/") + "/api/automation/research/", session or requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def call(self, name: str, body=None) -> dict:
        r = self.s.request("GET" if body is None else "POST", self.base + name, json=body, timeout=60, allow_redirects=False)
        if r.status_code != 200:
            raise RuntimeError(f"Dashboard research/{name} returned HTTP {r.status_code}")
        return r.json()


# ------------------------------------------------------------------ opening the pages
def _cf(h: str) -> str:
    k = int(h[:2], 16)
    return "".join(chr(int(h[i:i + 2], 16) ^ k) for i in range(2, len(h) - 1, 2))


def page_text(body: bytes) -> str:
    """Readable text of a page or PDF, with addresses that Cloudflare hides written out."""
    if body.lstrip()[:5].startswith(b"%PDF"):
        t = documents.pdf_text(body, 150)
        return t + "\n" + re.sub(r"\s+", "", t)          # addresses can be split over two lines
    t = unescape(unescape(body.decode("utf-8", "replace")))
    t += " " + " ".join(_cf(x) for x in re.findall(r'(?:data-cfemail="|email-protection#)([0-9a-f]{6,400})', t))
    return t + " " + re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))


def is_thin(body: bytes, text: str) -> bool:
    if body.lstrip()[:5].startswith(b"%PDF"):
        return len(text) < 1500
    html = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1\s*>", " ", body.decode("utf-8", "replace"))
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    seen = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()
    return bool(title and WALL.search(title[1])) or len(seen) < 300 or (len(seen) < 2000 and bool(WALL.search(body.decode("utf-8", "replace"))))


def _letters(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s)


def _plain(s: str) -> str:
    return lf.ascii_fold((s or "").replace("\u2019", "'").replace("\u2018", "'")).lower()


def name_on(state: str, text: str, last: str) -> bool | None:
    """Is this surname on the page? None = the page could not be read, so it proves nothing either way."""
    if state in ("gone", "blocked"):
        return False if state == "gone" else None
    name, page = _plain(last), _plain(text)
    hit = name in page or (len(_letters(name)) >= 5 and _letters(name) in _letters(page))
    return True if hit else None if state == "thin" else False


def email_on(state: str, text: str, email: str) -> bool | None:
    if state in ("gone", "blocked"):
        return False if state == "gone" else None
    page = text.lower()
    if email not in page:                                # jane.doe [at] acme [dot] com, or split over two lines
        page = re.sub(r"\s+", "", re.sub(r"\s*[\[({]\s*dot\s*[\])}]\s*", ".", re.sub(r"\s*[\[({]\s*at\s*[\])}]\s*", "@", page)))
    return True if email in page else None if state == "thin" else False


# ---- STRICT: what a page must show before a claim of the free first pass counts
SHORT = [(re.compile(a), b) for a, b in ((r"chief information security officer", "ciso"), (r"chief information officer", "cio"), (r"chief technology officer", "cto"),
         (r"chief executive officer", "ceo"), (r"chief operating officer", "coo"), (r"information technology", "infotech"), (r"vice president", "vp"))]
IT_WORD = re.compile(r"\bI\.?T\b\.?")              # the department, not the small word "it"
RANK = {"chief", "head", "director", "manager", "officer", "lead", "leader", "vp", "president", "associate", "assistant", "deputy", "executive", "avp", "svp", "evp", "gm"}
FILLER = {"of", "and", "the", "for", "in", "at", "to", "sr", "jr", "senior", "department", "dept", "group"}
GENERIC = {"the", "and", "for", "of", "hospital", "hospitals", "health", "healthcare", "medical", "medicine", "clinic", "clinics", "center", "centre", "centers", "care", "system", "systems", "services", "service",
           "group", "limited", "ltd", "pvt", "private", "inc", "llc", "corp", "corporation", "company", "co", "india", "international", "global", "industries", "industry", "technologies", "technology", "solutions",
           "manufacturing", "community", "county", "regional", "memorial", "general", "institute", "foundation", "trust", "laboratories", "labs", "pharma", "pharmaceuticals"}


def _words(s: str) -> str:
    s = re.sub(r"\s+", " ", _plain(IT_WORD.sub(" infotech ", s or "")))
    for rx, short in SHORT:
        s = rx.sub(short, s)
    return " " + re.sub(r"[^a-z0-9]+", " ", s).strip() + " "


def person_on(text: str, first: str, last: str, title: str) -> str:
    """'' when the page shows this person with this job, else what is missing: 'name' or 'title'."""
    page, l, f = _words(text), _words(last).strip(), (_words(first).split() or [""])[0]
    want = set(_words(title).split()) - FILLER
    field = want - RANK                                   # "Head of IT": "head" alone proves nothing
    missing = "name"
    for m in re.finditer(rf" {re.escape(l)} ", page) if l else ():
        near = page[max(0, m.start() - 60):m.end() + 60].split()
        if f and f not in near and f[0] not in near:
            continue
        missing = "title"
        around = set(page[max(0, m.start() - 260):m.end() + 260].split())
        if 2 * len(want & around) >= len(want) and 2 * len(field & around) >= len(field):
            return ""
    return missing


def site_fits(page: tuple[str, str], organisation: str) -> bool:
    """Does the home page belong to this organisation? Two thirds of the words that tell it apart must be there."""
    state, text = page
    every = [w for w in _words(organisation).split() if len(w) > 1]
    want = {w for w in every if w not in GENERIC and len(w) > 2} or set(every)
    if state in ("gone", "blocked") or not want:
        return False
    page_text, spaced = _letters(_plain(text)), _words(text)      # "Sri Ramakrishna" is often written as one word
    joined = "".join(dict.fromkeys(w for w in every if w in want))
    return (len(joined) > 5 and joined in page_text) or 3 * sum(f" {w} " in spaced or (len(w) > 4 and w in page_text) for w in want) >= 2 * len(want)


COMMON = GENERIC | {"super", "speciality", "specialty", "rehabilitation", "treatment", "university", "national", "american", "first", "city"}


def names_company(text: str, organisation: str, domain: str, link: str) -> bool:
    """Is this page about that company? An answer written into the wrong row of the Sheet must not reach another company."""
    if domain and same_company(domain, lf.normalize_domain(link) or ""):
        return True
    label, own = _letters(domain.split(".")[0]), [w for w in _words(organisation).split() if len(w) > 3 and w not in COMMON]
    return site_fits(("ok", text), organisation) or bool(own and f" {own[0]} " in _words(text)) or (len(label) > 3 and label in _letters(_plain(text)))


def _public(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith((".local", ".internal", ".localhost"))


def fetch(url: str, session=None) -> tuple[str, str]:
    """(state, text): ok | thin (opened, but hardly any content: a visitor test, a page built by scripts, a scan)
    | gone (404/410) | blocked (refused, slow or broken)."""
    s = session or requests.Session()
    npi = NPI_LINK.match(url)
    if npi:
        try:
            r = s.get(register.URL, params={"version": "2.1", "number": npi[1]}, timeout=(8, 25))
            found = r.json().get("results") if r.status_code == 200 else None
            return ("ok", json.dumps(found)) if found else ("blocked", "")
        except (requests.RequestException, ValueError, AttributeError):
            return "blocked", ""
    try:
        for _hop in range(6):
            if not re.match(r"https?://", url) or not _public(url):
                return "blocked", ""
            r = s.get(url, headers={"User-Agent": UA, "Accept": "text/html,application/pdf,*/*;q=0.8", "Accept-Language": "en"}, timeout=(8, 25), stream=True, allow_redirects=False)
            with r:
                if r.is_redirect and r.headers.get("Location"):
                    url = requests.compat.urljoin(url, r.headers["Location"])
                    continue
                if r.status_code in (404, 410):
                    return "gone", ""
                if r.status_code != 200:
                    return "blocked", ""
                limit = MAX_PDF if "pdf" in r.headers.get("Content-Type", "").lower() or urlsplit(url).path.lower().endswith(".pdf") else MAX_PAGE
                body = lf._read_limited(r, limit, 40)
                text = page_text(body)
                if len(text.strip()) <= 200:
                    return "blocked", ""
                return "thin" if is_thin(body, text) else "ok", text
    except (requests.RequestException, UnicodeError, ValueError):
        pass
    return "blocked", ""


def archive_copy(url: str) -> tuple[str, str, str]:
    """The newest copy in the public web archive (free), for a page that refuses our visit: (state, text, year)."""
    with requests.Session() as s:
        try:
            r = s.get("https://archive.org/wayback/available", params={"url": url}, headers={"User-Agent": UA}, timeout=(6, 15))
            stamp = str((((r.json().get("archived_snapshots") or {}).get("closest")) or {}).get("timestamp") or "") if r.status_code == 200 else ""
        except (requests.RequestException, ValueError, AttributeError):
            stamp = ""
        if not re.fullmatch(r"\d{14}", stamp):
            return "blocked", "", ""
        return *fetch(f"https://web.archive.org/web/{stamp}id_/{url}", s), stamp[:4]


# ------------------------------------------------------------------ names, addresses, formats
def split_person(name: str) -> tuple[str, str]:
    s = re.sub(r"\s+", " ", CREDENTIAL.sub("", TITLES.sub("", (name or "").strip()))).strip(" .-")
    if len(s) > 5 and s.isupper():                        # registers write NICHOLAS DESTEFANE
        s = s.title()
    t = s.split()
    while len(t) > 2 and lf.name_key(t[-1]) in lf._NAME_SUFFIX:
        t.pop()
    return (" ".join(t[:-1]), t[-1]) if len(t) > 1 else ("", s)


def mail_domain(email: str) -> str:
    return email.rpartition("@")[2].lower()


def same_company(site: str, mail: str) -> bool:
    return mail == site or mail.endswith("." + site) or site.endswith("." + mail)


def recent(year: str, now_year: int) -> bool:
    y = page_year(year)
    return y is None or y >= now_year - 2                 # an undated page that is live today counts


def page_year(year: str) -> int | None:
    return max(map(int, re.findall(r"\b(20\d\d)\b", year or "")), default=None)


def format_of(first: str, last: str, local: str) -> str | None:
    """The naming format of one address; hyphens in names and a trailing number (johara1) are ignored."""
    plain = re.sub(r"\d+$", "", local.lower())
    for f in dict.fromkeys((first, re.split(r"[\s-]", first.strip())[0])):       # Lori-Ann Perrault writes lori_perrault
        for loc in dict.fromkeys((plain, plain.replace("-", ""))):
            key = lf.infer_pattern(f, last, loc)
            if key and key != "first-last" or (key and "-" not in first + last):
                return key
    return None


def learn(samples: list[tuple[str, str, str]]) -> tuple[str, str] | None:
    """(format, mail domain) when at least two named staff agree and nothing common contradicts them."""
    votes: Counter = Counter()
    for first, last, email in samples:
        key = format_of(first, last, email.split("@")[0]) if first and last else None
        votes[(key, mail_domain(email))] += 1
    known = [(k, n) for k, n in votes.most_common() if k[0]]
    if known and known[0][1] >= 2 and known[0][1] >= 0.6 * sum(votes.values()):
        return known[0][0]
    return None


# ------------------------------------------------------------------ merging
class Leads:
    """people / catchall / review as one set, so a person is never added twice."""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.files = {n: lf.read_csv_rows(out / n) for n in ("people.csv", "catchall.csv", "review.csv")}
        self.new: list[dict] = []
        self.by_email, self.by_name = {}, {}
        for rows in self.files.values():
            for r in rows:
                self._index(r)
        self.company = {}
        for rows in self.files.values():
            for r in rows:
                if r["domain"] and r["company"]:
                    self.company.setdefault(r["domain"].lower(), r["company"])

    def _index(self, r: dict) -> None:
        if r["email"]:
            self.by_email.setdefault(r["email"].lower(), r)
        if r["first"] and r["last"]:
            self.by_name.setdefault((lf.name_key(r["first"]), lf.name_key(r["last"]), r["domain"].lower()), r)

    def find(self, first: str, last: str, domain: str, email: str = "") -> dict | None:
        return self.by_email.get(email.lower()) if email and email.lower() in self.by_email else self.by_name.get((lf.name_key(first), lf.name_key(last), domain))

    def add(self, row: dict) -> None:
        self.files["people.csv"].append(row)
        self.new.append(row)
        self._index(row)

    def save(self) -> None:
        rows = self.files["people.csv"] + self.files["catchall.csv"]
        # A corrected guess can turn out to be an address that is already here (Alexander / Alex Lutz): keep the proven row.
        proven = {r["email"].lower(): r for r in rows if r["email"] and (r["status"] == "valid" or "email=published" in r["source"])}
        kept = []
        for r in rows:
            best = proven.get(r["email"].lower())
            if best is not None and best is not r and "email=guessed" in r["source"]:
                for k in ("title", "linkedin", "phone", "phone_e164"):
                    best[k] = best[k] or r[k]
                continue
            kept.append(r)
        rows = kept
        self.files["people.csv"] = [r for r in rows if r["status"] != "catchall"]
        self.files["catchall.csv"] = [r for r in rows if r["status"] == "catchall"]
        for name, rows in self.files.items():
            lf.write_csv_atomic(self.out / name, sorted(lf.dedupe_rows(rows), key=lf.sort_key))
        if self.new:
            path = self.out / lf.NEW_FILE
            lf.write_csv_atomic(path, sorted(lf.dedupe_rows(lf.read_csv_rows(path) + self.new), key=lf.sort_key))


def write_published(out: Path) -> int:
    """Accept-all companies: named people whose own address is on a public page."""
    rows = [r for r in lf.read_csv_rows(out / "catchall.csv") if r["first"] and r["last"] and "email=published" in r["source"] and "; stale=closed" not in r["source"] and not lf.is_role(r["email"])]
    lf.write_csv_atomic(out / PUBLISHED, sorted(rows, key=lf.sort_key))
    return len(rows)


def apply(results: list[dict], out_dir, open_page=fetch, now=None, open_copy=archive_copy) -> tuple[list[dict], list[tuple[str, str]], Counter]:
    """Merge results. Returns (what to tell the dashboard, new (domain, name) pairs, counts)."""
    out, stamp = Path(out_dir), now or lf.utc_now()
    year = int(stamp[:4])
    leads, state = Leads(out), enrich.State(out / "enrich-state.json")
    counts: Counter = Counter()
    urls = {u for x in results for p in x["result"].get("people") or [] for u in (p.get("page_link"), p.get("email_page_link") if p.get("email") else "") if u}
    urls |= {x["result"]["website_link"] for x in results if x["result"].get("website_link")}
    home_of = lambda v: f"https://{lf.normalize_domain(v or '')}/"
    homes = {home_of(v) for x in results if x["result"].get("by") == "meta" for v in [x["result"].get("website"), *((p.get("website") for p in x["result"].get("people") or []) if x["type"] == "find_companies" else ())]
             if lf.normalize_domain(v or "")}
    urls |= homes
    with ThreadPoolExecutor(12) as ex:
        pages = dict(zip(sorted(urls), ex.map(open_page, sorted(urls))))
        # Some websites answer only with "www." in front.
        shut = sorted(h for h in homes if pages[h][0] != "ok")
        for h, page in zip(shut, ex.map(open_page, [h.replace("https://", "https://www.", 1) for h in shut])):
            pages[h] = page if page[0] == "ok" else pages[h]
    # Strict claims on pages that refuse our visit: the public archive may hold a copy that proves them.
    claims = {p.get("page_link") for x in results if x["result"].get("by") == "meta" for p in x["result"].get("people") or []}
    shy = sorted(u for u in claims | homes if pages.get(u, ("ok",))[0] in ("blocked", "thin"))[:200]
    with ThreadPoolExecutor(5) as ex:
        copies = dict(zip(shy, ex.map(open_copy, shy)))

    def belongs(d: str, organisation: str, links: list[str]) -> bool:
        """The website is theirs: its home page says so, or a page of that same website that we could read."""
        own = [u for u in links if u and same_company(d, lf.normalize_domain(u) or "")]
        return any(site_fits(page, organisation) for page in (pages.get(home_of(d), ("blocked", "")), copies.get(home_of(d), ("blocked", ""))[:2], *(pages.get(u, ("blocked", "")) for u in own), *(copies[u][:2] for u in own if u in copies)))

    samples: dict[str, list] = defaultdict(list)
    handled, domains, notes = [], [], []
    for x in results:
        item, res = x["item"], x["result"]
        site = lf.normalize_domain(item.get("website") or "") or ""
        moved = lf.normalize_domain(res.get("website") or "") or ""
        done: Counter = Counter()
        strict = res.get("by") == "meta"
        mark = MARK + (META if strict else "")
        # Many US clinics are registered under a legal name nobody uses. The register also holds the name on the door.
        # A short one such as "AID" is left out, because it would fit almost any page.
        names = [n for n in (item.get("organisation"), *(n for n in item.get("also") or [] if len("".join(set(_words(n).split()) - GENERIC)) >= 6)) if n] or [""]
        shown = next((n for n in names if belongs(moved, n, [p.get("page_link") for p in res.get("people") or []])), "") if moved and moved != site and (strict or len(names) > 1) else ""
        if strict and moved and moved != site and not shown:
            moved = ""
            done["website_unproven"] += 1
        if moved and moved != site and (res.get("website_link") or x["type"] in ("find_website", "register_contact")):
            domains.append((moved, shown or names[0]))
            done["website"] += 1
        home = moved or site
        for p in (res.get("people") or [])[:25]:
            d = lf.normalize_domain(p.get("website") or "") if x["type"] == "find_companies" else home
            first, last = split_person(p["name"])
            if not d or not last or NOT_A_NAME.search(str((item.get("person") or {}).get("name") or "")):      # the question itself was wrong
                done["skipped"] += 1
                continue
            if strict and x["type"] == "find_companies" and not belongs(d, p.get("organisation") or "", [p["page_link"]]):
                done["website_unproven"] += 1
                continue
            if x["type"] == "find_companies":
                domains.append((d, p.get("organisation") or ""))
            page_state, text = pages.get(p["page_link"], ("blocked", ""))
            if name_on(page_state, text, last) is False:
                done["not_on_page"] += 1
                continue
            if strict:
                missing = person_on(text, first, last, p.get("title") or "") if page_state in ("ok", "thin") else "page"
                copy = copies.get(p["page_link"], ("blocked", "", ""))
                if missing and copy[0] in ("ok", "thin") and not person_on(copy[1], first, last, p.get("title") or ""):
                    missing, p["page_year"], text = "", p.get("page_year") or copy[2], copy[1]
                if missing:
                    done["unopened" if missing == "page" or page_state == "thin" else "title_not_on_page" if missing == "title" else "not_on_page"] += 1
                    continue
                wrote = (p.get("email") or "").lower()
                if not any(names_company(text, n, d, p["page_link"]) for n in ([p.get("organisation") or ""] if x["type"] == "find_companies" else names)) and not (wrote and same_company(d, mail_domain(wrote))):
                    done["company_not_on_page"] += 1
                    continue
                done["proven"] += 1
                done["successor"] += lf.name_key(p["name"]) != lf.name_key(str((item.get("person") or {}).get("name") or ""))
            email, how = (p.get("email") or "").lower(), ""
            if email and (lf.is_role(email) or FREE_MAIL.search(email)):
                email = ""
            if email:
                there = email_on(*pages.get(p.get("email_page_link") or p["page_link"], ("blocked", "")), email)
                if there is None and strict and (p.get("email_page_link") or p["page_link"]) in copies:
                    there = email_on(*copies[p.get("email_page_link") or p["page_link"]][:2], email)
                if there:
                    how = "published" if recent(p.get("email_page_year", ""), year) else "published-old"
                    samples[d].append((first, last, email))
                elif there is None and not strict:
                    how = "reported"                    # the page refuses our visit: the email check decides
                else:
                    email = ""
                    done["email_not_on_page"] += 1
            # Evidence from years ago: kept, marked, and checked last.
            stale = "" if recent(p.get("page_year", ""), year) or (email and p.get("email_page_year") and recent(p["email_page_year"], year)) else f"; stale={page_year(p['page_year'])}"
            old = leads.find(first, last, d, email) if first else leads.by_email.get(email)
            if old is not None and old["status"] == "valid":
                done["already_verified"] += 1
                if x["type"] == "check_person" and res.get("still_there") == "no" and lf.name_key(p["name"]) == lf.name_key(str((item.get("person") or {}).get("name") or "")):
                    done["look"] += 1
                continue
            if not first and not email:
                done["skipped"] += 1
                continue
            proof = f"{p.get('email_page_link') or p['page_link']}; email={how}; {mark}" if email else ""
            if old is None:
                company = p.get("organisation") if x["type"] == "find_companies" else leads.company.get(d) or shown or item.get("organisation")
                row = lf.make_row(email=email, first=first, last=last, title=p.get("title") or "", company=(company or lf.default_company(d))[:150], domain=d,
                                  status="unverified" if email else "name_only", confidence=0.95 if how == "published" else 0.7,
                                  source=(proof or f"{p['page_link']}; {mark}") + stale, source_url="", found_at=stamp)
                leads.add(row)
                done["added"] += 1
            else:
                if stale and p["page_link"] in old["source"] and not STALE_RE.search(old["source"]):
                    old["source"] += stale
                    done["marked"] += 1
                elif not stale and "; stale=2" in old["source"]:
                    old["source"] = re.sub(r"; stale=20\d\d", "", old["source"])
                if p.get("title") and p["title"] != old["title"] and not (stale and old["title"]):
                    old["title"] = p["title"][:200]
                    done["updated"] += 1
                if email and (email != old["email"].lower() or "email=published" not in old["source"]):
                    old.update(email=email, status="unverified", verified_at="", source=proof + stale)
                    leads.by_email[email] = old
                    done["email"] += 1
            if email:
                done["emails"] += 1
        # The person we asked about has left: an unverified lead is dropped, a verified one is only flagged.
        asked = item.get("person") or {}
        if x["type"] == "check_person" and res.get("still_there") == "no" and asked.get("name") and (done["successor"] or not strict):
            f, l = split_person(asked["name"])
            row = leads.find(f, l, site)
            if row is not None and row["status"] == "valid":
                done["look"] += 1
            elif row is not None:
                row.update(status="invalid", email="", verified_at=stamp, source=(row["source"] + "; left the company")[:600])
                done["left"] += 1
        # A closed organisation: nothing is deleted, its leads are marked, checked last and not sent on.
        if site and CLOSED.search(res.get("organisation_status") or ""):
            for r in (r for rows in leads.files.values() for r in rows if r["domain"].lower() == site and "; stale=closed" not in r["source"]):
                r["source"] = STALE_RE.sub("", r["source"]) + "; stale=closed"
                done["marked"] += 1
                done["look"] += r["status"] == "valid"
        if x["result"]["outcome"] == "needs_decision":
            done["look"] += 1
        extra = " ".join(filter(None, [res.get("conflicts"), res.get("notes"), res.get("organisation_status")]))
        if done["look"] or extra:
            notes.append({"date": stamp[:10], "company": item.get("organisation") or "", "website": site, "type": x["type"], "note": extra[:600], "look": "yes" if done["look"] else ""})
        verdict = ("look" if done["look"] else "added" if done["added"] or done["email"] or done["website"] else "updated" if done["updated"] or done["left"] or done["marked"]
                   else "nothing" if x["result"]["outcome"] in ("not_found", "deferred") else "known" if done["proven"] else "unproven" if done["unopened"] or done["title_not_on_page"] or done["company_not_on_page"] or done["website_unproven"] else "known" if done["already_verified"] else "refused" if done["not_on_page"] or done["email_not_on_page"] else "nothing")
        parts = [f"{done[k]} {t}" for k, t in (("added", "new contact(s)"), ("emails", "email(s) accepted for checking"), ("left", "left the company"), ("marked", "marked as old or closed"), ("website", "new website"),
                 ("not_on_page", "not found on the page"), ("unopened", "page(s) LeadForge could not open"), ("title_not_on_page", "job title(s) not on the page"), ("company_not_on_page", "page(s) that do not name the company"), ("website_unproven", "website(s) that do not show the organisation"), ("email_not_on_page", "email(s) not on the page"), ("already_verified", "already verified")) if done[k]]
        handled.append({"id": x["id"], "verdict": verdict, "note": ", ".join(parts)})
        counts.update(done)
        counts["results"] += 1

    counts["formats"] = teach(leads, state, samples)
    guess_missing(leads, state, {(lf.normalize_domain(x["item"].get("website") or "") or "") for x in results} | {d for d, _ in domains})
    leads.save()
    state.save()
    counts["published"] = write_published(out)
    if notes:
        path = out / NOTES_FILE
        fresh = not path.exists()
        have = set() if fresh else {(r["company"], r["type"], r["note"]) for r in lf_notes(path)}      # merged a second time: noted once
        notes = [n for n in notes if tuple(lf.sanitize_cell(k, n[k]) for k in ("company", "type", "note")) not in have]
        with open(path, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, ["date", "company", "website", "type", "note", "look"], lineterminator="\n")
            if fresh:
                w.writeheader()
            w.writerows([{k: lf.sanitize_cell(k, v) for k, v in n.items()} for n in notes])
    return handled, domains, counts


def lf_notes(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def teach(leads: Leads, state, samples: dict[str, list]) -> int:
    """Learn formats from published addresses and rewrite the guesses that are not settled yet."""
    changed = 0
    for rows in leads.files.values():                    # addresses published on the company's own site count too
        for r in rows:
            d = r["domain"].lower()
            if d in samples and r["first"] and r["last"] and r["email"] and ("email=published" in r["source"] or r["status"] == "valid"):
                s = (r["first"], r["last"], r["email"].lower())
                if s[2] not in {e for _, _, e in samples[d]}:
                    samples[d].append(s)
    for d, got in samples.items():
        found = learn(got)
        if not found:
            continue
        fmt, mail = found
        state.set_pattern(d, fmt, "research")
        if mail != d:
            state.data["patterns"][d]["mail_domain"] = mail
        for rows in leads.files.values():
            for r in rows:
                if r["domain"].lower() == d and r["status"] in ("unverified", "catchall") and enrich.regress_pattern(lf, r, fmt, mail):
                    changed += 1
    return changed


def guess_missing(leads: Leads, state, domains: set[str]) -> None:
    """A confirmed person without an address gets the best guess, for the email check to settle."""
    for r in leads.files["people.csv"]:
        d = r["domain"].lower()
        if d in domains and r["status"] == "name_only" and not r["email"] and MARK in r["source"] and r["first"] and r["last"]:
            learned = state.data["patterns"].get(d) or {}
            fmt, mail = learned.get("pattern"), learned.get("mail_domain") or d
            cands = lf.permutations(r["first"], r["last"], mail, fmt)
            if cands and cands[0] not in leads.by_email:
                r.update(email=cands[0], status="unverified", source=f"{r['source']}; email=guessed:{fmt or lf.pattern_order(mail)[0]}")
                leads._index(r)


def add_domains(path: Path, pairs: list[tuple[str, str]], done: set[str]) -> int:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    have = {lf.normalize_domain(x) for x in text.splitlines()} | done
    new = [d for d in dict.fromkeys(d for d, _ in pairs) if d and d not in have]
    if new:
        path.write_text(text.rstrip("\n") + f"\n\n# Research {lf.utc_now()[:10]}\n" + "\n".join(new) + "\n", encoding="utf-8")
    return len(new)


# ------------------------------------------------------------------ the work list
SIZE_ORDER = {"201-1000": 0, "51-200": 1, "1001+": 2, "11-50": 3, "": 4}
INDIA = ["Chennai", "Bengaluru", "Hyderabad", "Mumbai", "Pune", "Delhi NCR", "Ahmedabad", "Kolkata", "Coimbatore", "Kochi", "Jaipur", "Lucknow", "Indore", "Visakhapatnam", "Nagpur", "Vadodara"]
KINDS = ["private hospitals and hospital groups", "diagnostic laboratories and health technology companies", "manufacturers", "pharmaceutical and medical device companies", "banks, insurers and financial technology companies"]
US = {"New York": "New York", "Los Angeles": "California", "Chicago": "Illinois", "Houston": "Texas", "Phoenix": "Arizona", "Philadelphia": "Pennsylvania", "Dallas": "Texas", "Atlanta": "Georgia", "Boston": "Massachusetts",
      "Miami": "Florida", "Washington": "DC", "San Francisco": "California", "Seattle": "Washington", "Denver": "Colorado", "San Diego": "California", "Minneapolis": "Minnesota", "Tampa": "Florida", "Detroit": "Michigan",
      "St. Louis": "Missouri", "Baltimore": "Maryland", "Charlotte": "North Carolina", "San Antonio": "Texas", "Austin": "Texas", "Orlando": "Florida", "Portland": "Oregon", "Sacramento": "California", "Pittsburgh": "Pennsylvania",
      "Las Vegas": "Nevada", "Cincinnati": "Ohio", "Kansas City": "Missouri", "Columbus": "Ohio", "Cleveland": "Ohio", "Indianapolis": "Indiana", "Nashville": "Tennessee", "Milwaukee": "Wisconsin", "Raleigh": "North Carolina",
      "Salt Lake City": "Utah", "Jacksonville": "Florida", "Memphis": "Tennessee", "Louisville": "Kentucky"}
US_KINDS = ["hospitals and health systems", "medical groups, clinics and surgery centers with several locations", "diagnostic laboratories, imaging centers and health technology companies"]
US_CARE = "senior care, home health and behavioral health providers"
US_MAKERS = ["manufacturers", "medical device and pharmaceutical manufacturers", "aerospace, automotive and electronics manufacturers"]
INDIA_MORE = ["automotive, engineering and electronics manufacturers", "specialty hospitals, clinic chains and diagnostic centers", "pharmaceutical, chemical and food manufacturers"]
PLACES = Path(__file__).with_name("places.csv")   # the next cities, largest first, suburbs left out; made from GeoNames (CC BY 4.0)
ROUND, OPEN_SEARCHES = 400, 120                   # a city that still brings new companies comes back after about this many other searches
OWN = ("infinitesol.com", "infinitesol.io")       # the seller itself is never a prospect
SHARE = {"check_person": 25, "find_person": 30, "find_email_style": 20, "register_contact": 15, "find_companies": 10}


def company_searches() -> list[tuple[str, dict]]:
    """Every search for new companies in a fixed order, so the list never needs anybody to fill it: out of four,
    two are US healthcare, one is US manufacturing and one is India. Large cities come first."""
    with open(PLACES, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    more = {c: [(f"{r['city']}, {r['state']}", f"{r['city']}, {r['state']}, {c}") for r in rows if r["country"] == c] for c in ("USA", "India")}
    us, india = [(c, f"{c}, {s}, USA") for c, s in US.items()], [(c, f"{c}, India") for c in INDIA]
    blocks = lambda kinds, places: [(k, p) for i in range(0, len(places), 20) for k in kinds for p in places[i:i + 20]]
    care = [(k, p) for k in (*US_KINDS[1:], US_CARE) for p in us] + blocks((*US_KINDS[:2], US_CARE), more["USA"])
    makers = [(k, p) for k in US_MAKERS for p in us] + [(US_MAKERS[0], p) for p in more["USA"]]
    indian = blocks(INDIA_MORE, india) + blocks((KINDS[0], KINDS[2]), more["India"]) + [(k, p) for k in KINDS for p in india]
    order = [(US_KINDS[0], p) for p in us]
    while care or makers or indian:
        for got in (care, care, makers, indian):
            if got:                                      # never the same city twice in one run: Meta AI mixed two such searches up
                near = {city for _, (city, _) in order[-11:]}
                order.append(got.pop(next((i for i, (_, (city, _)) in enumerate(got) if city not in near), 0)))
    return [(f"companies:{city}:{kind}".lower()[:200], {"search": f"{kind} with 50 or more staff in and around {place}", "city": city, "want": "up to 5 organisations"}) for kind, (city, place) in order]


LEADER = re.compile(r"\b(chair(man|person|woman)?|co-?founder|promoter|proprietor|medical director)\b", re.I)


def build_queue(out_dir, companies: list[dict], ignored_emails=(), ignored_domains=(), done_file=None, finished=frozenset(), rounds=None) -> list[dict]:
    out = Path(out_dir)
    people, catchall = lf.read_csv_rows(out / "people.csv"), lf.read_csv_rows(out / "catchall.csv")
    named = [r for r in people + catchall if r["first"] and r["last"] and "*" not in r["first"] + r["last"] and not NOT_A_NAME.search(f"{r['first']} {r['last']}")]
    info = {(c.get("domain") or "").lower(): c for c in companies}
    state = enrich.State(out / "enrich-state.json").data["patterns"]
    mails, blocked = set(ignored_emails), (*ignored_domains, *OWN)
    shut = {r["domain"].lower() for r in named if "; stale=closed" in r["source"]}
    skip = lambda d: d in shut or any(d == b or d.endswith("." + b) for b in blocked)
    # Someone the assistant found itself needs no second look for a while.
    since = (datetime.now(timezone.utc) - timedelta(days=RECHECK_DAYS)).strftime("%Y-%m-%d")
    just_found = lambda r: MARK in r["source"] and (r["found_at"] or since) >= since
    size = lambda d: (info.get(d) or {}).get("size") or ""
    valid = {r["domain"].lower() for r in people if r["status"] == "valid"}
    known = valid | set(state) | {r["domain"].lower() for r in named if "email=published" in r["source"]}
    org = lambda d: ((info.get(d) or {}).get("name") or next((r["company"] for r in named if r["domain"].lower() == d and r["company"]), "") or lf.default_company(d))[:120]
    rank = lambda d: (0 if d in valid else 1, SIZE_ORDER.get(size(d), 4), d)
    lists: dict[str, list] = {k: [] for k in SHARE}
    leaders: dict[str, dict] = defaultdict(dict)         # whom we have already, so nobody looks for the same person
    for r in named:
        place = register.role_rank(r["title"]) or (6 if LEADER.search(r["title"] or "") else 0)
        if place and r["status"] != "invalid" and "left the company" not in r["source"]:
            leaders[r["domain"].lower()].setdefault(lf.name_key(r["first"] + r["last"]), (place, f"{r['first']} {r['last']} ({r['title'][:60]})"))
    have = lambda d: [name for _, name in sorted(leaders[d].values())[:4]] if d in leaders else []

    it = [r for r in named if is_it(r["title"])]
    for r in sorted((r for r in it if r["status"] != "valid" and "left the company" not in r["source"] and "email=published" not in r["source"] and not just_found(r)), key=lambda r: rank(r["domain"].lower())):
        d = r["domain"].lower()
        if not skip(d) and r["email"].lower() not in mails:
            lists["check_person"].append((f"person:{d}:{lf.name_key(r['first'] + r['last'])}", {"organisation": org(d), "website": d, "person": {"name": f"{r['first']} {r['last']}", "title": r["title"][:120]}}))
    has_it = {r["domain"].lower() for r in it}
    done = {x.strip().lower() for x in (Path(done_file or out / "done.txt").read_text(encoding="utf-8").splitlines() if (out / "done.txt").exists() else []) if x.strip()}
    for d in sorted((done | {r["domain"].lower() for r in named}) - has_it, key=rank):
        if d and not skip(d) and size(d) != "1-10":
            lists["find_person"].append((f"find:{d}", {"organisation": org(d), "website": d, **({"have": have(d)} if have(d) else {})}))
    stuck = Counter(r["domain"].lower() for r in named if r["status"] in ("invalid", "name_only", "catchall"))
    for d, n in sorted(stuck.items(), key=lambda t: (-t[1], t[0])):
        if d not in known and not skip(d) and size(d) != "1-10":
            lists["find_email_style"].append((f"style:{d}", {"organisation": org(d), "website": d}))
    also = register.known_names(out)
    for r in register.read_rows(out / register.FILE):
        if register.wants_website(r):
            lists["register_contact"].append((f"npi:{r['npi']}", {"organisation": r["company"][:120], **({"also": also[r["npi"]]} if also.get(r["npi"]) else {}), "place": f"{r['city']}, {r['state']}",
                                                                   "person": {"name": f"{r['first']} {r['last']}", "title": r["title"][:120]}}))
    # A search keeps its place for good, so nothing is written again when the list moves on. A finished one rests; when
    # the dashboard says it still found new companies, it returns behind the next ROUND searches.
    waiting = sorted((i + ROUND * int((rounds or {}).get(key, 0)), key, payload) for i, (key, payload) in enumerate(company_searches()) if key not in finished)
    items = [{"key": key, "type": "find_companies", "priority": int(1000 * (n + 0.5) / SHARE["find_companies"]), "payload": payload} for n, key, payload in waiting[:OPEN_SEARCHES]]
    for kind, got in lists.items():                      # a fixed mix: each day holds some of every job type
        for i, (key, payload) in enumerate([x for x in got if x[0][:200] not in finished][:600]):
            items.append({"key": key, "type": kind, "priority": int(1000 * (i + 0.5) / SHARE[kind]), "payload": payload})
    return sorted(items, key=lambda x: x["priority"])


def push_queue(dash: Dashboard, items: list[dict]) -> int:
    for i in range(0, len(items), 200):                  # diff: the dashboard writes only what changed
        dash.call("queue", {"items": items[i:i + 200], "diff": True})
    # Open work that is not in this list any more is dropped; anything handed out stays.
    return dash.call("queue", {"items": [], "keep": [x["key"] for x in items]})["removed"] if items else 0


def push_known(dash: Dashboard, out: Path, domains_file: str | None, blocked=()) -> int:
    """Every company LeadForge already has or must not contact, so a search for new companies skips them."""
    names = {r["domain"].strip().lower() for f in ("people.csv", "catchall.csv", "review.csv") for r in lf.read_csv_rows(out / f)} | set(OWN) | set(blocked)
    for p in (out / lf.DONE_FILE, Path(domains_file) if domains_file else None):
        if p is not None and p.exists():
            names |= {lf.normalize_domain(x) or "" for x in p.read_text(encoding="utf-8").splitlines()}
    names = sorted(n for n in names if n)
    for i in range(0, len(names), 1500):
        dash.call("known", {"domains": names[i:i + 1500]})
    return len(names)


def ignored() -> tuple[set, set]:
    """Opt-outs and blocked companies from Postroom: they are never researched."""
    url, token = os.environ.get("POSTROOM_URL", "").rstrip("/"), os.environ.get("LEADFORGE_IMPORT_TOKEN", "")
    if not url or not token:
        return set(), set()
    import postroom_sync
    with requests.Session() as s:
        return postroom_sync.fetch_ignored(s, url, token)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--domains")
    for f in ("apply", "confirm", "queue", "published"):
        ap.add_argument(f"--{f}", action="store_true")
    a = ap.parse_args(argv)
    out = Path(a.out)
    if a.published:                                      # after the email check, which moves rows between the files
        print(f"Research: {write_published(out)} published address(es) at companies that accept every address.")
        return 0
    dash = Dashboard(os.environ.get("LEADFORGE_DASHBOARD_URL", ""), os.environ.get("FINDER_AUTOMATION_TOKEN", ""))
    pending = Path(os.environ.get("RUNNER_TEMP") or out) / PENDING_FILE
    if a.apply:
        results = dash.call("results")["results"]
        handled, pairs, c = apply(results, out) if results else ([], [], Counter())
        done = {x.strip().lower() for x in ((out / lf.DONE_FILE).read_text(encoding="utf-8").splitlines() if (out / lf.DONE_FILE).exists() else [])}
        added = add_domains(Path(a.domains), pairs, done) if a.domains and pairs else 0
        pending.write_text(json.dumps(handled), encoding="utf-8")
        print(f"Research: {c['results']} result(s), {c['added']} new contact(s), {c['emails']} email(s) accepted for checking, {c['formats']} guess(es) corrected, "
              f"{c['not_on_page'] + c['email_not_on_page'] + c['unopened'] + c['title_not_on_page'] + c['company_not_on_page'] + c['website_unproven']} claim(s) refused, {added} new website(s).")
    if a.confirm and pending.exists():
        handled = json.loads(pending.read_text(encoding="utf-8"))
        for i in range(0, len(handled), 400):            # the dashboard takes at most 500 at a time
            dash.call("handled", {"handled": handled[i:i + 400]})
        pending.unlink()
    if a.queue:
        stop = ignored()
        past = dash.call("finished")
        items = build_queue(out, dash.call("companies")["companies"], *stop, finished=set(past["keys"]), rounds=past.get("rounds"))
        removed = push_queue(dash, items)
        known = push_known(dash, out, a.domains, stop[1])
        print(f"Research: {len(items)} item(s) on the work list, {removed} no longer needed, {known} known companies.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, requests.RequestException) as e:
        print(f"Research step stopped: {type(e).__name__}" + (f": {e}" if not isinstance(e, requests.RequestException) else ""), file=sys.stderr)
        sys.exit(1)
