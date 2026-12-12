"""Browser collectors: people from the user's OWN signed-in Apollo and ContactOut accounts.

Neither tool offers people search or email reveal on a free API plan, so this pass drives the
websites instead: Playwright attaches (over the Chrome DevTools Protocol) to a Chrome window the
user started with start-collector-chrome.cmd and signed into by hand. Inside the signed-in tab it
calls the same JSON endpoints the web app calls, so the site sees its normal session and nothing
is typed or clicked on the user's behalf.

Guardrails (see README > Browser collectors):
* one account per tool, the user's own; no sign-ups, no account switching;
* free allowance only: reveals stay under the live credit balance the site reports and a monthly
  cap; search is free on both sites;
* human pace: one request every 8-20 seconds per site, a daily search cap, 429 / Retry-After honoured;
* stop, never work around: a Cloudflare / human-verification challenge that does not clear on a
  normal page load, a sign-out or a refusal ends that site's run with a message for the user;
* LinkedIn is never opened; only work emails on the company's own domain are kept (personal
  emails and phone numbers that a reveal returns are dropped).

Runs only on the user's PC (leadforge.py --collect), never in GitHub Actions. State shares
out/enrich-state.json with the API enrichment (key "collect") so learned email formats are shared.
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

from enrich import ProviderStop, Result, month_key, today

TOOLS = ("apollo", "contactout")
LABEL = {"apollo": "Apollo", "contactout": "ContactOut", "getprospect": "GetProspect", "lusha": "Lusha"}
# `source` column prefix: the browser collectors say "-web", the API clients (freeapis.py) do not.
SOURCE = {"apollo": "apollo-web", "contactout": "contactout-web", "getprospect": "getprospect", "lusha": "lusha"}
DEFAULT_CDP = "http://127.0.0.1:9222"
GAP_S = (8.0, 20.0)                 # seconds between two requests to the same site (random in range)
RETRY_AFTER_MAX_S = 120             # a 429 asking for a longer wait ends that site's run
SEARCHES_PER_DAY = 40
REVEALS_PER_DOMAIN = 1
REVEALS_PER_MONTH = {"apollo": 40, "contactout": 10}
MAX_NAMES_PER_DOMAIN = 10
APOLLO_SENIORITIES = ("owner", "founder", "c_suite", "partner", "vp", "head", "director")
CONTACTOUT_SENIORITIES = ("founder", "c_suite", "partner", "vice_president", "head", "director")
HEX24 = re.compile(r"[0-9a-f]{24}")
CHALLENGE_RE = re.compile(r"cf-turnstile|challenges\.cloudflare\.com|cf-chl-|captcha", re.I)
HONORIFICS = {"dr", "mr", "mrs", "ms", "miss", "prof", "sir"}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "mba", "md", "cpa", "pmp", "cissp", "cism", "esq"}

# Runs inside the signed-in tab. Reads the site's CSRF cookie itself so it never leaves the page.
FETCH_JS = r"""
async (q) => {
  const h = Object.assign({}, q.headers || {});
  if (q.csrfCookie) {
    const c = document.cookie.split('; ').find(x => x.startsWith(q.csrfCookie + '='));
    if (c) h[q.csrfHeader] = decodeURIComponent(c.slice(q.csrfCookie.length + 1));
  }
  if (q.inertia) {
    let v = '';
    try { v = JSON.parse(document.querySelector('[data-page]').dataset.page).version || ''; } catch (e) {}
    h['X-Inertia'] = 'true';
    h['X-Inertia-Version'] = v;
  }
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 45000);
  try {
    const r = await fetch(q.path, {method: q.method || 'GET', credentials: 'include', headers: h,
      signal: ctl.signal, body: q.body == null ? undefined : JSON.stringify(q.body)});
    const keep = {};
    r.headers.forEach((v, k) => { if (/^(retry-after|x-ratelimit-|x-inertia|content-type)/.test(k)) keep[k] = v; });
    const text = await r.text();
    return {status: r.status, url: r.url, headers: keep, text: text.slice(0, 3000000)};
  } catch (e) {
    return {error: String((e && e.name) || e)};
  } finally {
    clearTimeout(timer);
  }
}
"""


@dataclass
class Resp:
    status: int
    url: str = ""
    headers: dict = field(default_factory=dict)
    text: str = ""

    def json(self):
        try:
            return json.loads(self.text)
        except ValueError:
            return None


@dataclass
class Person:
    tool: str
    id: str
    first: str
    last: str
    title: str = ""
    company: str = ""
    linkedin: str = ""
    email_hint: bool = False        # the site says it holds a work email for this person
    hint_label: str = ""
    surname_hidden: bool = False


# --------------------------------------------------------------------------
# Browser driver (Playwright over CDP). Tests use a fake with the same two methods.
# --------------------------------------------------------------------------
class CdpDriver:
    def __init__(self, cdp_url: str = DEFAULT_CDP) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise ProviderStop("Playwright is not installed (pip install -r requirements-collect.txt)") from None
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.connect_over_cdp(cdp_url, timeout=10000)
        except Exception as e:
            self._pw.stop()
            raise ProviderStop(f"no collector Chrome is listening at {cdp_url} ({type(e).__name__}); "
                               "start it with start-collector-chrome.cmd and sign in there") from None
        ctxs = self._browser.contexts
        self._ctx = ctxs[0] if ctxs else self._browser.new_context()
        self._pages: dict = {}

    def _page(self, host: str, home: str):
        p = self._pages.get(host)
        if p is not None and not p.is_closed():
            return p
        for p in self._ctx.pages:
            h = (urlparse(p.url).hostname or "").lower()
            if h == host or h.endswith("." + host):
                self._pages[host] = p
                return p
        p = self._ctx.new_page()
        try:
            p.goto(home, wait_until="domcontentloaded", timeout=60000)
            p.wait_for_timeout(5000)
        except Exception as e:
            raise ProviderStop(f"could not open {host} ({type(e).__name__})") from None
        self._pages[host] = p
        return p

    def fetch(self, host: str, home: str, req: dict) -> Resp:
        page = self._page(host, home)
        try:
            r = page.evaluate(FETCH_JS, req)
        except Exception as e:
            raise ProviderStop(f"browser call failed ({type(e).__name__})") from None
        if not isinstance(r, dict):
            raise ProviderStop("browser call returned nothing")
        if r.get("error"):
            raise ProviderStop(f"network error in the browser ({str(r['error'])[:60]})")
        return Resp(int(r.get("status") or 0), str(r.get("url") or ""), r.get("headers") or {}, str(r.get("text") or ""))

    def visit(self, host: str, home: str, url: str, wait_s: float) -> None:
        page = self._page(host, home)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(int(wait_s * 1000))
        except Exception as e:
            raise ProviderStop(f"could not load {host} ({type(e).__name__})") from None

    def close(self) -> None:
        try:
            self._pw.stop()          # drops the connection; the user's Chrome and its tabs stay open
        except Exception:
            pass


# --------------------------------------------------------------------------
# Site adapters
# --------------------------------------------------------------------------
def retry_after_s(headers: dict, now: float | None = None) -> int:
    v = str(headers.get("retry-after") or "").strip()
    if v.isdigit():
        return int(v)
    reset = str(headers.get("x-ratelimit-reset") or "").strip()
    if reset.isdigit():
        return max(1, int(reset) - int(now if now is not None else time.time()))
    return 60


def _find_key(obj, key: str, depth: int = 0):
    if depth > 6:
        return None
    if isinstance(obj, dict):
        v = obj.get(key)
        if isinstance(v, str) and v:
            return v
        for x in obj.values():
            r = _find_key(x, key, depth + 1)
            if r:
                return r
    elif isinstance(obj, list):
        for x in obj[:50]:
            r = _find_key(x, key, depth + 1)
            if r:
                return r
    return None


class _Web:
    name = ""
    host = ""
    home = ""

    def __init__(self, driver, sleep=time.sleep, clock=time.monotonic, rng=None, gap=GAP_S) -> None:
        self.driver = driver
        self.sleep = sleep
        self.clock = clock
        self.rng = rng or random.Random()
        self.gap = gap
        self._last = -1e9
        self.calls = 0
        self.credits: int | None = None      # live balance the site reports; None = unknown

    @property
    def label(self) -> str:
        return LABEL.get(self.name, self.name)

    def _pace(self) -> None:
        want = self.rng.uniform(*self.gap)
        wait = self._last + want - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last = self.clock()

    def _send(self, req: dict) -> Resp:
        for attempt in (1, 2):
            self._pace()
            self.calls += 1
            r = self.driver.fetch(self.host, self.home, req)
            if r.status == 429:
                wait = retry_after_s(r.headers)
                if attempt == 1 and wait <= RETRY_AFTER_MAX_S:
                    self.sleep(wait + 2)
                    continue
                raise ProviderStop("rate limit reached (HTTP 429); the rest waits for the next run")
            return r
        raise ProviderStop("rate limit reached")    # pragma: no cover


class ApolloWeb(_Web):
    name = "apollo"
    host = "app.apollo.io"
    home = "https://app.apollo.io/#/people"
    HEADERS = {"Accept": "application/json", "x-referer-host": "app.apollo.io",
               "x-referer-path": "/people", "x-accept-language": "en"}
    CHALLENGE_MSG = ("Apollo asked for a human check (Cloudflare). Open Apollo > People in the collector "
                     "Chrome, run one search yourself, then run again; LeadForge never answers these checks")

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.team_id: str | None = None
        self._reloaded = False

    def _call(self, path: str, method: str = "GET", body=None, page_domain: str = "") -> dict:
        headers = dict(self.HEADERS)
        if method != "GET":
            headers["Content-Type"] = "application/json"
        req = {"path": path, "method": method, "headers": headers, "body": body,
               "csrfCookie": "X-CSRF-TOKEN", "csrfHeader": "X-CSRF-TOKEN"}
        r = self._send(req)
        if r.status < 400 and CHALLENGE_RE.search(r.text[:4000]):
            # Apollo checks each new browser session once. Load the People page the way a person
            # would; the site runs its own check there. Nothing on the page is touched. If the
            # check still stands after that, stop.
            if self._reloaded:
                raise ProviderStop(self.CHALLENGE_MSG)
            self._reloaded = True
            url = self.home + "?page=1&personSeniorities[]=director"
            if page_domain:
                url += "&qOrganizationDomainsList[]=" + quote(page_domain)
            self.driver.visit(self.host, self.home, url, 15)
            r = self._send(req)
            if r.status < 400 and CHALLENGE_RE.search(r.text[:4000]):
                raise ProviderStop(self.CHALLENGE_MSG)
        if r.status == 401:
            raise ProviderStop("signed out; sign in to Apollo in the collector Chrome")
        if r.status == 403:
            raise ProviderStop("Apollo refused the request (HTTP 403); check the account in the collector Chrome")
        data = r.json()
        if r.status in (400, 422):
            msg = str(data.get("error") or data.get("message") or "")[:120] if isinstance(data, dict) else ""
            if "credit" in msg.lower():
                raise ProviderStop("out of credits")
            raise ProviderStop(f"request rejected (HTTP {r.status})" + (f": {msg}" if msg else ""))
        if r.status >= 400:
            raise ProviderStop(f"server error (HTTP {r.status})")
        if not isinstance(data, dict):
            raise ProviderStop("unexpected answer (not JSON); is Apollo signed in in the collector Chrome?")
        return data

    def check(self) -> None:
        d = self._call("/api/v1/auth/check")
        if not d.get("is_logged_in"):
            raise ProviderStop("signed out; sign in to Apollo in the collector Chrome")
        tid = _find_key(d.get("bootstrapped_data"), "team_id")
        self.team_id = tid if isinstance(tid, str) and HEX24.fullmatch(tid) else None
        self.refresh_credits()

    def refresh_credits(self) -> None:
        if not self.team_id:
            self.credits = None
            return
        t = self._call(f"/api/v1/teams/{self.team_id}/credit_usage_summary").get("team") or {}
        eff, used = t.get("effective_num_lead_credits"), t.get("total_unified_credits_used")
        if isinstance(eff, (int, float)) and isinstance(used, (int, float)):
            self.credits = max(0, int(eff - used))
        else:
            self.credits = None

    def search(self, domain: str, company: str) -> list[Person]:
        body = {"page": 1, "per_page": 25, "person_seniorities": list(APOLLO_SENIORITIES),
                "q_organization_domains_list": [domain], "display_mode": "explorer_mode",
                "context": "people-index-page", "finder_version": 2}
        d = self._call("/api/v1/mixed_people/search", "POST", body, page_domain=domain)
        out = []
        for p in d.get("people") or []:
            if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not HEX24.fullmatch(p["id"]):
                continue
            org = p.get("organization") if isinstance(p.get("organization"), dict) else {}
            pd = str(org.get("primary_domain") or "").lower()
            if pd and pd != domain and not pd.endswith("." + domain):
                continue
            first = str(p.get("first_name") or "").strip()
            last = str(p.get("last_name") or "").strip()
            hidden = len(re.sub(r"[^a-z]", "", last.lower())) < 2 or "*" in last
            if hidden:
                last = str(p.get("last_name_obfuscated") or last).strip()
            status = str(p.get("email_status") or "").strip().lower()
            out.append(Person("apollo", p["id"], first, last, str(p.get("title") or "").strip(),
                              str(org.get("name") or "").strip(), str(p.get("linkedin_url") or ""),
                              email_hint=status == "verified", hint_label=status, surname_hidden=hidden))
        return out

    def reveal(self, person: Person) -> dict:
        """Unlock one person's email (1 credit), as the 'Access email' button does."""
        body = {"entity_ids": [person.id], "analytics_context": "Searcher: Individual Add Button",
                "skip_fetching_people": False, "cta_name": "Access email"}
        self._call("/api/v1/mixed_people/safety_check", "POST", body)
        d = self._call("/api/v1/mixed_people/add_to_my_prospects", "POST", body)
        if self.credits is not None:
            self.credits = max(0, self.credits - 1)
        ids = [i for i in d.get("contact_ids") or [] if isinstance(i, str) and HEX24.fullmatch(i)]
        if not ids:
            return {"emails": []}
        c = self._call(f"/api/v1/contacts/{ids[0]}")
        c = c.get("contact") if isinstance(c.get("contact"), dict) else c
        emails = []
        for e in c.get("contact_emails") or []:
            if isinstance(e, dict) and e.get("email"):
                emails.append((str(e["email"]), str(e.get("email_status") or "unknown").lower(), False))
        if not emails and c.get("email"):
            emails.append((str(c["email"]), str(c.get("email_status") or "unknown").lower(), False))
        return {"emails": emails, "first": str(c.get("first_name") or ""), "last": str(c.get("last_name") or ""),
                "title": str(c.get("title") or "")}


class ContactOutWeb(_Web):
    name = "contactout"
    host = "contactout.com"
    home = "https://contactout.com/dashboard/search"

    def _status(self, r: Resp) -> None:
        path = urlparse(r.url).path if r.url else ""
        if r.status in (401, 419) or path.startswith("/login") or path.startswith("/register"):
            raise ProviderStop("signed out; sign in to ContactOut in the collector Chrome")
        if r.status < 400 and CHALLENGE_RE.search(r.text[:4000]) and not r.text.lstrip().startswith("{"):
            raise ProviderStop("ContactOut asked for a human check; open it in the collector Chrome, "
                               "pass the check yourself, then run again")
        if r.status == 403:
            raise ProviderStop("ContactOut refused the request (HTTP 403); check the account in the collector Chrome")
        if r.status >= 400:
            data = r.json()
            msg = str(data.get("message") or "")[:120] if isinstance(data, dict) else ""
            if "credit" in msg.lower():
                raise ProviderStop("out of credits")
            raise ProviderStop(f"request failed (HTTP {r.status})" + (f": {msg}" if msg else ""))

    def _inertia(self, path: str) -> dict:
        req = {"path": path, "method": "GET", "inertia": True,
               "headers": {"X-Requested-With": "XMLHttpRequest", "Accept": "text/html, application/xhtml+xml"}}
        r = self._send(req)
        if r.status == 409:              # the site was updated: load the page once, then retry
            self.driver.visit(self.host, self.home, self.home, 5)
            r = self._send(req)
        self._status(r)
        d = r.json()
        props = d.get("props") if isinstance(d, dict) else None
        if not isinstance(props, dict):
            raise ProviderStop("unexpected answer; is ContactOut signed in in the collector Chrome?")
        if not (props.get("auth") or {}).get("user"):
            raise ProviderStop("signed out; sign in to ContactOut in the collector Chrome")
        if isinstance(props.get("credit"), (int, float)):
            self.credits = int(props["credit"])
        return props

    def check(self) -> None:
        self._inertia("/dashboard/search?page=1")

    def search(self, domain: str, company: str) -> list[Person]:
        sen = quote("|".join(CONTACTOUT_SENIORITIES), safe="|")
        props = self._inertia(f"/dashboard/search?company={quote(company)}&seniority={sen}&page=1")
        items = (props.get("results") or {}).get("data") if isinstance(props.get("results"), dict) else None
        out = []
        for x in items or []:
            if not isinstance(x, dict):
                continue
            cd = str(x.get("companyDomain") or "").lower().strip()
            cd = cd[4:] if cd.startswith("www.") else cd
            if cd != domain and not cd.endswith("." + domain):
                continue
            first, last = split_full_name(str(x.get("fullName") or ""))
            vanity = str(x.get("liVanity") or "").strip()
            if not first or not vanity:
                continue
            emails = ((x.get("contactInfo") or {}).get("emails")) or []
            hint = any(isinstance(e, dict) and e.get("type") == 1 and str(e.get("value") or "").lower()
                       .endswith("@" + domain) for e in emails)
            out.append(Person("contactout", vanity, first, last, str(x.get("title") or "").strip(),
                              str(x.get("company") or "").strip(),
                              "https://www.linkedin.com/in/" + quote(vanity.lower(), safe="-_"),
                              email_hint=hint, hint_label="work email" if hint else "",
                              surname_hidden=not last))
        return out

    def reveal(self, person: Person) -> dict:
        """Unlock one profile (1 email credit). Only work emails are used; the rest is dropped."""
        req = {"path": "/dashboard/search/reveal_profile", "method": "POST",
               "headers": {"Content-Type": "application/json", "Accept": "application/json",
                           "X-Requested-With": "XMLHttpRequest"},
               "body": {"liVanity": person.id}, "csrfCookie": "XSRF-TOKEN", "csrfHeader": "X-XSRF-TOKEN"}
        r = self._send(req)
        self._status(r)
        d = r.json()
        if not isinstance(d, dict):
            raise ProviderStop("unexpected answer to a reveal")
        if isinstance(d.get("credit"), (int, float)):
            self.credits = int(d["credit"])
        elif self.credits is not None:
            self.credits = max(0, self.credits - 1)
        prof = d.get("profile") if isinstance(d.get("profile"), dict) else {}
        emails = []
        for e in prof.get("emails") or []:
            if isinstance(e, dict) and e.get("type") == 1 and e.get("value") and not e.get("isRestricted"):
                guess = bool(e.get("isGuess"))
                emails.append((str(e["value"]), "guess" if guess else "found", guess))
        if not prof and str(d.get("message") or "").lower().count("credit"):
            raise ProviderStop("out of credits")
        return {"emails": emails}


ADAPTERS = {"apollo": ApolloWeb, "contactout": ContactOutWeb}


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def split_full_name(full: str) -> tuple[str, str]:
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", full or "")
    s = s.split(",", 1)[0]
    toks = [t.strip(".") for t in s.split() if t.strip(".")]
    while toks and toks[0].lower() in HONORIFICS:
        toks.pop(0)
    while toks and toks[-1].lower() in SUFFIXES:
        toks.pop()
    if not toks:
        return "", ""
    if len(toks) == 1:
        return toks[0], ""
    return toks[0], toks[-1]


def tool_state(state, tool: str) -> dict:
    c = state.data.setdefault("collect", {})
    t = c.get(tool) if isinstance(c.get(tool), dict) else {}
    for k in ("searched", "revealed", "days", "months"):
        if not isinstance(t.get(k), dict):
            t[k] = {}
    c[tool] = t
    return t


def searched_recently(ts: dict, domain: str, refresh_days: int) -> bool:
    when = ts["searched"].get(domain)
    try:
        d = datetime.strptime(when, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    return datetime.now(timezone.utc) - d < timedelta(days=refresh_days)


def _count(bucket: dict, key: str, field_: str) -> dict:
    b = bucket.get(key) if isinstance(bucket.get(key), dict) else {}
    b.setdefault(field_, 0)
    bucket[key] = b
    return b


def _prune_days(ts: dict, keep: int = 45) -> None:
    for k in sorted(ts["days"])[:-keep]:
        ts["days"].pop(k, None)


def rank(p: Person, senior_re, title_re) -> tuple:
    return (0 if p.email_hint else 1, 0 if senior_re.search(p.title) else 1,
            0 if title_re.search(p.title) else 1, p.first.lower())


def name_row(lf, domain: str, p: Person, company: str, pattern: str | None) -> tuple[str, dict]:
    hint = f"; {LABEL.get(p.tool, p.tool)} has a {p.hint_label or 'work'} email" if p.email_hint else ""
    src = SOURCE.get(p.tool, p.tool + "-web")
    company = company or p.company
    if p.surname_hidden:
        f, initial = lf.name_key(p.first), lf.name_key(p.last[:1])
        local = f if pattern == "first" else (f + initial if pattern == "firstl" and initial else "")
        if local and not lf.is_role(local):
            # The company's format needs only the first name (and initial), so the hidden surname does not matter.
            return ("people", lf.make_row(email=f"{local}@{domain}", first=p.first, last=p.last, title=p.title,
                                          company=company, domain=domain, status="unverified", confidence=0.6,
                                          source=f"{src}:search; surname hidden{hint}; email=pattern:{pattern}"))
        return ("review", lf.make_row(first=p.first, last=p.last, title=p.title, company=company, domain=domain,
                                      status="name_only", confidence=0.5,
                                      source=f"{src}:search; surname hidden{hint}"))
    cands = lf.permutations(p.first, p.last, domain, pattern)
    how = f"guessed:{pattern or lf.pattern_order(domain)[0]}"
    return ("people", lf.make_row(email=cands[0] if cands else "", first=p.first, last=p.last, title=p.title,
                                  company=company, domain=domain, linkedin=lf.normalize_linkedin(p.linkedin),
                                  status="unverified" if cands else "name_only",
                                  confidence=0.65 if p.email_hint else 0.6,
                                  source=f"{src}:search{hint}; email={how}"))


def reveal_row(lf, domain: str, p: Person, info: dict, company: str) -> tuple[tuple[str, dict] | None, str | None]:
    """(row, learned pattern) for the best work email on the company's domain, if any."""
    first = (info.get("first") or "").strip() or p.first
    last = (info.get("last") or "").strip()
    if len(re.sub(r"[^a-z]", "", last.lower())) < 2:
        last = "" if p.surname_hidden else p.last
    title = (info.get("title") or "").strip() or p.title
    best = None
    for email, status, guess in info.get("emails") or []:
        email = email.strip().lower()
        if "not_unlocked" in email or "@" not in email or not lf.email_in_domain(email, domain) or lf.is_role(email):
            continue
        score = (0 if status in ("verified", "found") else 1, 1 if guess else 0)
        if best is None or score < best[0]:
            best = (score, email, status, guess)
    if not best:
        return None, None
    _, email, status, guess = best
    conf = 0.9 if status in ("verified", "found") and not guess else 0.75 if not guess else 0.7
    row = lf.make_row(email=email, first=first, last=last, title=title, company=company or p.company,
                      domain=domain, linkedin=lf.normalize_linkedin(p.linkedin), status="unverified",
                      confidence=conf,
                      source=f"{SOURCE.get(p.tool, p.tool + '-web')}:reveal; email={p.tool}:{status}")
    learned = None
    if not guess and first and last:
        learned = lf.infer_pattern(first, last, email.split("@", 1)[0])
    return ("people" if first and last else "review", row), learned


@dataclass
class Options:
    searches_per_day: int = SEARCHES_PER_DAY
    reveals_per_domain: int = REVEALS_PER_DOMAIN
    reveals_per_month: dict = field(default_factory=lambda: dict(REVEALS_PER_MONTH))
    refresh_days: int = 90
    spend_credits: bool = True
    budget_s: float | None = None


# --------------------------------------------------------------------------
# The pass
# --------------------------------------------------------------------------
def run(lf, out_dir, domains: list[str], opts: Options, tools: list[_Web], state, log=print,
        clock=time.monotonic) -> Result:
    from pathlib import Path
    out = Path(out_dir)
    res = Result()
    start = clock()
    existing = []
    for name in ("people.csv", "review.csv", "catchall.csv"):
        existing += lf.read_csv_rows(out / name)
    by_domain: dict[str, list[dict]] = {}
    for r in existing:
        d = (r.get("domain") or "").strip().lower()
        if d:
            by_domain.setdefault(d, []).append(r)
    seen: dict[str, set] = {}
    for d, rows in by_domain.items():
        seen[d] = {(lf.name_key(r.get("first") or ""), lf.name_key(r.get("last") or ""))
                   for r in rows if r.get("first") and r.get("last") and "*" not in r["last"]}

    def company_of(d):
        for r in by_domain.get(d, []):
            if r.get("company"):
                return r["company"]
        return lf.default_company(d)

    def out_of_time():
        return opts.budget_s is not None and clock() - start > opts.budget_s

    active = []
    for t in tools:
        try:
            t.check()
        except ProviderStop as e:
            res.stops.append(f"{t.label}: {e}")
            continue
        active.append(t)
        log(f"{t.label}: {getattr(t, 'ready_text', 'signed in')}" + (f", {t.credits} credit(s) left" if t.credits is not None else ""))

    order = sorted(domains, key=lambda d: (len(seen.get(d, ())), d))
    for i, d in enumerate(order, 1):
        if not active or out_of_time():
            break
        company = company_of(d)
        known = seen.setdefault(d, set())
        for t in list(active):
            ts = tool_state(state, t.name)
            if searched_recently(ts, d, opts.refresh_days):
                continue
            if getattr(t, "search_costs_credits", False) and (not opts.spend_credits or
                                                               (t.credits is not None and t.credits < 1)):
                # Lusha bills its search too: no free calls there, so --no-credits or 0 credits skips it.
                res.stops.append(f"{t.label}: " + ("its search costs credits; skipped with --no-credits"
                                                   if not opts.spend_credits else "no credits left this month"))
                active.remove(t)
                continue
            day = _count(ts["days"], today(), "searches")
            day_cap = min(opts.searches_per_day, getattr(t, "max_searches_per_day", opts.searches_per_day))
            if day["searches"] >= day_cap:
                res.stops.append(f"{t.label}: daily search cap ({day_cap}) reached; "
                                 "the rest waits for tomorrow")
                active.remove(t)
                continue
            month_s = _count(ts["months"], month_key(), "searches")
            month_cap = getattr(t, "max_searches_per_month", None)
            if month_cap is not None and month_s["searches"] >= month_cap:
                res.stops.append(f"{t.label}: monthly search cap ({month_cap}) reached; "
                                 "the rest waits for next month")
                active.remove(t)
                continue
            try:
                people = t.search(d, company)
            except ProviderStop as e:
                res.stops.append(f"{t.label}: {e}")
                active.remove(t)
                continue
            day["searches"] += 1
            month_s["searches"] += 1
            ts["searched"][d] = today()
            _prune_days(ts)
            res.bump(f"{t.name}_searches")
            fresh = [p for p in people if p.first and
                     (p.surname_hidden or (lf.name_key(p.first), lf.name_key(p.last)) not in known)]
            fresh.sort(key=lambda p: rank(p, lf.SENIOR_RE, lf.TITLE_RE))

            revealed = set()
            month = _count(ts["months"], month_key(), "reveals")
            cap = opts.reveals_per_month.get(t.name, 0)
            budget = 0
            if opts.spend_credits and t.credits:
                budget = max(0, min(opts.reveals_per_domain, cap - month["reveals"], t.credits))
            for p in [p for p in fresh if p.email_hint and p.id not in ts["revealed"]][:budget]:
                try:
                    info = t.reveal(p)
                except ProviderStop as e:
                    res.stops.append(f"{t.label}: {e}")
                    if t in active:
                        active.remove(t)
                    break
                ts["revealed"][p.id] = today()
                month["reveals"] += 1
                res.bump(f"{t.name}_reveals")
                row, learned = reveal_row(lf, d, p, info, company)
                if row:
                    res.new.append(row)
                    revealed.add(p.id)
                    res.bump(f"{t.name}_emails")
                    r = row[1]
                    if r.get("first") and r.get("last"):
                        known.add((lf.name_key(r["first"]), lf.name_key(r["last"])))
                if learned and not (state.pattern(d) or res.patterns.get(d)):
                    state.set_pattern(d, learned, SOURCE.get(t.name, t.name + "-web"))
                    res.patterns[d] = learned
                state.save()
                if not t.credits:
                    break

            pattern = state.pattern(d) or res.patterns.get(d)
            written = 0
            for p in fresh:
                if p.id in revealed or written >= MAX_NAMES_PER_DOMAIN:
                    continue
                k = (lf.name_key(p.first), lf.name_key(p.last))
                if not p.surname_hidden:
                    if k in known:
                        continue
                    known.add(k)
                res.new.append(name_row(lf, d, p, company, pattern))
                res.bump(f"{t.name}_names")
                written += 1
            state.save()
            log(f"[{lf.dlabel(d)}] {t.name}: {len(people)} senior people, {len(fresh)} new, "
                f"{len(revealed)} email(s) unlocked")
        log(f"PROGRESS {i}/{len(order)}")
    state.save()
    return res
