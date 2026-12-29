#!/usr/bin/env python3
"""LeadForge: harvest publicly published decision-maker contacts from company
websites and, when an SMTP path exists, verify the addresses.

Read README.md before running this. It covers the port-25 limitation, the
legal position and what the tool deliberately does not do.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import csv
import hashlib
import importlib.util
import json
import os
import random
import re
import secrets
import smtplib
import socket
import sys
import threading
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

try:  # Imported softly so --plan, --merge-from and --selftest work without them.
    import requests
except ImportError:  # pragma: no cover
    requests = None
try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apiverify  # noqa: E402  (email checks through a free verification API)
import collect  # noqa: E402  (the people pass shared by GetProspect and Lusha)
import companyinfo  # noqa: E402  (Apollo company details, free API)
import enrich  # noqa: E402  (takes this module as an argument; it never imports leadforge)
import freeapis  # noqa: E402  (GetProspect / Lusha API clients, driven by collect.run)
import phones  # noqa: E402
import sources  # noqa: E402
from cache import DiskCache  # noqa: E402
from carrier import CarrierLookup  # noqa: E402
from sources import directories, documents, onpage, registry, tenders  # noqa: E402

VERSION = "1.9.0"

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------
FIELDS = [
    "email", "first", "last", "title", "company", "domain", "linkedin", "phone",
    "status", "dmarc", "confidence", "source", "verified_at",
    # Phone columns (appended so older files and tools keep their column order).
    "phone_raw", "phone_e164", "phone_type", "phone_ext", "whatsapp", "binding", "tier",
    "line_type", "line_type_confidence", "dnd_status", "source_url",
    # The company's main line (from its own site or Apollo), filled on every lead row of the
    # domain. It is labelled as a company number and never counts as the person's phone.
    "company_phone", "company_phone_e164", "company_phone_type", "company_phone_source",
    "found_at",
]
COMPANY_PHONE_FIELDS = ("company_phone", "company_phone_e164", "company_phone_type", "company_phone_source")
STATUSES = frozenset(
    {"valid", "catchall", "greylist", "invalid", "name_only", "role", "unverified"}
)
# company.csv: tier C (switchboard with an extension). unbound.csv: tier D (no usable binding).
CSV_FILES = ("people.csv", "valid.csv", "catchall.csv", "review.csv", "company.csv", "unbound.csv")
DONE_FILE = "done.txt"
NEW_FILE = "new-leads.csv"          # rows added by the latest publish merge only
NEW_SOURCES = ("people.csv", "catchall.csv")

CONFIDENCE_THRESHOLD = 0.6
MAX_VERIFY_PER_DOMAIN = 25          # people per domain sent to SMTP; the rest stay unverified
DOMAIN_SMTP_CAP_S = 8 * 60          # hard cap on SMTP time for one domain
HTTP_INTERVAL_S = 2.0               # 1 request per 2 s per host
HTTP_MAX_CRAWL_DELAY_S = 20.0
HTTP_TIMEOUT = (5, 10)              # connect, read
HTTP_MAX_BYTES = 2_000_000
HTTP_MAX_SECONDS = 20
HTTP_GLOBAL_SLOTS = 8               # HTTP requests in flight at once, across all sites
DOC_MAX_SECONDS = 60
CACHE_DIR = ".leadforge-cache"
SMTP_TIMEOUT_S = 20
SMTP_CONNECT_GAP_S = 0.4
SMTP_CONNECT_JITTER_S = 0.3
SMTP_WORKERS = 3
SMTP_PER_MX = 2
VERIFY_DOMAIN_WORKERS = 4           # verify-only: domains checked at the same time
SMTP_RETRIES = 2
SMTP_RETRY_SLEEP_S = 60
SMTP_BREAKER = 5                    # consecutive connection failures before SMTP is switched off
SELFTEST_HOST = "gmail-smtp-in.l.google.com"

ROLE_LOCALPARTS = frozenset({
    # Required by the brief.
    "info", "it", "sales", "support", "admin", "hr", "careers", "press",
    # Conservative extras: shared mailboxes that never belong to one named person.
    "abuse", "accounts", "billing", "compliance", "contact", "contactus", "dpo",
    "enquiries", "enquiry", "grievance", "hello", "help", "helpdesk", "hostmaster",
    "investor", "investors", "jobs", "legal", "mail", "marketing", "media", "noc",
    "no-reply", "noreply", "office", "partners", "postmaster", "privacy",
    "recruitment", "security", "soc", "team", "webmaster",
})

TITLE_RE = re.compile(
    r"\b(?:ciso|cio|cto|vp|director|head of|manager|lead|architect|soc|devsecops|grc|"
    r"dpo|information security|infosec)\b",
    re.I,
)
SENIOR_RE = re.compile(r"\b(?:ciso|cio|cto|vp|vice president|director|head of|dpo|chief)\b", re.I)
TEAM_LINK_RE = re.compile(r"team|leadership|about|staff|people", re.I)
EMAIL_RE = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}(?![\w-])"
)
LINKEDIN_RE = re.compile(r"linkedin\.com/in/([A-Za-z0-9_%-]{2,100})", re.I)
HONORIFIC_RE = re.compile(r"^(?:dr|mr|mrs|ms|miss|prof|shri|smt|sri)\.?\s+", re.I)
LEADING_SEP_RE = re.compile(r"^[\s,|:;–—•·()-]+")
PHONE_OK_RE = re.compile(r"\+?[\d\s().-]{7,25}")
E164_RE = re.compile(r"\+[1-9]\d{6,14}")
SKIP_LINK_RE = re.compile(r"\.(?:pdf|jpe?g|png|gif|svg|webp|zip|docx?|xlsx?|pptx?|mp4|mp3)$", re.I)
SMTP_BLOCK_RE = re.compile(
    r"block|spam|policy|reputation|denied|listed|rbl|dnsbl|blacklist|not allowed|refused|"
    r"access denied|client host",
    re.I,
)
# "No such mailbox", said in so many words. Any other refusal can be about us, not about the address.
NO_MAILBOX_RE = re.compile(
    r"\b5\.1\.(?:0|1|2|10)\b|no such|unknown|n[o']t exist|invalid|not (?:a )?valid|not found|not (?:our|a) |"
    r"(?:mailbox|recipient|user|account|address)\b.{0,40}\b(?:unavailable|disabled|inactive|rejected|not)|no mailbox",
    re.I | re.S,
)
# The reply names a blocklist or our reputation: this internet address is the problem.
LISTED_RE = re.compile(r"spamhaus|barracudacentral|spamcop|sorbs|block ?list|black ?list|\b(?:rbl|dnsbl|xbl|sbl|pbl)\b|(?:poor|bad|low) reputation", re.I)
LISTED_LIMIT = 3                    # such replies in one run before only TRUSTED_MX is asked
# Mail systems that answer truthfully to an address on a blocklist (tested 2026-12-29 with known addresses).
TRUSTED_MX = (".google.com", ".googlemail.com", ".pphosted.com", ".ppe-hosted.com")
SEED_PATHS = ("/", "/contact", "/about", "/team", "/leadership", "/security")
DISALLOW_ALL = ("/",)
BLOCK_TAGS = [
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "li", "main", "nav", "ol", "p", "section", "table", "td", "th", "tr", "ul",
]

# Capitalised words that look like name tokens but are not names.
NAME_STOPWORDS = frozenset("""
about account address advisor advisory analyst and application architect audit board
bengaluru bangalore building business call careers center centre chief cloud co company
compliance consultant contact copyright corporate corporation customer cyber data defense
defence delhi department development digital director directors email engineer engineering
executive finance floor follow founder global governance group head home human inc india
information infrastructure intelligence join lead leadership learn legal limited linkedin llc
ltd management manager managing marketing media meet member members more mumbai network new
news office officer operations our partner people phone platform policy president privacy
private product products profile pvt read resources response risk road sales security senior
services solutions specialist staff street success suite support team technology the threat
twitter us vice view welcome with york
""".split())

PATTERNS = {
    "first.last": lambda f, l: f"{f}.{l}",
    "first": lambda f, l: f,
    "firstlast": lambda f, l: f"{f}{l}",
    "flast": lambda f, l: f"{f[0]}{l}",
    "f.last": lambda f, l: f"{f[0]}.{l}",
    "first_last": lambda f, l: f"{f}_{l}",
    "firstl": lambda f, l: f"{f}{l[0]}",
    "last.first": lambda f, l: f"{l}.{f}",
    # Formats Hunter reports that the list above missed; only used once learned for a domain.
    "first-last": lambda f, l: f"{f}-{l}",
    "lastf": lambda f, l: f"{l}{f[0]}",
    "last": lambda f, l: l,
}
ORDER_IN = ("first.last", "first", "firstlast", "flast", "f.last", "first_last")
# Most common proven formats first: of 98 companies with a proven address, 43 use first.last,
# 31 flast and 15 first; f.last was the main format at none.
ORDER_DEFAULT = ("first.last", "flast", "first", "f.last", "firstlast", "first_last")

RELATION_WEIGHT = {"same_line": 0.30, "next_line": 0.30, "prev_line": 0.15, "jsonld": 0.35}

# --------------------------------------------------------------------------
# Logging with secret redaction
# --------------------------------------------------------------------------
_REDACT: list[str] = []


def _add_redaction(value: str | None) -> None:
    if value and len(value) >= 3 and value not in _REDACT:
        _REDACT.append(value)
        _REDACT.sort(key=len, reverse=True)


def redact(text: str) -> str:
    for value in _REDACT:
        text = text.replace(value, "***")
    return text


_LOG_LOCK = threading.Lock()


def log(msg: str) -> None:
    line = redact(str(msg))
    with _LOG_LOCK:                     # domains run in parallel threads; keep lines whole
        print(line, file=sys.stderr, flush=True)


def dlabel(domain: str) -> str:
    """Domain as shown in logs. LEADFORGE_MASK_DOMAINS=1 hides the target list in public logs."""
    if os.environ.get("LEADFORGE_MASK_DOMAINS", "") == "1":
        return "d:" + hashlib.sha256(domain.encode()).hexdigest()[:10]
    return domain


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------
# Pure helpers: domains, robots.txt, security.txt
# --------------------------------------------------------------------------
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")


def normalize_domain(raw: str) -> str | None:
    """Turn a line from domains.txt into a bare lowercase domain, or None."""
    s = raw.split("#", 1)[0].strip().lower()
    if not s:
        return None
    s = re.sub(r"^[a-z][a-z0-9+.-]*://", "", s)
    s = s.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0].rstrip(".")
    if s.startswith("www."):
        s = s[4:]
    return s if _DOMAIN_RE.match(s) else None


def load_domains(path: str | Path) -> list[str]:
    seen: dict[str, None] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        d = normalize_domain(line)
        if d:
            seen.setdefault(d, None)
    return list(seen)


def plan_batches(domains: list[str], done: set[str], max_domains: int, batch_size: int) -> list[list[str]]:
    """Drop finished domains, cap the total, split into batches."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    todo = [d for d in domains if d not in done][: max(0, max_domains)]
    return [todo[i:i + batch_size] for i in range(0, len(todo), batch_size)]


def budget_exceeded(start: float, now: float, budget_minutes: int | None) -> bool:
    return bool(budget_minutes) and (now - start) >= budget_minutes * 60


def parse_robots_full(text: str, agents: tuple[str, ...] = ("*", "leadforge")) -> tuple[list[str], float | None]:
    """Return (disallow patterns, crawl-delay) for groups matching our agents.

    Groups for "*" and for "leadforge" are merged, which is stricter than
    picking one group.
    """
    wanted = {a.lower() for a in agents}
    rules: list[str] = []
    delay: float | None = None
    group: list[str] = []
    in_rules = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key, val = key.strip().lower(), val.strip()
        if key == "user-agent":
            if in_rules:
                group, in_rules = [], False
            group.append(val.lower())
            continue
        if key in ("disallow", "allow", "crawl-delay"):
            in_rules = True
            if not any(a in wanted for a in group):
                continue
            if key == "disallow" and val:
                rules.append(val)
            elif key == "crawl-delay":
                try:
                    d = float(val)
                    delay = d if delay is None else max(delay, d)
                except ValueError:
                    pass
    return rules, delay


def parse_robots(text: str) -> list[str]:
    return parse_robots_full(text)[0]


@lru_cache(maxsize=4096)
def _robots_regex(pattern: str) -> re.Pattern:
    anchored = pattern.endswith("$")
    core = pattern[:-1] if anchored else pattern
    rx = "".join(".*" if c == "*" else re.escape(c) for c in core)
    return re.compile(rx + ("$" if anchored else ""))


def robots_allows(rules, path: str) -> bool:
    if not path.startswith("/"):
        path = "/" + path
    return not any(_robots_regex(p).match(path) for p in rules)


def parse_security_txt(text: str) -> dict:
    """Parse an RFC 9116 security.txt, including PGP clear-signed files."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if any(l.startswith("-----BEGIN PGP SIGNED MESSAGE-----") for l in lines):
        body, state = [], 0
        for l in lines:
            if state == 0:
                if l.startswith("-----BEGIN PGP SIGNED MESSAGE-----"):
                    state = 1
            elif state == 1:
                if not l.strip():
                    state = 2
            elif l.startswith("-----BEGIN PGP SIGNATURE-----"):
                break
            else:
                body.append(l[2:] if l.startswith("- ") else l)
        lines = body
    fields: dict[str, list[str]] = {}
    for l in lines:
        l = l.strip()
        if not l or l.startswith("#") or ":" not in l:
            continue
        k, v = l.split(":", 1)
        k, v = k.strip().lower(), v.strip()
        if v:
            fields.setdefault(k, []).append(v)
    contacts = fields.get("contact", [])
    emails = []
    for c in contacts:
        cand = unquote(c[7:].split("?", 1)[0]).strip() if c.lower().startswith("mailto:") else c
        if EMAIL_RE.fullmatch(cand):
            emails.append(cand.lower())
    return {"contact": contacts, "hiring": fields.get("hiring", []), "emails": emails, "fields": fields}


def parse_dmarc(txt_records: list[str]) -> str:
    for t in txt_records:
        if t.strip().lower().startswith("v=dmarc1"):
            m = re.search(r"(?:^|;)\s*p\s*=\s*([a-z]+)", t, re.I)
            return f"p={m.group(1).lower()}" if m else "present"
    return "missing"


# --------------------------------------------------------------------------
# Pure helpers: emails, names, patterns, scoring
# --------------------------------------------------------------------------
def email_in_domain(email: str, domain: str) -> bool:
    d = email.rsplit("@", 1)[-1].lower()
    return d == domain or d.endswith("." + domain)


def extract_emails(text: str, domain: str) -> set[str]:
    out = set()
    for m in EMAIL_RE.finditer(text):
        e = m.group(0).strip(".").lower()
        local = e.split("@", 1)[0]
        if local.startswith(".") or local.endswith(".") or ".." in local:
            continue
        if email_in_domain(e, domain):
            out.add(e)
    return out


def is_role(value: str) -> bool:
    local = value.split("@", 1)[0].lower().split("+", 1)[0]
    return local in ROLE_LOCALPARTS


def is_m365(mx_hosts: list[str] | None) -> bool:
    return bool(mx_hosts) and mx_hosts[0].lower().rstrip(".").endswith(".mail.protection.outlook.com")


def ascii_fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii").lower()


def name_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", ascii_fold(s))


def is_indian_domain(domain: str) -> bool:
    return domain.lower().rstrip(".").endswith(".in")  # covers .co.in, .org.in, ...


def pattern_order(domain: str) -> tuple[str, ...]:
    return ORDER_IN if is_indian_domain(domain) else ORDER_DEFAULT


_NAME_SUFFIX = frozenset("jr sr ii iii iv md do phd msn bsn bs ba ms ma rn np dnp mba mph mha facs fache cpa esq".split())


def mail_names(first: str, last: str) -> tuple[str, str]:
    """First and last name as mail addresses use them: no middle initials, no Jr. or degrees."""
    f = (first or "").split()
    if len(f) > 1 and len(name_key(f[0])) > 1:
        f = f[:1] + [t for t in f[1:] if len(name_key(t)) > 1]
    l = (last or "").replace(",", " ").split()
    while len(l) > 1 and name_key(l[-1]) in _NAME_SUFFIX:
        l.pop()
    return name_key(" ".join(f)), name_key(" ".join(l))


def permutations(first: str, last: str, domain: str, learned: str | None = None, limit: int = 6) -> list[str]:
    """Candidate addresses for a person, best first, at most `limit` (max 6)."""
    f, l = mail_names(first, last)
    if not f or not l:
        return []
    order = list(pattern_order(domain))
    if learned in PATTERNS:
        order = [learned] + [p for p in order if p != learned]
    out: list[str] = []
    for key in order:
        local = PATTERNS[key](f, l)
        if not local or is_role(local):
            continue
        addr = f"{local}@{domain}"
        if addr not in out:
            out.append(addr)
        if len(out) >= min(limit, 6):
            break
    return out


def infer_pattern(first: str, last: str, local: str) -> str | None:
    """Which naming pattern produced `local` for this person, if any."""
    local = local.lower()
    f, l = mail_names(first, last)
    if not f or not l or is_role(local):
        return None
    for key, fn in PATTERNS.items():
        if fn(f, l) == local:
            return key
    return None


def is_name_token(tok: str) -> bool:
    t = tok.strip()
    if not 2 <= len(t) <= 20 or not t[0].isupper() or t.isupper():
        return False
    core = t.replace("-", "").replace("'", "").replace("’", "")
    if not core.isalpha():
        return False
    return t.lower() not in NAME_STOPWORDS and not TITLE_RE.fullmatch(t)


def split_name(line: str) -> tuple[list[str], str] | None:
    """If a line starts with a 2-3 token capitalised name, return (tokens, rest)."""
    s = HONORIFIC_RE.sub("", line.strip())
    tokens = s.split()
    for n in (3, 2):
        if len(tokens) < n:
            continue
        cand = tokens[:n]
        inner_ok = all(not t.endswith((",", ";", ":")) for t in cand[:-1])
        last = cand[-1].rstrip(",;:")
        cand = cand[:-1] + [last]
        if inner_ok and all(is_name_token(t) for t in cand) and not TITLE_RE.search(" ".join(cand)):
            rest = LEADING_SEP_RE.sub("", " ".join(tokens[n:])).strip()
            return cand, rest
    return None


def _is_title_line(s: str) -> bool:
    return bool(s) and len(s) <= 100 and bool(TITLE_RE.search(s)) and split_name(s) is None


def score_candidate(relation: str, title: str, on_team_page: bool = False,
                    has_linkedin: bool = False, has_email: bool = False) -> float:
    if not title or not TITLE_RE.search(title) or relation not in RELATION_WEIGHT:
        return 0.0
    s = 0.35 + RELATION_WEIGHT[relation]
    if SENIOR_RE.search(title):
        s += 0.15
    if on_team_page:
        s += 0.10
    if has_linkedin:
        s += 0.10
    if has_email:
        s += 0.10
    return round(min(s, 1.0), 2)


@dataclass
class Person:
    first: str
    last: str
    title: str
    relation: str
    source: str = ""
    tokens: tuple = ()
    on_team_page: bool = False
    linkedin: str = ""
    phone: str = ""
    email: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.first.lower(), self.last.lower())

    @property
    def full(self) -> str:
        return " ".join(self.tokens) if self.tokens else f"{self.first} {self.last}"

    @property
    def confidence(self) -> float:
        return score_candidate(self.relation, self.title, self.on_team_page,
                               bool(self.linkedin), bool(self.email))


def _clean_title(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip(" ,;:-|")[:100]


def extract_people(lines: list[str], on_team_page: bool = False, source: str = "") -> list[Person]:
    """Find name/title pairs in page text lines. A title must be adjacent."""
    found: list[Person] = []
    for i, line in enumerate(lines):
        if len(line) > 140:
            continue
        sp = split_name(line)
        if not sp:
            continue
        tokens, rest = sp
        if rest:
            if len(rest) > 100 or not TITLE_RE.search(rest):
                continue
            title, relation = rest, "same_line"
        else:
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            prv = lines[i - 1] if i > 0 else ""
            # A title above us that already sits under another bare name belongs to that name.
            prv_claimed = i > 1 and (split_name(lines[i - 2]) or (None, "x"))[1] == ""
            if _is_title_line(nxt):
                title, relation = nxt, "next_line"
            elif _is_title_line(prv) and not prv_claimed:
                title, relation = prv, "prev_line"
            else:
                continue
        found.append(Person(first=tokens[0], last=tokens[-1], title=_clean_title(title),
                            relation=relation, source=source, tokens=tuple(tokens),
                            on_team_page=on_team_page))
    return found


def person_from_jsonld(name: str, title: str, source: str, on_team_page: bool) -> Person | None:
    sp = split_name(name)
    if not sp or sp[1] or not TITLE_RE.search(title or ""):
        return None
    tokens = sp[0]
    return Person(first=tokens[0], last=tokens[-1], title=_clean_title(title), relation="jsonld",
                  source=source, tokens=tuple(tokens), on_team_page=on_team_page)


def slug_matches(slug: str, first: str, last: str) -> bool:
    parts = set(re.split(r"[-_%.]+", ascii_fold(unquote(slug))))
    return name_key(first) in parts and name_key(last) in parts


def clean_phone(raw: str) -> str:
    s = re.sub(r"[^\d+()\-.\s]", "", unquote(raw)).strip()
    digits = re.sub(r"\D", "", s)
    return re.sub(r"\s+", " ", s) if 7 <= len(digits) <= 15 else ""


def normalize_linkedin(url: str) -> str:
    m = LINKEDIN_RE.search(url)
    return f"https://www.linkedin.com/in/{m.group(1).lower()}" if m else ""


def sanitize_cell(name: str, value) -> str:
    """Flatten newlines and neutralise spreadsheet formula injection."""
    v = "" if value is None else str(value)
    v = v.replace("\r", " ").replace("\n", " ").strip()
    if name in ("phone", "company_phone"):
        return v if PHONE_OK_RE.fullmatch(v) else ""
    if name in ("phone_e164", "company_phone_e164"):
        return v if E164_RE.fullmatch(v) else ""
    if name == "phone_ext":
        return v if v.isdigit() else ""
    if v[:1] in ("=", "+", "-", "@", "\t"):
        v = "'" + v
    return v


def make_row(**kw) -> dict:
    row = {f: "" for f in FIELDS}
    row.update({k: v for k, v in kw.items() if k in row})
    if isinstance(row["confidence"], float):
        row["confidence"] = f"{row['confidence']:.2f}"
    return row


def dedupe_keys(r: dict) -> list[tuple]:
    """Identity keys in priority order: email, LinkedIn, phone (+extension), name+domain."""
    keys = []
    email = (r.get("email") or "").strip().lower()
    if email:
        keys.append(("email", email))
    li = (r.get("linkedin") or "").strip().lower()
    if li:
        keys.append(("linkedin", li))
    e164 = (r.get("phone_e164") or "").strip()
    if e164:
        keys.append(("phone", e164, (r.get("phone_ext") or "").strip()))
    first = (r.get("first") or "").strip().lower()
    last = (r.get("last") or "").strip().lower()
    if first and last:
        keys.append(("name", first, last, (r.get("domain") or "").strip().lower()))
    return keys


def dedupe_rows(rows: list[dict]) -> list[dict]:
    """Dedupe on email, then LinkedIn, then phone_e164 (+ext), then first+last+domain.
    Earlier rows win."""
    seen: set[tuple] = set()
    out = []
    for r in rows:
        keys = dedupe_keys(r)
        if any(k in seen for k in keys):
            continue
        seen.update(keys)
        out.append(r)
    return out


def sort_key(r: dict) -> tuple:
    return (r.get("domain", "").lower(), r.get("last", "").lower(), r.get("first", "").lower(),
            r.get("email", "").lower())


# --------------------------------------------------------------------------
# Proxy and catch-all cache
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ProxyConfig:
    host: str = field(repr=False)
    port: int = field(repr=False)
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)


def parse_proxy(raw: str | None) -> ProxyConfig | None:
    """Parse host:port or user:pass@host:port (optional socks5:// prefix)."""
    if not raw or not raw.strip():
        return None
    s = re.sub(r"^socks5h?://", "", raw.strip(), flags=re.I)
    user = pw = None
    if "@" in s:
        cred, s = s.rsplit("@", 1)
        if ":" not in cred:
            return None
        user, pw = cred.split(":", 1)
        if not user:
            return None
    host, sep, port = s.rpartition(":")
    host = host.strip("[]")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    return ProxyConfig(host, int(port), user or None, pw or None)


class CatchAllCache:
    """One catch-all probe per domain, even with concurrent callers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._values: dict[str, str] = {}

    def get(self, domain: str, probe) -> str:
        with self._lock:
            lk = self._locks.setdefault(domain, threading.Lock())
        with lk:
            if domain not in self._values:
                self._values[domain] = probe(domain)
            return self._values[domain]

    def peek(self, domain: str) -> str | None:
        return self._values.get(domain)


# --------------------------------------------------------------------------
# HTTP client with rate limits
# --------------------------------------------------------------------------
@dataclass
class Fetched:
    url: str
    status: int
    ctype: str
    text: str


class HostThrottle:
    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}
        self._custom: dict[str, float] = {}

    def set_interval(self, host: str, seconds: float) -> None:
        """Slow a host down. Intervals only ever grow (a 4 s directory pace is not undone
        by a shorter robots.txt Crawl-delay)."""
        with self._lock:
            self._custom[host] = max(self.interval, seconds, self._custom.get(host, 0.0))

    def wait(self, host: str) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next.get(host, 0.0))
            self._next[host] = slot + self._custom.get(host, self.interval)
        if slot > now:
            time.sleep(slot - now)


def contact_url() -> str:
    explicit = os.environ.get("LEADFORGE_CONTACT_URL", "").strip()
    if explicit:
        return explicit
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if repo:
        return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo}"
    return "https://github.com/"


def user_agents(url: str) -> list[str]:
    # Honest crawler identifiers only; never impersonate a browser.
    return [
        f"Mozilla/5.0 (compatible; LeadForge/{VERSION}; +{url})",
        f"LeadForge/{VERSION} (+{url}; polite crawler, honours robots.txt)",
        f"Mozilla/5.0 (X11; Linux x86_64; compatible; LeadForge/{VERSION}; +{url})",
    ]


def host_in_domain(host: str | None, domain: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host == domain or host.endswith("." + domain)


def origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def canon_url(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc.lower()}{p.path or '/'}"


class HttpClient:
    """Every request goes through here: disk cache first, then a global cap on requests in
    flight, per-host pacing, robots.txt and no automatic redirects."""

    def __init__(self, max_per_domain: int, url: str | None = None, cache: DiskCache | None = None) -> None:
        if requests is None:
            raise RuntimeError("requests is not installed: pip install -r requirements.txt")
        self._local = threading.local()     # one Session per thread: Sessions are not thread-safe
        self.max = max_per_domain
        self.counts: Counter = Counter()
        self.throttle = HostThrottle(HTTP_INTERVAL_S)
        self.uas = user_agents(url or contact_url())
        self.robots_cache: dict[str, tuple] = {}
        self.cache = cache
        self.network_requests = 0
        self._slots = threading.BoundedSemaphore(HTTP_GLOBAL_SLOTS)
        self._lock = threading.Lock()
        self._ext_robots: dict[str, list] = {}

    @property
    def session(self):
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
        return s

    def remaining(self, domain: str) -> int:
        return self.max - self.counts[domain]

    def set_crawl_delay(self, host: str, delay: float) -> None:
        self.throttle.set_interval(host, min(delay, HTTP_MAX_CRAWL_DELAY_S))

    def _one(self, url: str, kind: str, accept: str, max_bytes: int, max_seconds: float,
             convert=None) -> dict | None:
        """One hop: from the cache if present, else one network request (then cached)."""
        key = f"{kind}:{url}"
        if self.cache is not None:
            hit = self.cache.get(key)
            if hit is not None:
                return hit
        host = urlparse(url).hostname or ""
        self.throttle.wait(host)
        headers = {"User-Agent": random.choice(self.uas), "Accept": accept, "Accept-Language": "en"}
        with self._slots:
            with self._lock:
                self.network_requests += 1
            try:
                r = self.session.get(url, headers=headers, timeout=HTTP_TIMEOUT,
                                     stream=True, allow_redirects=False)
            except requests.RequestException:
                return None
            try:
                header = r.headers.get("Content-Type", "")
                ctype = header.split(";")[0].strip().lower()
                res = {"url": url, "status": r.status_code, "ctype": ctype, "text": "", "location": ""}
                if r.is_redirect and r.headers.get("Location"):
                    res["location"] = urljoin(url, r.headers["Location"])
                else:
                    size = r.headers.get("Content-Length", "")
                    if size.isdigit() and int(size) > max_bytes:
                        res["too_large"] = True
                    else:
                        body = _read_limited(r, max_bytes, max_seconds)
                        if convert is not None:
                            if len(body) >= max_bytes:
                                res["too_large"] = True      # a cut-off document is unreadable
                            elif 200 <= r.status_code < 300:
                                res["text"] = convert(body, ctype) or ""
                        else:
                            res["text"] = decode_body(body, r.encoding if "charset" in header.lower() else None)
            except requests.RequestException:
                return None
            finally:
                r.close()
        if self.cache is not None and res["status"] < 500:
            self.cache.put(key, res)
        return res

    def _follow(self, url: str, check, kind: str, accept: str, max_bytes: int, max_seconds: float,
                convert=None) -> Fetched | None:
        for _hop in range(4):
            if not check(url):
                return None
            res = self._one(url, kind, accept, max_bytes, max_seconds, convert)
            if res is None:
                return None
            if res.get("location"):
                url = res["location"]
                continue
            return Fetched(url=url, status=res["status"], ctype=res.get("ctype", ""), text=res.get("text", ""))
        return None

    def get(self, domain: str, url: str, rules=None) -> Fetched | None:
        """GET a page of the site: per-domain cap, per-host pacing, robots check on every hop.
        Cached hops still count against the cap, so a cached run behaves like the first one."""
        def check(u: str) -> bool:
            if self.counts[domain] >= self.max:
                return False
            p = urlparse(u)
            if p.scheme not in ("http", "https") or not host_in_domain(p.hostname, domain):
                return False
            if rules is not None and not robots_allows(rules, _path_of(p)):
                return False
            self.counts[domain] += 1
            return True
        return self._follow(url, check, "page", "text/html,text/plain;q=0.9,*/*;q=0.5",
                            HTTP_MAX_BYTES, HTTP_MAX_SECONDS)

    def get_document(self, domain: str, url: str, rules, convert, max_bytes: int) -> Fetched | None:
        """GET a document of the site (PDF). Not counted against the page cap: the caller caps
        documents per domain. `convert(body, ctype)` turns bytes into text; text is cached."""
        def check(u: str) -> bool:
            p = urlparse(u)
            return p.scheme in ("http", "https") and host_in_domain(p.hostname, domain) and \
                (rules is None or robots_allows(rules, _path_of(p)))
        return self._follow(url, check, "doc", "application/pdf,*/*;q=0.5", max_bytes, DOC_MAX_SECONDS, convert)

    def external_rules(self, origin: str) -> list:
        """robots.txt rules for a host outside the crawled site (directories, portals, APIs)."""
        if origin in self._ext_robots:
            return self._ext_robots[origin]
        res = self._one(origin + "/robots.txt", "page", "text/plain,*/*;q=0.5", HTTP_MAX_BYTES, HTTP_MAX_SECONDS)
        if res is None or res["status"] >= 500 or res["status"] in (401, 403) or res.get("location"):
            rules = list(DISALLOW_ALL)           # unreachable or forbidden: stay out
        elif 200 <= res["status"] < 300 and "html" not in res.get("ctype", ""):
            rules, delay = parse_robots_full(res.get("text", ""))
            if delay:
                self.set_crawl_delay(urlparse(origin).hostname, delay)
        else:
            rules = []
        self._ext_robots[origin] = rules
        return rules

    def get_external(self, url: str, interval: float, convert=None, max_bytes: int = HTTP_MAX_BYTES) -> Fetched | None:
        """GET from another site at `interval` seconds per host, robots.txt checked per hop."""
        def check(u: str) -> bool:
            p = urlparse(u)
            if p.scheme not in ("http", "https") or not p.hostname:
                return False
            self.throttle.set_interval(p.hostname, interval)
            return robots_allows(self.external_rules(f"{p.scheme}://{p.netloc}"), _path_of(p))
        accept = "text/html,application/json,application/pdf;q=0.9,*/*;q=0.5"
        return self._follow(url, check, "ext", accept, max_bytes, DOC_MAX_SECONDS if convert else HTTP_MAX_SECONDS,
                            convert)


def _path_of(p) -> str:
    return (p.path or "/") + (f"?{p.query}" if p.query else "")


def decode_body(body: bytes, declared: str | None) -> str:
    """Use the declared charset; otherwise UTF-8, falling back to cp1252."""
    if declared:
        try:
            return body.decode(declared, errors="replace")
        except LookupError:
            pass
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("cp1252", errors="replace")


def _read_limited(r, max_bytes: int = HTTP_MAX_BYTES, max_seconds: float = HTTP_MAX_SECONDS) -> bytes:
    chunks, size, started = [], 0, time.monotonic()
    for chunk in r.iter_content(16384):
        chunks.append(chunk)
        size += len(chunk)
        if size >= max_bytes or time.monotonic() - started > max_seconds:
            break
    return b"".join(chunks)


# --------------------------------------------------------------------------
# Harvest
# --------------------------------------------------------------------------
@dataclass
class Harvest:
    domain: str
    origin: str | None = None
    company: str = ""
    emails: dict = field(default_factory=dict)      # email -> source URL
    phone_records: list = field(default_factory=list)   # phones.Record from every source
    phone_sources: frozenset = frozenset()          # sources enabled for this run (empty = phones off)
    pdf_links: list = field(default_factory=list)   # same-site PDFs seen while crawling
    listing_links: list = field(default_factory=list)   # IndiaMART / TradeIndia pages the site links to
    people: dict = field(default_factory=dict)      # (first, last) -> Person
    linkedin: set = field(default_factory=set)
    security: dict = field(default_factory=dict)
    role_emails: set = field(default_factory=set)   # e.g. security.txt contacts: mailboxes, not people
    note: str = ""

    def add_email(self, email: str, source: str) -> None:
        e = email.strip().lower()
        if EMAIL_RE.fullmatch(e) and email_in_domain(e, self.domain):
            self.emails.setdefault(e, source)

    def add_person(self, p: Person) -> None:
        cur = self.people.get(p.key)
        if cur is None:
            self.people[p.key] = p
            return
        best, other = (p, cur) if p.confidence > cur.confidence else (cur, p)
        best.linkedin = best.linkedin or other.linkedin
        best.phone = best.phone or other.phone
        best.email = best.email or other.email
        self.people[p.key] = best


def load_robots(domain: str, http) -> tuple[str | None, tuple | list]:
    """Fetch robots.txt once per domain (in-process cache). Returns (origin, rules)."""
    if domain in http.robots_cache:
        return http.robots_cache[domain]
    result: tuple = (None, DISALLOW_ALL)
    for base in (f"https://{domain}", f"https://www.{domain}", f"http://{domain}"):
        if http.remaining(domain) <= 0:
            break
        f = http.get(domain, base + "/robots.txt", None)
        if f is None:
            continue
        origin = origin_of(f.url)
        if 200 <= f.status < 300:
            rules, delay = parse_robots_full(f.text) if "html" not in f.ctype else ([], None)
            if delay:
                http.set_crawl_delay(urlparse(origin).hostname, delay)
        elif f.status in (401, 403):
            rules = DISALLOW_ALL            # conservative: forbidden robots.txt = stay out
        elif 400 <= f.status < 500:
            rules = []                      # RFC 9309: unavailable robots.txt = allowed
        else:
            rules = DISALLOW_ALL            # 5xx or redirect loop = stay out
        result = (origin, rules)
        break
    http.robots_cache[domain] = result
    return result


def html_lines(soup) -> list[str]:
    for tag in list(soup.find_all(BLOCK_TAGS)):
        if tag.name == "br":
            tag.replace_with("\n")
        elif tag.parent is not None:
            tag.insert_before("\n")
            tag.insert_after("\n")
    lines = (re.sub(r"\s+", " ", l).strip() for l in soup.get_text().split("\n"))
    return [l for l in lines if l]


def jsonld_people(soup) -> list[tuple[str, str]]:
    out = []
    for s in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except ValueError:
            continue
        stack, visited = [data], 0
        while stack and visited < 5000:
            visited += 1
            o = stack.pop()
            if isinstance(o, list):
                stack.extend(o)
                continue
            if not isinstance(o, dict):
                continue
            t = o.get("@type")
            types = t if isinstance(t, list) else [t]
            if "Person" in types and isinstance(o.get("name"), str) and isinstance(o.get("jobTitle"), str):
                out.append((o["name"], o["jobTitle"]))
            stack.extend(v for v in o.values() if isinstance(v, (dict, list)))
    return out


def find_card(soup, person: Person, other_names: list[str]):
    """Smallest element around a person's name that holds only that person."""
    rx = re.compile(r"\b" + r"\s+".join(re.escape(t) for t in (person.tokens or (person.first, person.last))) + r"\b")
    node = soup.find(string=rx)
    if node is None or node.parent is None:
        return None
    el = node.parent
    while el.parent is not None and el.parent.name not in ("body", "html", "[document]"):
        text = el.parent.get_text(" ", strip=True)
        if len(text) > 400 or any(o in text for o in other_names):
            break
        el = el.parent
    return el


def process_page(h: Harvest, page: Fetched, origin: str) -> list[str]:
    """Extract contacts from one HTML page; return same-origin team-like links."""
    soup = BeautifulSoup(page.text, "html.parser")
    team_page = bool(TEAM_LINK_RE.search(urlparse(page.url).path))
    if not h.company:
        meta = soup.find("meta", attrs={"property": "og:site_name"}) or \
            soup.find("meta", attrs={"name": "application-name"})
        if meta and meta.get("content"):
            h.company = re.sub(r"\s+", " ", meta["content"]).strip()[:80]

    people = [p for p in (person_from_jsonld(n, t, page.url, team_page) for n, t in jsonld_people(soup)) if p]
    company = h.company or default_company(h.domain)
    if "onpage" in h.phone_sources:
        h.phone_records += onpage.scan_scripts(soup, page.url, h.domain, company)
    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    if "documents" in h.phone_sources:
        for u in documents.pdf_links(soup, page.url, h.domain, host_in_domain):
            if u not in h.pdf_links:
                h.pdf_links.append(u)
    if "directories" in h.phone_sources:
        for u in directories.listing_links(soup, page.url):
            if u not in h.listing_links:
                h.listing_links.append(u)

    links: list[str] = []
    origin_netloc = urlparse(origin).netloc.lower()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        low = href.lower()
        if low.startswith("mailto:"):
            for addr in unquote(href[7:].split("?", 1)[0]).split(","):
                h.add_email(addr, page.url)
        elif low.startswith("tel:"):
            continue                        # phones: onpage.scan_dom below
        else:
            absu = urljoin(page.url, href)
            p = urlparse(absu)
            if "linkedin.com" in (p.hostname or "") and "/in/" in p.path:
                li = normalize_linkedin(absu)
                if li:
                    h.linkedin.add(li)
            elif p.scheme in ("http", "https") and p.netloc.lower() == origin_netloc \
                    and not SKIP_LINK_RE.search(p.path) \
                    and (TEAM_LINK_RE.search(a.get_text(" ", strip=True)) or TEAM_LINK_RE.search(p.path)):
                links.append(canon_url(absu))

    lines = html_lines(soup)
    for e in extract_emails("\n".join(lines), h.domain):
        h.add_email(e, page.url)

    people += extract_people(lines, on_team_page=team_page, source=page.url)
    names = [p.full for p in people]
    if "onpage" in h.phone_sources:
        known = tuple(dict.fromkeys(names + [p.full for p in h.people.values()]))
        h.phone_records += onpage.scan_dom(soup, page.url, h.domain, company, known)
    for p in people[:60]:
        card = find_card(soup, p, [n for n in names if n != p.full])
        if card is None:
            continue
        for a in card.find_all("a", href=True):
            href, low = a["href"].strip(), a["href"].strip().lower()
            if low.startswith("mailto:"):
                addr = unquote(href[7:].split("?", 1)[0]).strip().lower()
                if EMAIL_RE.fullmatch(addr) and email_in_domain(addr, h.domain) and not is_role(addr):
                    p.email = p.email or addr
            elif "linkedin.com/in/" in low:
                p.linkedin = p.linkedin or normalize_linkedin(href)
        if not p.email:
            for e in extract_emails(card.get_text(" ", strip=True), h.domain):
                if not is_role(e):
                    p.email = e
                    break
    for p in people:
        if not p.linkedin:
            for li in sorted(h.linkedin):
                if slug_matches(li.rsplit("/", 1)[-1], p.first, p.last):
                    p.linkedin = li
                    break
        h.add_person(p)
    return links


@dataclass
class PhoneOptions:
    sources: frozenset = frozenset(sources.DEFAULT)   # empty = phone harvesting off
    max_pdfs: int = 25
    deadline: float | None = None                 # monotonic time; checked before each PDF
    carrier: CarrierLookup | None = None
    vertical: str = ""


def harvest_domain(domain: str, http, opts: PhoneOptions | None = None) -> Harvest:
    opts = opts or PhoneOptions()
    h = Harvest(domain=domain, phone_sources=frozenset(opts.sources))
    origin, rules = load_robots(domain, http)
    h.origin = origin
    if origin is None:
        h.note = "unreachable"
        return h
    if not robots_allows(rules, "/"):
        h.note = "robots.txt disallows the site root"

    sec = http.get(domain, origin + "/.well-known/security.txt", rules)
    if sec and sec.status == 200 and "html" not in sec.ctype:
        h.security = parse_security_txt(sec.text)
        for e in h.security["emails"]:
            h.add_email(e, sec.url)
            h.role_emails.add(e)
        if "onpage" in h.phone_sources:
            h.phone_records += onpage.security_txt_records(h.security["contact"], sec.url, domain)

    pgp = http.get(domain, origin + "/.well-known/openpgpkey/", rules)
    if pgp and pgp.status == 200:
        for e in extract_emails(pgp.text, domain):
            h.add_email(e, pgp.url)

    queue = [origin + p for p in SEED_PATHS]
    seen: set[str] = set()
    while queue and http.remaining(domain) > 0:
        url = queue.pop(0)
        key = canon_url(url)
        if key in seen:
            continue
        seen.add(key)
        page = http.get(domain, url, rules)
        if page is None or page.status != 200 or "html" not in page.ctype:
            continue
        seen.add(canon_url(page.url))
        for link in process_page(h, page, origin):
            if canon_url(link) not in seen and link not in queue:
                queue.append(link)
    harvest_phone_extras(h, http, rules, opts)
    return h


def harvest_phone_extras(h: Harvest, http, rules, opts: PhoneOptions) -> None:
    """Sources beyond the HTML pages: the site's PDFs, its directory listings, registries."""
    company = h.company or default_company(h.domain)
    known = tuple(p.full for p in h.people.values())
    if "documents" in h.phone_sources and h.pdf_links and opts.max_pdfs > 0 and hasattr(http, "get_document"):
        recs, n = documents.scan(h.domain, h.pdf_links, http, rules, company, known, opts.max_pdfs,
                                 opts.deadline, log=lambda m: log(f"[{dlabel(h.domain)}] {m}"))
        h.phone_records += recs
        if n:
            log(f"[{dlabel(h.domain)}] read {n} PDF(s)")
    if hasattr(http, "get_external"):
        if "directories" in h.phone_sources and h.listing_links:
            h.phone_records += directories.scan(h.domain, h.listing_links, http, company, opts.deadline)
        if "registry" in h.phone_sources and opts.vertical:
            h.phone_records += registry.scan(opts.vertical, company, h.domain, http)


# --------------------------------------------------------------------------
# DNS
# --------------------------------------------------------------------------
_RESOLVER = None
_RESOLVER_LOCK = threading.Lock()


def _resolver():
    """The system resolver minus nameservers that do not answer.

    A PC on a VPN or office network often lists a DNS server first that is unreachable from
    where it is now; every query then waits the full timeout (2 s) before the next server is
    tried, so two lookups per domain cost ~4 s. Each nameserver is probed once per run."""
    global _RESOLVER
    with _RESOLVER_LOCK:
        if _RESOLVER is not None:
            return _RESOLVER
        import dns.resolver
        res = dns.resolver.Resolver()
        res.timeout = 2.0
        res.lifetime = 6.0
        alive = []

        def answers(ns: str) -> bool:
            r = dns.resolver.Resolver(configure=False)
            r.nameservers = [ns]
            r.lifetime = 1.5
            try:
                r.resolve("example.com", "A")
                return True
            except dns.resolver.NXDOMAIN:
                return True
            except Exception:
                return False

        if len(res.nameservers) > 1:
            with cf.ThreadPoolExecutor(max_workers=len(res.nameservers)) as ex:
                alive = [ns for ns, ok in zip(res.nameservers, ex.map(answers, res.nameservers)) if ok]
            dropped = len(res.nameservers) - len(alive)
            if alive and dropped:
                res.nameservers = alive
                log(f"DNS: skipping {dropped} nameserver(s) that did not answer.")
        _RESOLVER = res
        return res


def dns_lookup(domain: str) -> tuple[list[str] | None, str]:
    """Return (MX hosts by preference or None if lookup failed, DMARC flag)."""
    try:
        import dns.exception
        import dns.resolver
    except ImportError:
        return None, ""
    res = _resolver()
    try:
        ans = res.resolve(domain, "MX")
        recs = sorted((r.preference, str(r.exchange).rstrip(".").lower()) for r in ans)
        mx: list[str] | None = [h for _, h in recs if h]       # null MX "." -> []
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        mx = []
    except Exception:
        mx = None
    try:
        ans = res.resolve("_dmarc." + domain, "TXT")
        dmarc = parse_dmarc([b"".join(r.strings).decode("utf-8", "replace") for r in ans])
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        dmarc = "missing"
    except Exception:
        dmarc = ""
    return mx, dmarc


# --------------------------------------------------------------------------
# SMTP verification (proxy or explicit --force-smtp only)
# --------------------------------------------------------------------------
class SmtpUnavailable(Exception):
    pass


class _ProxySMTP(smtplib.SMTP):
    def __init__(self, proxy: ProxyConfig, **kw) -> None:
        self._lf_proxy = proxy
        super().__init__(**kw)

    def _get_socket(self, host, port, timeout):
        import socks
        s = socks.socksocket()
        s.set_proxy(socks.SOCKS5, self._lf_proxy.host, self._lf_proxy.port, rdns=True,
                    username=self._lf_proxy.username, password=self._lf_proxy.password)
        s.settimeout(timeout)
        s.connect((host, port))
        return s


def classify_rcpt(code: int, message: str) -> str:
    if 200 <= code < 300:
        return "valid"
    if 400 <= code < 500:
        return "retry"
    if code >= 500 and not SMTP_BLOCK_RE.search(message or "") and NO_MAILBOX_RE.search(message or ""):
        return "invalid"
    return "blocked"


def mark_invalid(row: dict) -> None:
    """The address does not exist. It leaves the email column but stays readable in `source`."""
    if row.get("email"):
        row["source"] = f"{row.get('source') or ''}; tried={row['email']}".lstrip("; ")
    row.update(status="invalid", email="")


@dataclass
class Lead:
    row: dict
    target: str                     # "people" or "review"
    candidates: list = field(default_factory=list)
    verify: bool = False


class Verifier:
    def __init__(self, proxy: ProxyConfig | None, helo: str, mail_from: str = "", sleep=time.sleep) -> None:
        self.proxy = proxy
        self.helo = helo
        self.mail_from = mail_from
        self.sleep = sleep
        self.catchall = CatchAllCache()
        self._mx_lock = threading.Lock()
        self._mx_sems: dict[str, threading.BoundedSemaphore] = {}
        self._pace_lock = threading.Lock()
        self._last_connect = 0.0
        self._err_lock = threading.Lock()
        self._errors = 0
        self.disabled = False
        self._listed = 0
        self.accepting: set[str] = set()   # companies whose server accepted a made-up address in this run
        self.narrow = False             # True: this internet address is on a blocklist, ask TRUSTED_MX only

    def _heard(self, code: int, msg) -> str:
        """The server's words; counts the replies that say this internet address is listed."""
        text = msg.decode("utf-8", "replace") if isinstance(msg, bytes) else str(msg)
        if code >= 400 and LISTED_RE.search(text):
            with self._err_lock:
                self._listed += 1
                if self._listed >= LISTED_LIMIT and not self.narrow:
                    self.narrow = True
                    log("This internet address is on a spam blocklist. From here only Google and Proofpoint "
                        "mailboxes are checked now; the checking service takes the rest.")
        return text

    def _mx_sem(self, mx: str) -> threading.BoundedSemaphore:
        with self._mx_lock:
            return self._mx_sems.setdefault(mx, threading.BoundedSemaphore(SMTP_PER_MX))

    def _pace(self) -> None:
        with self._pace_lock:
            gap = SMTP_CONNECT_GAP_S + random.uniform(0, SMTP_CONNECT_JITTER_S)
            wait = self._last_connect + gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_connect = time.monotonic()

    def _record(self, ok: bool) -> None:
        with self._err_lock:
            if ok:
                self._errors = 0
                return
            self._errors += 1
            if self._errors >= SMTP_BREAKER and not self.disabled:
                self.disabled = True
                log("SMTP switched off for the rest of this run after repeated connection "
                    "failures (proxy down or blocked). Remaining rows stay unverified.")

    def session(self, mx: str, addrs: list[str]) -> list[tuple[str, str]]:
        """One SMTP session: EHLO, MAIL FROM, RCPT for each address until one is accepted."""
        with self._mx_sem(mx):
            self._pace()
            smtp = None
            try:
                if self.proxy:
                    smtp = _ProxySMTP(self.proxy, local_hostname=self.helo, timeout=SMTP_TIMEOUT_S)
                else:
                    smtp = smtplib.SMTP(local_hostname=self.helo, timeout=SMTP_TIMEOUT_S)
                code, msg = smtp.connect(mx, 25)
                if code != 220:
                    self._heard(code, msg)
                    return [(a, "retry" if 400 <= code < 500 else "blocked") for a in addrs]
                smtp.ehlo_or_helo_if_needed()
                code, msg = smtp.mail(self.mail_from)
                if code != 250:
                    self._heard(code, msg)
                    return [(a, "retry" if 400 <= code < 500 else "blocked") for a in addrs]
                out = []
                for a in addrs:
                    code, msg = smtp.rcpt(a)
                    o = classify_rcpt(code, self._heard(code, msg))
                    out.append((a, o))
                    if o in ("valid", "blocked"):
                        break
                return out
            except Exception as e:  # socket, proxy and SMTP errors; never echo details (may hold proxy info)
                raise SmtpUnavailable(type(e).__name__) from None
            finally:
                if smtp is not None:
                    try:
                        smtp.quit()
                    except Exception:
                        try:
                            smtp.close()
                        except Exception:
                            pass

    def probe(self, mx_hosts: list[str], addrs: list[str], deadline: float) -> tuple[str, str | None]:
        """RCPT probe with 2 retries after 60 s on 4xx. Returns (outcome, accepted address)."""
        if self.disabled or not addrs:
            return ("error", None)
        pending = list(addrs)
        for attempt in range(SMTP_RETRIES + 1):
            results = None
            for mx in mx_hosts[:2]:
                try:
                    results = self.session(mx, pending)
                    break
                except SmtpUnavailable:
                    continue
            if results is None:
                self._record(False)
                return ("error", None)
            self._record(True)
            retry = []
            for addr, outcome in results:
                if outcome == "valid":
                    return ("valid", addr)
                if outcome == "blocked":
                    return ("error", None)
                if outcome == "retry":
                    retry.append(addr)
            if not retry:
                return ("invalid", None)
            if attempt == SMTP_RETRIES or time.monotonic() + SMTP_RETRY_SLEEP_S > deadline:
                break
            self.sleep(SMTP_RETRY_SLEEP_S)
            pending = retry
        return ("greylist", None)

    def probe_catchall(self, domain: str, mx_hosts: list[str], deadline: float) -> str:
        addr = f"lf-{secrets.token_hex(8)}@{domain}"
        outcome, _ = self.probe(mx_hosts, [addr], deadline)
        return {"valid": "catchall", "invalid": "reject"}.get(outcome, outcome)

    def verify_domain(self, domain: str, mx: list[str] | None, leads: list[Lead], pool, deadline: float) -> str:
        """Verify leads in place. Returns skipped | for_service | catchall | greylist | error | probed."""
        if not leads:
            return "skipped"
        stamp = utc_now()

        def set_all(status: str) -> None:
            for l in leads:
                l.row["status"] = status
                l.row["verified_at"] = stamp

        if not mx or self.disabled:
            return "skipped"                         # no MX known or SMTP off: stays unverified
        if is_m365(mx) or self.narrow and not mx[0].lower().rstrip(".").endswith(TRUSTED_MX):
            return "for_service"                     # no reliable answer from here: stays unverified for the checking service
        verdict = self.catchall.get(domain, lambda d: self.probe_catchall(d, mx, deadline))
        if verdict == "catchall":
            self.accepting.add(domain)
            set_all("catchall")
            return "catchall"
        if verdict == "greylist":
            set_all("greylist")
            return "greylist"
        if verdict != "reject":
            return "error"                           # stays unverified
        futures = {pool.submit(self.probe, mx, l.candidates, deadline): l for l in leads}
        for fut in cf.as_completed(futures):
            lead = futures[fut]
            try:
                outcome, addr = fut.result()
            except Exception:
                outcome, addr = "error", None
            if outcome == "error":
                continue
            lead.row["verified_at"] = utc_now()
            if outcome == "valid":
                lead.row.update(status="valid", email=addr)
            elif outcome == "invalid":
                mark_invalid(lead.row)
            else:
                lead.row["status"] = "greylist"
        return "probed"


# --------------------------------------------------------------------------
# Leads and outputs
# --------------------------------------------------------------------------
def default_company(domain: str) -> str:
    return domain.split(".", 1)[0].replace("-", " ").title()


def phone_leads(assigned: phones.Assigned, used: set, dmarc: str = "", default_domain: str = "",
                default_company_name: str = "", found_at: str = "") -> list[Lead]:
    """Rows for phone records not already attached to a person row.
    people.csv: A/B (and C when the domain has no A/B); company.csv: every C; unbound.csv: every D."""
    leads: list[Lead] = []
    stamp = found_at or utc_now()

    def row_for(r: phones.Record, status: str) -> dict:
        return make_row(first=r.first, last=r.last, title=r.title,
                        company=r.company or default_company_name, domain=r.domain or default_domain,
                        status=status, dmarc=dmarc, confidence=phones.TIER_CONFIDENCE.get(r.tier, 0.3),
                        source=f"{r.source_url}; phone={r.source}", found_at=stamp, **phones.phone_fields(r))

    for r in assigned.people:
        if id(r) in used:
            continue
        leads.append(Lead(row_for(r, "name_only" if r.named else "role"), "people"))
    for r in assigned.company:
        leads.append(Lead(row_for(r, "name_only" if r.named else "role"), "company"))
    for r in assigned.unbound:
        leads.append(Lead(row_for(r, "name_only" if r.named else "role"), "unbound"))
    return leads


def assign_phones(h: Harvest, carrier: CarrierLookup | None = None) -> phones.Assigned:
    recs = phones.dedupe_records(h.phone_records)
    if carrier is not None:
        carrier.enrich(recs)
    return phones.assign(recs)


def build_leads(h: Harvest, dmarc: str, mx: list[str] | None,
                assigned: phones.Assigned | None = None) -> list[Lead]:
    stamp = utc_now()
    company = h.company or default_company(h.domain)
    people = sorted(h.people.values(), key=lambda p: (-p.confidence, p.last, p.first))
    leads: list[Lead] = []
    if assigned is None:
        assigned = assign_phones(h)
    # Best person-grade phone per name: A, then B, then C (C only reaches here when the
    # domain has no A or B; assign() already applied that rule).
    by_name: dict[tuple, phones.Record] = {}
    for r in assigned.people:
        if r.named:
            by_name.setdefault(r.name_key(), r)
    used: set[int] = set()

    personal: dict[str, str] = {}
    for email, src in sorted(h.emails.items()):
        if is_role(email) or email in h.role_emails:
            leads.append(Lead(make_row(email=email, company=company, domain=h.domain,
                                       status="role", dmarc=dmarc, confidence=1.0, source=src, found_at=stamp), "people"))
        else:
            personal[email] = src

    learned: Counter = Counter()
    for p in people:
        if p.email:
            pat = infer_pattern(p.first, p.last, p.email.split("@")[0])
            if pat:
                learned[pat] += 1
    claimed = {p.email for p in people if p.email}
    for email, src in list(personal.items()):
        if email in claimed:
            personal.pop(email)
            continue
        for p in people:
            pat = infer_pattern(p.first, p.last, email.split("@")[0])
            if pat:
                learned[pat] += 1
                if not p.email:
                    p.email = email
                personal.pop(email)
                break
    pattern = learned.most_common(1)[0][0] if learned else None

    for email, src in personal.items():
        leads.append(Lead(make_row(email=email, company=company, domain=h.domain, status="unverified",
                                   dmarc=dmarc, confidence=0.4, source=f"{src}; email=published, no name",
                                   found_at=stamp),
                          "review"))

    n_verify = 0
    for p in people:
        conf = p.confidence
        target = "people" if conf >= CONFIDENCE_THRESHOLD else "review"
        cands = [p.email] if p.email else permutations(p.first, p.last, h.domain, pattern)
        how = "published" if p.email else f"guessed:{pattern or pattern_order(h.domain)[0]}"
        row = make_row(first=p.first, last=p.last, title=p.title, company=company, domain=h.domain,
                       linkedin=p.linkedin, dmarc=dmarc, confidence=conf,
                       source=f"{p.source}; email={how}", found_at=stamp)
        rec = by_name.get((phones._key(p.first), phones._key(p.last)))
        if rec is not None:
            used.add(id(rec))
            row.update(phones.phone_fields(rec))
            if rec.tier in ("A", "B") and target == "review":
                target = "people"           # a personal mobile next to the name is strong evidence
            row["confidence"] = f"{max(conf, phones.TIER_CONFIDENCE.get(rec.tier, 0)):.2f}"
        verify = False
        if not cands or (mx == [] and not p.email):
            row["status"] = "name_only"
        else:
            row.update(email=cands[0], status="unverified")
            verify = target == "people" and n_verify < MAX_VERIFY_PER_DOMAIN
            n_verify += verify
        leads.append(Lead(row, target, cands, verify))
    leads += phone_leads(assigned, used, dmarc, h.domain, company, found_at=stamp)
    return leads


def route_leads(leads: list[Lead]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {name: [] for name in CSV_FILES}
    for l in leads:
        status = l.row["status"]
        if l.target in ("company", "unbound"):
            out[f"{l.target}.csv"].append(l.row)
        elif l.target == "review":
            out["review.csv"].append(l.row)
        elif status == "catchall":
            out["catchall.csv"].append(l.row)
        else:
            out["people.csv"].append(l.row)
            if status == "valid":
                out["valid.csv"].append(l.row)
    return out


class Outputs:
    """Append-only writers for the out/ directory."""

    def __init__(self, out_dir: str | Path) -> None:
        self.dir = Path(out_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    def ensure(self) -> None:
        for name in CSV_FILES:
            p = self.dir / name
            if not p.exists() or p.stat().st_size == 0:
                with open(p, "w", newline="", encoding="utf-8") as fh:
                    csv.DictWriter(fh, FIELDS, lineterminator="\n").writeheader()
            elif csv_header(p) != FIELDS:
                write_csv_atomic(p, read_csv_rows(p))     # older file: add the new columns
        (self.dir / DONE_FILE).touch(exist_ok=True)

    def append(self, name: str, rows: list[dict]) -> None:
        if not rows:
            return
        p = self.dir / name
        new = not p.exists() or p.stat().st_size == 0
        with open(p, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, FIELDS, extrasaction="ignore", lineterminator="\n")
            if new:
                w.writeheader()
            for r in rows:
                w.writerow({k: sanitize_cell(k, r.get(k, "")) for k in FIELDS})

    def read_done(self) -> set[str]:
        p = self.dir / DONE_FILE
        if not p.exists():
            return set()
        return {l.strip().lower() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()}

    def mark_done(self, domain: str) -> None:
        with open(self.dir / DONE_FILE, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(domain + "\n")


def csv_header(path: Path) -> list[str]:
    with open(path, newline="", encoding="utf-8") as fh:
        return next(csv.reader(fh), [])


def read_csv_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return [{k: (r.get(k) or "") for k in FIELDS} for r in csv.DictReader(fh)]


def write_csv_atomic(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, FIELDS, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: sanitize_cell(k, r.get(k, "")) for k in FIELDS})
    os.replace(tmp, path)


def merge_outputs(out_dir: str | Path, sources: list[Path]) -> dict[str, int]:
    """Publish merge: existing rows first (they win), then each source, deduped and sorted."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    counts = {}
    new_rows: list[dict] = []
    for name in CSV_FILES:
        existing = dedupe_rows(read_csv_rows(out / name))
        incoming = []
        for src in sources:
            incoming += read_csv_rows(src / name)
        merged = dedupe_rows(existing + incoming)      # existing rows come first, so they win
        if name in NEW_SOURCES:
            new_rows += merged[len(existing):]
        write_csv_atomic(out / name, sorted(merged, key=sort_key))
        counts[name] = len(merged)
    fresh = sorted(dedupe_rows(new_rows), key=sort_key)
    write_csv_atomic(out / NEW_FILE, fresh)
    counts[NEW_FILE] = len(fresh)
    done: set[str] = set()
    for d in [out] + list(sources):
        p = d / DONE_FILE
        if p.exists():
            done |= {l.strip().lower() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()}
    (out / DONE_FILE).write_text("".join(f"{d}\n" for d in sorted(done)), encoding="utf-8", newline="\n")
    counts[DONE_FILE] = len(done)
    counts["company_phone_rows"] = fill_company_phones(out)["people.csv"]
    return counts


# --------------------------------------------------------------------------
# Company phone: the main line of each company, on every lead row of its domain
# --------------------------------------------------------------------------
LEAD_FILES = ("people.csv", "valid.csv", "catchall.csv", "review.csv", NEW_FILE)
# Lower is better. Main lines first; a mobile is often the only number a small (Indian)
# company publishes, so it is kept, but behind landlines and toll-free numbers.
COMPANY_TYPE_RANK = {"fixed_line": 0, "fixed_line_or_mobile": 0, "toll_free": 1, "uan": 1,
                     "mobile": 2, "voip": 3, "unknown": 4}
COMPANY_SKIP_TYPES = frozenset({"premium_rate", "shared_cost", "voicemail", "forwarding", "pager",
                                "personal_number"})


def _calling_code(e164: str) -> str:
    try:
        return str(phones.pn.parse(e164, None).country_code)
    except Exception:
        return ""


def _region_code(region: str) -> str:
    try:
        return str(phones.pn.country_code_for_region(region) or "")
    except Exception:
        return ""


def _page_rank(url: str) -> int:
    """Contact page, then home page, then other pages, then documents."""
    path = urlparse(url or "").path.lower()
    if path.endswith(".pdf"):
        return 3
    if "contact" in path:
        return 0
    return 1 if path in ("", "/") else 2


def _phone_value(e164: str) -> phones.Phone | None:
    if not E164_RE.fullmatch(e164 or ""):
        return None
    try:
        return phones.normalize(e164, ("US",))
    except Exception:
        return None


def pick_company_phones(site_rows: list[dict], info_rows: list[dict]) -> dict[str, dict]:
    """One company line per domain, as the four company_phone columns.

    Site candidates are the company's own published numbers that are not bound to a person
    (unbound.csv rows, and the main number of company.csv switchboard rows). Numbers in the
    company's home country come first: the TLD decides for country domains such as .in,
    else Apollo's number, else the most common country among the site numbers. A site
    landline or toll-free number in the home country wins; else Apollo's number; else the
    best remaining site number (for example the mobile a small Indian company lists)."""
    by_domain: dict[str, list[tuple]] = {}
    for r in site_rows:
        domain = (r.get("domain") or "").strip().lower()
        ph = _phone_value((r.get("phone_e164") or "").strip())
        if not domain or ph is None:
            continue
        ptype = (r.get("phone_type") or ph.phone_type or "unknown").strip()
        if ptype in COMPANY_SKIP_TYPES:
            continue
        if (r.get("binding") or "none") != "none" and r.get("first") and r.get("last") and not r.get("phone_ext"):
            continue                                   # a landline next to one person's name: theirs
        by_domain.setdefault(domain, []).append((ph, ptype, r.get("source_url") or ""))
    apollo: dict[str, phones.Phone] = {}
    for r in info_rows:
        domain = (r.get("domain") or "").strip().lower()
        ph = _phone_value((r.get("phone") or "").strip())
        if domain and ph is not None and ph.phone_type not in COMPANY_SKIP_TYPES:
            apollo[domain] = ph

    picks: dict[str, dict] = {}
    for domain in sorted(set(by_domain) | set(apollo)):
        cands = by_domain.get(domain, [])
        region = phones.region_for_domain(domain)
        if domain.endswith((".in", ".uk", ".us")):
            home = _region_code(region)
        elif domain in apollo:
            home = _calling_code(apollo[domain].e164)
        else:
            codes = Counter(_calling_code(ph.e164) for ph, _, _ in cands)
            home = sorted(codes.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if codes else ""
        site = sorted(cands, key=lambda c: (bool(home) and _calling_code(c[0].e164) != home,
                                            COMPANY_TYPE_RANK.get(c[1], 4), _page_rank(c[2]), c[0].e164))
        best = site[0] if site else None
        best_home = best is not None and (not home or _calling_code(best[0].e164) == home)
        ap = apollo.get(domain)
        ap_home = ap is not None and (not home or _calling_code(ap.e164) == home)
        if best is not None and best_home and COMPANY_TYPE_RANK.get(best[1], 4) <= 1:
            use_site = True                            # the company's own main line
        elif ap_home:
            use_site = False
        elif best is not None and best_home:
            use_site = True                            # e.g. the mobile a small Indian company lists
        else:
            use_site = ap is None
        if use_site:
            ph, ptype, src = best[0], best[1], f"website: {best[2]}".strip()
        else:
            ph, ptype, src = ap, ap.phone_type, "apollo"
        picks[domain] = {"company_phone": ph.international(), "company_phone_e164": ph.e164,
                         "company_phone_type": ptype, "company_phone_source": src.rstrip(":")}
    return picks


def fill_company_phones(out_dir: str | Path) -> dict[str, int]:
    """Write each domain's company line onto its lead rows. Returns rows with a company
    phone per lead file. Rows of a domain with no company number keep what they have."""
    out = Path(out_dir)
    site = read_csv_rows(out / "unbound.csv") + read_csv_rows(out / "company.csv")
    picks = pick_company_phones(site, companyinfo.read_rows(out / companyinfo.FILE))
    counts = {name: 0 for name in LEAD_FILES}
    for name in LEAD_FILES:
        p = out / name
        if not p.exists():
            continue
        rows = read_csv_rows(p)
        changed = csv_header(p) != FIELDS
        for r in rows:
            pick = picks.get((r.get("domain") or "").strip().lower())
            if pick and any(r.get(k, "") != v for k, v in pick.items()):
                r.update(pick)
                changed = True
        if changed:
            write_csv_atomic(p, rows)
        counts[name] = sum(1 for r in rows if r.get("company_phone_e164"))
    return counts


# --------------------------------------------------------------------------
# Verify-only mode: check rows a harvest-only run left unverified
# --------------------------------------------------------------------------
GUESSED_RE = re.compile(r"email=guessed:([a-z_.-]+)")


def person_key(r: dict) -> tuple:
    return tuple((r.get(k) or "").strip().lower() for k in ("first", "last", "domain"))


def pending_leads(rows: list[dict], retry: bool = False) -> dict[str, list[Lead]]:
    """people.csv rows still `unverified` and never tried (or all, with retry), grouped by domain."""
    groups: dict[str, list[Lead]] = {}
    for r in rows:
        if r.get("status") != "unverified" or not r.get("email") or not r.get("domain"):
            continue
        if r.get("verified_at") and not retry:
            continue                                  # tried before, server would not say
        email = r["email"].strip().lower()
        domain = email.rpartition("@")[2]             # the mail server that is asked, not the website
        m = GUESSED_RE.search(r.get("source") or "")
        if m and r.get("first") and r.get("last"):
            cands = permutations(r["first"], r["last"], domain, m.group(1))
            cands = [email] + [c for c in cands if c != email]
        else:
            cands = [email]                           # published address: check exactly that one
        lst = groups.setdefault(domain, [])
        if len(lst) < MAX_VERIFY_PER_DOMAIN:
            lst.append(Lead(r, "people", cands[:6], True))
    return groups


def verify_pending(out_dir: str | Path, verifier: Verifier, pool, dns_fn=dns_lookup,
                   budget_minutes: int | None = None, retry: bool = False,
                   smtp_cap_s: float = DOMAIN_SMTP_CAP_S) -> Counter:
    """Verify pending rows in place and rewrite people/valid/catchall/new-leads atomically."""
    out = Path(out_dir)
    people = read_csv_rows(out / "people.csv")
    groups = pending_leads(people, retry)
    counts: Counter = Counter()
    start = time.monotonic()
    log(f"Verify-only: {sum(map(len, groups.values()))} row(s) pending across {len(groups)} domain(s).")
    total = len(groups)
    done = 0

    def one(domain: str, leads: list[Lead]) -> str:
        """Verify one domain's rows in place. Returns a counts key for rows not reached, or ''."""
        if verifier.disabled:
            return "not_reached"
        if budget_exceeded(start, time.monotonic(), budget_minutes):
            return "budget"
        mx, _ = dns_fn(domain)
        if mx is None:
            return "dns_error"                        # transient: retried next time
        outcome = verifier.verify_domain(domain, mx, leads, pool, time.monotonic() + smtp_cap_s)
        if (outcome == "probed" or mx == []) and not verifier.disabled:
            stamp = utc_now()
            for l in leads:                           # server answered but would not confirm: mark as tried
                if l.row["status"] == "unverified":
                    l.row["verified_at"] = stamp
        return outcome if outcome == "for_service" else ""

    # Several domains at once: each has its own mail servers, so a greylist wait (60 s) or a
    # slow server on one no longer holds up the rest. Per-MX limits and global connect pacing
    # still apply, so no single server sees more traffic than before.
    budget_hit = False
    with cf.ThreadPoolExecutor(max_workers=VERIFY_DOMAIN_WORKERS, thread_name_prefix="vdom") as dex:
        futs = {dex.submit(one, d, ls): (d, ls) for d, ls in sorted(groups.items())}
        for fut in cf.as_completed(futs):
            domain, leads = futs[fut]
            try:
                skipped = fut.result()
            except Exception as e:                    # never lose the other domains' results
                log(f"[{dlabel(domain)}] error: {type(e).__name__}")
                skipped = "error"
            done += 1
            if skipped == "budget":
                budget_hit = True
                counts["not_reached"] += len(leads)
            elif skipped:
                counts[skipped] += len(leads)
            else:
                for l in leads:
                    counts[l.row["status"]] += 1
                log(f"[{dlabel(domain)}] " + ", ".join(f"{s}={sum(1 for l in leads if l.row['status'] == s)}"
                                                       for s in sorted({l.row['status'] for l in leads})))
            log(f"PROGRESS {done}/{total}")
    if budget_hit:
        log(f"Budget of {budget_minutes} min reached; the rest stays pending for next time.")

    if not groups:
        return counts
    moved = [r for r in people if r["status"] == "catchall"]
    keep = [r for r in people if r["status"] != "catchall"]
    write_csv_atomic(out / "people.csv", sorted(dedupe_rows(keep), key=sort_key))
    for name, extra in (("catchall.csv", moved), ("valid.csv", [r for r in keep if r["status"] == "valid"])):
        rows = dedupe_rows(read_csv_rows(out / name) + extra)
        write_csv_atomic(out / name, sorted(rows, key=sort_key))
    new_path = out / NEW_FILE
    if new_path.exists():
        updated = {person_key(l.row): l.row for ls in groups.values() for l in ls if l.row.get("first")}
        rows = [updated.get(person_key(r), r) if r.get("first") else r for r in read_csv_rows(new_path)]
        write_csv_atomic(new_path, rows)
    return counts


# --------------------------------------------------------------------------
# Domain pipeline
# --------------------------------------------------------------------------
def tier_counts(assigned: phones.Assigned) -> str:
    c = Counter(r.tier for r in assigned.people + assigned.company + assigned.unbound)
    return " ".join(f"{t}={c.get(t, 0)}" for t in "ABCD")


def process_domain(domain: str, http, dns_fn=dns_lookup, verifier: Verifier | None = None,
                   pool=None, smtp_cap_s: float = DOMAIN_SMTP_CAP_S,
                   opts: PhoneOptions | None = None) -> dict[str, list[dict]]:
    opts = opts or PhoneOptions()
    h = harvest_domain(domain, http, opts)
    if h.note:
        log(f"[{dlabel(domain)}] {h.note}")
    if h.origin is None:
        return {name: [] for name in CSV_FILES}
    mx, dmarc = dns_fn(domain)
    assigned = assign_phones(h, opts.carrier)
    leads = build_leads(h, dmarc, mx, assigned)
    if verifier is not None and pool is not None:
        deadline = time.monotonic() + smtp_cap_s
        verifier.verify_domain(domain, mx, [l for l in leads if l.verify], pool, deadline)
    routed = route_leads(leads)
    # Counts only: logs of a public repository's runs must never show numbers or names.
    log(f"[{dlabel(domain)}] people={len(routed['people.csv'])} valid={len(routed['valid.csv'])} "
        f"catchall={len(routed['catchall.csv'])} review={len(routed['review.csv'])}"
        + (f" phones {tier_counts(assigned)}" if h.phone_sources else ""))
    return routed


def run_tenders(path: str, http, deadline: float | None) -> dict[str, list[dict]]:
    """Standalone pass over saved tender files or a list of tender URLs."""
    recs, n = tenders.load(path, http, deadline)
    assigned = phones.assign(recs)
    routed = route_leads(phone_leads(assigned, set()))
    log(f"Tenders: read {n} document(s); phones {tier_counts(assigned)}")
    return routed


def load_proxy(args) -> ProxyConfig | None:
    if not getattr(args, "proxy_env", False):
        return None
    raw = os.environ.get("SOCKS5_PROXY", "").strip()
    if not raw:
        return None
    _add_redaction(raw)
    proxy = parse_proxy(raw)
    if proxy is None:
        log("SOCKS5_PROXY is set but is not host:port or user:pass@host:port; ignoring it.")
        return None
    for part in (proxy.host, proxy.username, proxy.password, f"{proxy.host}:{proxy.port}"):
        _add_redaction(part)
    return proxy


def cmd_run(args) -> int:
    start = time.monotonic()
    outputs = Outputs(args.out)
    outputs.ensure()
    done = outputs.read_done()
    domains = [d for d in load_domains(args.domains) if d not in done]
    proxy = load_proxy(args)
    if args.no_smtp:
        mode = None
    elif proxy:
        mode = "proxy"
    elif args.force_smtp:
        mode = "direct"
    else:
        mode = None
    log(f"LeadForge {VERSION}: {len(domains)} domain(s) to process, {len(done)} already done; "
        f"mode={'verify via SOCKS5 proxy' if mode == 'proxy' else 'verify direct (port 25)' if mode == 'direct' else 'harvest-only (status=unverified)'}")
    if contact_url() == "https://github.com/":
        log("Note: set LEADFORGE_CONTACT_URL so site owners can reach you from the User-Agent.")

    cache = None if args.no_cache else DiskCache(args.cache_dir, args.cache_days)
    http = HttpClient(args.max_per_domain, cache=cache)
    opts = phone_options(args, start, cache)
    verifier = pool = None
    if mode:
        helo = os.environ.get("LEADFORGE_HELO", "").strip() or socket.getfqdn()
        verifier = Verifier(proxy if mode == "proxy" else None, helo,
                            os.environ.get("LEADFORGE_MAIL_FROM", "").strip())
        pool = cf.ThreadPoolExecutor(max_workers=SMTP_WORKERS, thread_name_prefix="smtp")
    # Several sites are crawled at once. Politeness is per host (HostThrottle and robots
    # Crawl-delay), so running different sites side by side does not hit any one site harder.
    workers = max(1, min(args.workers, 16))
    if workers > 1:
        log(f"Crawling up to {workers} sites at a time.")
    processed = started = 0
    stopped = False
    queue = iter(domains)
    dpool = cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="site")
    running: dict = {}

    def submit_next() -> bool:
        nonlocal started, stopped
        if stopped:
            return False
        domain = next(queue, None)
        if domain is None:
            return False
        if budget_exceeded(start, time.monotonic(), args.budget_minutes):
            stopped = True
            log(f"Budget of {args.budget_minutes} min reached; stopping cleanly. "
                f"{len(domains) - started} domain(s) left for the next run.")
            return False
        running[dpool.submit(process_domain, domain, http, dns_lookup, verifier, pool, opts=opts)] = domain
        started += 1
        return True

    try:
        if "tenders" in opts.sources:
            if args.tenders:
                for name, rows in run_tenders(args.tenders, http, opts.deadline).items():
                    outputs.append(name, rows)
            else:
                log("Tenders: no --tenders PATH given, skipped (there is no live portal search; see README).")
        for _ in range(workers):
            if not submit_next():
                break
        while running:
            finished, _ = cf.wait(list(running), return_when=cf.FIRST_COMPLETED)
            for fut in finished:
                domain = running.pop(fut)
                processed += 1
                try:
                    routed = fut.result()
                except Exception as e:  # one bad domain must not end the run; not marked done
                    detail = "" if dlabel(domain) != domain else f": {str(e)[:200]}"   # messages may name the domain
                    log(f"[{dlabel(domain)}] skipped after error: {type(e).__name__}{detail}")
                else:
                    # Results are written here, on the main thread only.
                    for name, rows in routed.items():
                        outputs.append(name, rows)
                    outputs.mark_done(domain)
                submit_next()
    finally:
        dpool.shutdown(wait=True, cancel_futures=True)
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
    stats = f"{getattr(http, 'network_requests', 0)} HTTP request(s)"
    if cache is not None:
        stats += f", {cache.hits} answered from cache"
    if opts.carrier is not None:
        stats += f", {opts.carrier.used} carrier lookup(s)"
    log(f"Finished: {processed} domain(s) handled; {stats}.")
    if processed:
        company_phones_log(Path(args.out))
    return 0


def phone_options(args, start: float, cache) -> PhoneOptions:
    if not args.phones:
        return PhoneOptions(sources=frozenset(), max_pdfs=0)
    chosen = set(sources.parse_only(args.only))
    if args.no_documents:
        chosen.discard("documents")
    if "registry" in chosen and not args.vertical:
        log("Registry: no --vertical given, skipped (registries are per vertical; see README).")
    deadline = start + args.budget_minutes * 60 if args.budget_minutes else None
    carrier = None
    if args.carrier_sample:
        carrier = CarrierLookup.from_env(args.carrier_sample, cache, log=log, redact=_add_redaction)
    return PhoneOptions(sources=frozenset(chosen), max_pdfs=max(0, args.max_pdfs_per_domain),
                        deadline=deadline, carrier=carrier, vertical=args.vertical or "")


def cmd_verify_api(args) -> int:
    """Email check through a verification API: works where port 25 is blocked (GitHub, clouds)."""
    out = Path(args.out)
    loaded = enrich.load_all_keys(tuple(apiverify.KEYS.values()), log=log)
    clients = []
    for name, cls in apiverify.CLIENTS.items():
        for k in loaded.get(apiverify.KEYS[name], []):
            _add_redaction(k)
            clients.append(cls(k))
    if not clients:
        log("API check skipped: no QUICKEMAILVERIFICATION_API_KEY(S) or dashboard key is set (see README > Email check without a PC).")
        return 0
    if not (out / "people.csv").exists():
        log("API check: no people.csv yet; run a harvest first.")
        return 0
    per_day = {}
    if args.verify_api_per_day is not None:
        per_day = {c.name: min(args.verify_api_per_day, c.per_day) for c in clients}
    opts = apiverify.Options(max_checks=args.verify_api_max, per_day=per_day, retry=args.retry_unverified,
                             catchall=not args.no_recheck_catchall,
                             budget_s=args.budget_minutes * 60 if args.budget_minutes else None)
    labels = list(dict.fromkeys(c.label for c in clients))
    suffix = f" ({len(clients)} keys)" if len(clients) > 1 else ""
    log(f"LeadForge {VERSION}: verify-only through " + ", ".join(labels) + suffix + ".")
    state = apiverify.State(out / apiverify.STATE_FILE)
    counts = apiverify.run(sys.modules[__name__], out, clients, state, opts, log=log)
    checks = counts.pop("checks", 0)
    log(f"API check finished: {checks} check(s) used; "
        + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing pending"))
    return 0


def cmd_verify(args) -> int:
    if args.verify_api:
        return cmd_verify_api(args)
    proxy = load_proxy(args)
    if not proxy and not args.force_smtp:
        log("--verify-pending needs a SOCKS5 proxy (--proxy-env) or --force-smtp (direct port 25).")
        return 2
    helo = os.environ.get("LEADFORGE_HELO", "").strip() or socket.getfqdn()
    verifier = Verifier(proxy, helo, os.environ.get("LEADFORGE_MAIL_FROM", "").strip())
    log(f"LeadForge {VERSION}: verify-only, {'via SOCKS5 proxy' if proxy else 'direct port 25'}.")
    # Twice the harvest pool: a probe waiting out a 60 s greylist holds a worker, and with
    # several domains in flight that must not stall the others. Connections stay limited by
    # SMTP_PER_MX and the global connect pacing.
    pool = cf.ThreadPoolExecutor(max_workers=SMTP_WORKERS * 2, thread_name_prefix="smtp")
    try:
        counts = verify_pending(args.out, verifier, pool, dns_lookup, args.budget_minutes,
                                args.retry_unverified)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    if verifier.accepting:                           # the checking service need not spend a check on these
        state = apiverify.State(Path(args.out) / apiverify.STATE_FILE)
        for d in verifier.accepting:
            state.mark_accept_all(d)
        state.save()
    log("Verify-only finished: " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing pending")
        + ("; only Google and Proofpoint mailboxes were checked, because this internet address is on a spam blocklist" if verifier.narrow else ""))
    if verifier.disabled:
        log("SMTP stopped after repeated connection failures; untouched rows stay pending.")
    return 0


def enrich_domains(args, out: Path) -> list[str]:
    """Companies to enrich: --domains when given, else everything harvested (done.txt)."""
    if args.domains:
        return load_domains(args.domains)
    return sorted(Outputs(out).read_done()) if out.exists() else []


def cmd_enrich(args) -> int:
    out = Path(args.out)
    if not (out / "people.csv").exists() and not args.domains:
        log("Enrich: no people.csv and no --domains yet; run a harvest first.")
        return 0
    Outputs(out).ensure()
    want = [name for name, on in (("HUNTER_API_KEY", not args.no_hunter),
                                  ("GETPROSPECT_API_KEY", not args.no_getprospect),
                                  ("LUSHA_API_KEY", not args.no_lusha),
                                  (companyinfo.KEY, not args.no_apollo and not args.no_credits)) if on]
    loaded = enrich.load_all_keys(tuple(want), log=log) if want else {}
    keys: dict[str, list[str]] = {}
    for name in want:
        vals = loaded.get(name) or []
        if vals:
            for k in vals:
                _add_redaction(k)
            keys[name] = vals
    if not keys:
        log("Enrich skipped: no HUNTER_API_KEY, GETPROSPECT_API_KEY, LUSHA_API_KEY, APOLLO_API_KEY or dashboard key is set "
            "(see README > Free API enrichment).")
        return 0
    started = time.monotonic()
    state = enrich.State(out / enrich.STATE_FILE)
    opts = enrich.Options(
        hunter_credits=args.hunter_credits, hunter_max_searches=args.hunter_max_searches,
        refresh_days=args.enrich_refresh_days, spend_credits=not args.no_credits,
        budget_s=args.budget_minutes * 60 if args.budget_minutes else None)
    hunters = [enrich.Hunter(k) for k in keys.get("HUNTER_API_KEY", [])]
    apollos = [companyinfo.ApolloOrg(k) for k in keys.get(companyinfo.KEY, [])]
    domains = enrich_domains(args, out)
    api_names = [n for n in freeapis.CLIENTS if freeapis.KEYS[n] in keys]
    def _lbl(name: str, count: int) -> str:
        return f"{name} ({count} keys)" if count > 1 else name
    log(f"LeadForge {VERSION}: enrich {len(domains)} compan(ies) with "
        + ", ".join(([_lbl("Hunter", len(hunters))] if hunters else [])
                    + [_lbl(collect.LABEL.get(n, n), len(keys[freeapis.KEYS[n]])) for n in api_names]
                    + ([_lbl("Apollo company details", len(apollos))] if apollos else []))
        + ("; free calls only (--no-credits)" if args.no_credits else ""))
    counts = {"added": 0, "updated": 0, "reguessed": 0}
    stops = []
    org_counts = None
    # Run Apollo company details first so Hunter/GetProspect/Lusha know company sizes.
    if apollos:
        oopts = companyinfo.Options(refresh_days=args.enrich_refresh_days,
                                    max_lookups=max(0, min(args.apollo_max_lookups, companyinfo.PER_RUN)),
                                    budget_s=args.budget_minutes * 60 if args.budget_minutes else None)
        org_counts = companyinfo.run(sys.modules[__name__], out, domains, oopts, apollos, state, log=log)
        stops += org_counts["stops"]
    if hunters:
        left = None
        if args.budget_minutes:
            left = max(0.0, args.budget_minutes * 60 - (time.monotonic() - started))
        opts = enrich.Options(
            hunter_credits=args.hunter_credits, hunter_max_searches=args.hunter_max_searches,
            refresh_days=args.enrich_refresh_days, spend_credits=not args.no_credits,
            budget_s=left)
        res = enrich.run(sys.modules[__name__], out, domains, opts, hunters, state, log=log)
        for k, v in enrich.merge(sys.modules[__name__], out, res, res.patterns).items():
            counts[k] += v
        stops += res.stops
    api_counts = {}
    if api_names:
        left = None
        if args.budget_minutes:
            left = max(0.0, args.budget_minutes * 60 - (time.monotonic() - started))
        month_cap = dict(freeapis.REVEALS_PER_MONTH)
        for n, v in (("getprospect", args.getprospect_reveals_per_month), ("lusha", args.lusha_reveals_per_month)):
            if v is not None:
                month_cap[n] = v
        copts = collect.Options(searches_per_day=collect.SEARCHES_PER_DAY,
                                reveals_per_domain=args.api_reveals_per_domain, reveals_per_month=month_cap,
                                refresh_days=args.enrich_refresh_days, spend_credits=not args.no_credits,
                                budget_s=left)
        clients = [freeapis.CLIENTS[n](k) for n in api_names for k in keys[freeapis.KEYS[n]]]
        res2 = collect.run(sys.modules[__name__], out, domains, copts, clients, state, log=log)
        for k, v in enrich.merge(sys.modules[__name__], out, res2, res2.patterns).items():
            counts[k] += v
        stops += res2.stops
        api_counts = res2.counts
    for s in stops:
        log(s)
    u = state.usage()
    parts = []
    if hunters:
        parts.append(f"Hunter {u['hunter_credits']:g}/{opts.hunter_credits * len(hunters)} credits")
    for n in api_names:
        parts.append(f"{collect.LABEL.get(n, n)} {api_counts.get(n + '_searches', 0)} search(es) and "
                     f"{api_counts.get(n + '_reveals', 0)} reveal(s) this run")
    if org_counts is not None:
        parts.append(f"Apollo company details for {org_counts['found']} of {org_counts['lookups']} "
                     f"compan(ies) looked up ({companyinfo.FILE})")
    log(f"Enrich finished: {counts['added']} new row(s), {counts['updated']} improved, "
        f"{counts['reguessed']} re-guessed with a learned email format; " + "; ".join(parts) + ".")
    company_phones_log(out)
    return 0


def cmd_quota(args) -> int:
    """One QUOTA_JSON line for the PC agent / dashboard. Keys are read like --enrich and never printed."""
    import quota
    names = ("HUNTER_API_KEY", "GETPROSPECT_API_KEY", "LUSHA_API_KEY", companyinfo.KEY,
             *apiverify.KEYS.values())
    keys = enrich.load_all_keys(names, log=None)
    for vals in keys.values():
        for k in vals:
            _add_redaction(k)
    rep = quota.report(Path(args.out), keys)
    line = "QUOTA_JSON " + json.dumps(rep, separators=(",", ":"))
    for vals in keys.values():
        for k in vals:
            if k and k in line:                       # belt and braces: never print a key
                line = line.replace(k, "[redacted]")
    print(line, flush=True)
    return 0


def cmd_plan(args) -> int:
    done = Outputs(args.out).read_done() if Path(args.out).exists() else set()
    batches = plan_batches(load_domains(args.domains), done, args.max_domains, args.batch_size)
    bdir = Path(args.plan)
    bdir.mkdir(parents=True, exist_ok=True)
    ids = []
    for i, batch in enumerate(batches, 1):
        bid = f"{i:03d}"
        (bdir / f"batch-{bid}.txt").write_text("".join(d + "\n" for d in batch), encoding="utf-8", newline="\n")
        ids.append(bid)
    matrix = json.dumps({"batch": ids}, separators=(",", ":"))
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write(f"matrix={matrix}\ncount={len(ids)}\n")
    print(matrix)
    log(f"Planned {sum(map(len, batches))} domain(s) in {len(ids)} batch(es); {len(done)} already done.")
    return 0


def cmd_merge(args) -> int:
    root = Path(args.merge_from)
    out = Path(args.out).resolve()
    sources = set()
    if root.exists():
        for name in CSV_FILES + (DONE_FILE,):
            for p in root.rglob(name):
                if p.parent.resolve() != out:
                    sources.add(p.parent)
    counts = merge_outputs(args.out, sorted(sources))
    log(f"Merged {len(sources)} artifact dir(s): " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


def company_phones_log(out: Path) -> None:
    counts = fill_company_phones(out)
    total = len(read_csv_rows(out / "people.csv"))
    log(f"Company phones: {counts['people.csv']} of {total} people.csv row(s) carry their company's main line "
        f"(review.csv {counts['review.csv']}, catchall.csv {counts['catchall.csv']}).")


def cmd_company_phones(args) -> int:
    out = Path(args.out)
    if not out.exists():
        log(f"Company phones: {out} does not exist yet; run a harvest first.")
        return 0
    company_phones_log(out)
    return 0


def tcp_probe(host: str, port: int, proxy: ProxyConfig | None, timeout: float = 8.0) -> tuple[bool, str]:
    try:
        if proxy:
            import socks
            s = socks.socksocket()
            s.set_proxy(socks.SOCKS5, proxy.host, proxy.port, rdns=True,
                        username=proxy.username, password=proxy.password)
            s.settimeout(timeout)
            s.connect((host, port))
        else:
            s = socket.create_connection((host, port), timeout=timeout)
    except Exception as e:
        return False, type(e).__name__
    try:
        s.settimeout(timeout)
        banner = s.recv(512).decode("utf-8", "replace")
        try:
            s.sendall(b"QUIT\r\n")
        except OSError:
            pass
        return True, f"banner {banner[:3]}" if banner[:3].isdigit() else "connected"
    except Exception as e:
        return True, f"connected, no banner ({type(e).__name__})"
    finally:
        s.close()


def cmd_selftest(args) -> int:
    print(f"LeadForge {VERSION} self-test on Python {sys.version.split()[0]}")
    for mod, pkg in (("requests", "requests"), ("bs4", "beautifulsoup4"), ("dns", "dnspython"), ("socks", "PySocks"),
                     ("phonenumbers", "phonenumbers"), ("pypdfium2", "pypdfium2")):
        print(f"  dependency {pkg}: {'ok' if importlib.util.find_spec(mod) else 'MISSING'}")
    proxy = load_proxy(args)
    raw_set = bool(os.environ.get("SOCKS5_PROXY", "").strip()) and args.proxy_env
    print(f"  SOCKS5 proxy: {'configured' if proxy else 'set but malformed' if raw_set else 'not configured'}")
    host = os.environ.get("LEADFORGE_SELFTEST_HOST", SELFTEST_HOST)
    ok_direct, detail = tcp_probe(host, 25, None)
    print(f"  port 25 direct to {host}: {'REACHABLE' if ok_direct else 'BLOCKED or unreachable'} ({detail})")
    ok = ok_direct
    if proxy:
        ok, detail = tcp_probe(host, 25, proxy)
        print(f"  port 25 via SOCKS5 proxy: {'REACHABLE' if ok else 'unreachable'} ({detail})")
    if ok:
        print("Result: port 25 reachable. SMTP verification is possible.")
        return 0
    print("Result: port 25 NOT reachable. Runs will be harvest-only (status=unverified).")
    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="leadforge", description="Harvest and verify published decision-maker contacts.")
    p.add_argument("--domains", help="file with one bare domain per line (required for runs and --plan)")
    p.add_argument("--out", default="./out", help="output directory (default ./out)")
    p.add_argument("--selftest", action="store_true", help="report whether port 25 is reachable; exit 1 if not")
    p.add_argument("--no-smtp", action="store_true", help="never verify over SMTP")
    p.add_argument("--force-smtp", action="store_true", help="verify over direct port 25 when no proxy is set")
    p.add_argument("--budget-minutes", type=int, default=None, help="stop cleanly before a domain once exceeded")
    p.add_argument("--max-per-domain", type=int, default=12, help="HTTP request cap per domain (default 12)")
    p.add_argument("--workers", type=int, default=8,
                   help="sites crawled at the same time (default 8, max 16); per-site limits still apply "
                        f"and at most {HTTP_GLOBAL_SLOTS} requests are in flight at once")
    ph = p.add_argument_group("phones")
    ph.add_argument("--phones", action=argparse.BooleanOptionalAction, default=True,
                    help="harvest phone numbers (default on; --no-phones turns it off)")
    ph.add_argument("--only", metavar="A,B", default=None,
                    help=f"phone sources to run, from {','.join(sources.ALL)} (default {','.join(sources.DEFAULT)})")
    ph.add_argument("--no-documents", action="store_true", help="do not read the site's PDFs")
    ph.add_argument("--max-pdfs-per-domain", type=int, default=25, help="PDFs read per site (default 25)")
    ph.add_argument("--carrier-sample", type=int, nargs="?", const=100, default=0, metavar="N",
                    help="look up the line type of up to N (max 100) bound numbers via numverify; "
                         "needs NUMVERIFY_KEY; calibration only")
    ph.add_argument("--tenders", metavar="PATH",
                    help="with --only tenders: a folder of saved tender files or a .txt of tender URLs")
    ph.add_argument("--vertical", choices=sorted(registry.VERTICALS),
                    help="with --only registry: which registry to query (healthcare = US NPPES)")
    ph.add_argument("--cache-dir", default=os.environ.get("LEADFORGE_CACHE_DIR", CACHE_DIR),
                    help=f"disk cache of fetched URLs (default {CACHE_DIR})")
    ph.add_argument("--cache-days", type=float, default=30, help="cache entries older than this are refetched")
    ph.add_argument("--no-cache", action="store_true", help="do not read or write the disk cache")
    p.add_argument("--proxy-env", action="store_true", help="read SOCKS5_PROXY from the environment")
    p.add_argument("--plan", metavar="DIR", help="workflow helper: write batch files to DIR and print the matrix")
    p.add_argument("--max-domains", type=int, default=300, help="--plan: cap on domains (default 300)")
    p.add_argument("--batch-size", type=int, default=40, help="--plan: domains per batch (default 40)")
    p.add_argument("--merge-from", metavar="DIR", help="workflow helper: merge artifact dirs under DIR into --out")
    p.add_argument("--company-phones", action="store_true",
                   help="fill the company_phone columns of the lead files in --out from unbound.csv, "
                        "company.csv and company-info.csv (no network; runs after every harvest, enrich and merge)")
    p.add_argument("--verify-pending", action="store_true",
                   help="verify-only: SMTP-check unverified rows already in --out (needs --force-smtp or a proxy)")
    p.add_argument("--retry-unverified", action="store_true",
                   help="--verify-pending: also retry rows tried before that stayed unverified")
    p.add_argument("--verify-api", action="store_true",
                   help="--verify-pending: check through a free verification API instead of SMTP "
                        "(no port 25 needed; key: QUICKEMAILVERIFICATION_API_KEY or *_FILE)")
    p.add_argument("--verify-api-max", type=int, default=None, metavar="N",
                   help="--verify-api: at most N checks in this run (default: the daily free allowance)")
    p.add_argument("--verify-api-per-day", type=int, default=None, metavar="N",
                   help="--verify-api: use at most N of the daily free checks (default: all of them)")
    p.add_argument("--no-recheck-catchall", action="store_true",
                   help="--verify-api: leave catchall.csv rows alone (default: each is asked about once)")
    en = p.add_argument_group("free API enrichment (--enrich)")
    en.add_argument("--enrich", action="store_true",
                    help="enrich-only: add people from the free Hunter, GetProspect and Lusha quotas "
                         "to --out, and company details from Apollo's free API to company-info.csv "
                         "(keys: HUNTER_API_KEY, GETPROSPECT_API_KEY, LUSHA_API_KEY, APOLLO_API_KEY or *_FILE)")
    en.add_argument("--quota", action="store_true",
                    help="print each lead source's free limits and this month's use as one QUOTA_JSON line "
                         "(free balance calls only; no credits spent)")
    en.add_argument("--no-credits", action="store_true",
                    help="--enrich: free calls only (GetProspect people search); no reveals, "
                         "no Hunter searches, no Lusha calls, no Apollo lookups")
    en.add_argument("--no-hunter", action="store_true", help="--enrich: skip Hunter")
    en.add_argument("--no-getprospect", action="store_true", help="--enrich: skip GetProspect")
    en.add_argument("--no-lusha", action="store_true", help="--enrich: skip Lusha")
    en.add_argument("--no-apollo", action="store_true", help="--enrich: skip Apollo company details")
    en.add_argument("--apollo-max-lookups", type=int, default=companyinfo.PER_RUN,
                    help=f"--enrich: Apollo company lookups per run (default and max {companyinfo.PER_RUN}; "
                         f"at most {companyinfo.PER_DAY} a day)")
    en.add_argument("--api-reveals-per-domain", type=int, default=collect.REVEALS_PER_DOMAIN,
                    help=f"--enrich: GetProspect / Lusha emails revealed per company (default {collect.REVEALS_PER_DOMAIN})")
    en.add_argument("--getprospect-reveals-per-month", type=int, default=None,
                    help=f"GetProspect emails revealed per calendar month (default "
                         f"{freeapis.REVEALS_PER_MONTH['getprospect']}, the free plan); never above its live balance")
    en.add_argument("--lusha-reveals-per-month", type=int, default=None,
                    help=f"Lusha emails revealed per calendar month (default {freeapis.REVEALS_PER_MONTH['lusha']}; "
                         "its 40 free credits also pay for searches); never above its live balance")
    en.add_argument("--hunter-credits", type=int, default=enrich.HUNTER_FREE_CREDITS,
                    help=f"Hunter credits to use per calendar month (default {enrich.HUNTER_FREE_CREDITS})")
    en.add_argument("--hunter-max-searches", type=int, default=50, help="Hunter searches per run (default 50)")
    en.add_argument("--enrich-refresh-days", type=int, default=90,
                    help="search a company again after this many days (default 90)")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.selftest:
        return cmd_selftest(args)
    if args.merge_from:
        return cmd_merge(args)
    if args.company_phones:
        return cmd_company_phones(args)
    if args.quota:
        return cmd_quota(args)
    if args.enrich:
        for n in ("hunter_credits", "hunter_max_searches", "api_reveals_per_domain",
                  "getprospect_reveals_per_month", "lusha_reveals_per_month"):
            if (getattr(args, n) or 0) < 0:
                parser.error(f"--{n.replace('_', '-')} cannot be negative")
        if args.api_reveals_per_domain > 10:
            parser.error("--api-reveals-per-domain is at most 10")
        if args.enrich_refresh_days < 1:
            parser.error("--enrich-refresh-days must be at least 1")
        return cmd_enrich(args)
    if args.verify_pending:
        if args.no_smtp and not args.verify_api:
            parser.error("--verify-pending cannot be combined with --no-smtp")
        for n in ("verify_api_max", "verify_api_per_day"):
            if (getattr(args, n) or 0) < 0:
                parser.error(f"--{n.replace('_', '-')} cannot be negative")
        return cmd_verify(args)
    if args.verify_api:
        parser.error("--verify-api needs --verify-pending")
    if not args.domains:
        parser.error("--domains is required")
    if args.plan:
        return cmd_plan(args)
    if args.max_per_domain < 3:
        parser.error("--max-per-domain must be at least 3")
    if args.no_smtp and args.force_smtp:
        parser.error("--no-smtp and --force-smtp cannot be combined")
    try:
        sources.parse_only(args.only)
    except ValueError as e:
        parser.error(str(e))
    if not 0 <= args.carrier_sample <= 100:
        parser.error("--carrier-sample must be between 0 and 100")
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
