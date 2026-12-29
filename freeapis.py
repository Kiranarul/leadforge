"""GetProspect and Lusha through their official APIs, on free-plan keys.

Both services include API access in their free plans (checked 2026-12-12 with free keys):

* GetProspect: people search by company domain is free (the free plan allows 300 search
  calls a month, 100 a day); revealing one person's email costs 1 of 50 monthly email
  credits, charged only when a valid address comes back.
* Lusha: 40 credits a month. A prospecting search costs about 1 credit per page of up to
  25 people, revealing an email 1 credit (a phone would cost 5 and is never requested).

Each client offers check / search / reveal / credits, so collect.run (the shared people pass)
drives them with the same caps, dedupe, pattern learning and state. They are
called from `leadforge.py --enrich`, next to Hunter. Keys come from
GETPROSPECT_API_KEY / LUSHA_API_KEY or the *_FILE variants, are sent only in a header and
are never logged. Only work emails on the company's domain are kept; phone numbers and
personal emails in an answer are dropped.
"""

from __future__ import annotations

import time
from urllib.parse import urlparse

from collect import Person
from enrich import ProviderStop, TIMEOUT

GP_BASE = "https://api.getprospect.com"
LUSHA_BASE = "https://api.lusha.com"
KEYS = {"getprospect": "GETPROSPECT_API_KEY", "lusha": "LUSHA_API_KEY"}
GP_SENIORITIES = ("Owner", "C-Suite", "VP", "Head", "Director")
# Lusha seniority ids from GET /v3/contacts/prospecting/filters/seniority:
# founder 10, partner 7, c-suite 9, vice president 8, director 6.
LUSHA_SENIORITY_IDS = (10, 7, 9, 8, 6)
LUSHA_PAGE_SIZE = 25                # a search is billed per page of 1-25 results, so use the full page
GP_GAP_S = 3.5                      # free search limit 20/min; this stays at about 17/min
LUSHA_GAP_S = 2.0                   # free limit 40/min, 100/day
RETRY_AFTER_MAX_S = 120
LOW_DAILY_LEFT = 3                  # stop when the daily request window is almost used


def site_domain(value: str) -> str:
    v = (value or "").strip().lower()
    if not v:
        return ""
    host = urlparse(v if "//" in v else "//" + v).hostname or ""
    return host[4:] if host.startswith("www.") else host


def same_company(found: str, domain: str) -> bool:
    found = site_domain(found)
    return bool(found) and (found == domain or found.endswith("." + domain))


def hidden(last: str) -> bool:
    return sum(c.isalpha() for c in (last or "")) < 2


class _Api:
    name = ""
    label = ""
    ready_text = "key accepted"
    gap_s = 2.0

    def __init__(self, key: str, session=None, sleep=time.sleep, clock=time.monotonic) -> None:
        if session is None:
            import requests
            session = requests.Session()
        self.key = key
        self.session = session
        self.sleep = sleep
        self.clock = clock
        self._last = -1e9
        self.calls = 0
        self.credits: int | None = None

    def _headers(self) -> dict:               # pragma: no cover (overridden)
        raise NotImplementedError

    def _pace(self) -> None:
        wait = self._last + self.gap_s - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last = self.clock()

    @staticmethod
    def _json(r) -> dict:
        try:
            d = r.json()
        except Exception:
            return {}
        return d if isinstance(d, dict) else {}

    def _request(self, method: str, url: str, body=None):
        for attempt in (1, 2):
            self._pace()
            self.calls += 1
            try:
                r = self.session.request(method, url, json=body, headers=self._headers(), timeout=TIMEOUT)
            except Exception as e:                    # never log the message: it can hold the URL
                raise ProviderStop(f"network error ({type(e).__name__})") from None
            if r.status_code == 429:
                d = self._json(r)
                code = str((d.get("payload") or {}).get("code") or d.get("message") or "").lower()
                wait = (r.headers.get("retry-after") or "").strip()
                wait_s = int(wait) if wait.isdigit() else 60
                if "month" in code or "plan" in code or "daily" in code:
                    raise ProviderStop("plan request limit reached (HTTP 429); the rest waits for the next period")
                if attempt == 1 and wait_s <= RETRY_AFTER_MAX_S:
                    self.sleep(wait_s + 1)
                    continue
                raise ProviderStop("rate limit reached (HTTP 429); the rest waits for the next run")
            if r.status_code == 401:
                raise ProviderStop("key refused (HTTP 401)")
            if r.status_code == 402:
                self.credits = 0
                raise ProviderStop("out of credits (HTTP 402)")
            if r.status_code == 403:
                raise ProviderStop("access refused (HTTP 403); check the account and its API access")
            if r.status_code >= 500:
                raise ProviderStop(f"server error (HTTP {r.status_code})")
            return r
        raise ProviderStop("rate limit reached")    # pragma: no cover


class GetProspectApi(_Api):
    name = "getprospect"
    label = "GetProspect"
    gap_s = GP_GAP_S
    max_searches_per_day = 95           # free plan: 100 requests/day; leave room for /v2/credits
    max_searches_per_month = 290        # free plan: 300/month

    def _headers(self) -> dict:
        return {"x-api-key": self.key, "Content-Type": "application/json", "Accept": "application/json"}

    def check(self) -> None:
        r = self._request("GET", GP_BASE + "/v2/credits")
        if r.status_code >= 400:
            raise ProviderStop(f"credit check failed (HTTP {r.status_code})")
        es = ((self._json(r).get("data") or {}).get("email_search") or {})
        v = es.get("available")
        self.credits = int(v) if isinstance(v, (int, float)) else None

    def search(self, domain: str, company: str) -> list[Person]:
        """Senior people at the company. Free: no credits."""
        body = {"filters": {"company": {"domain": {"include": [domain]}},
                            "person_seniority": {"include": list(GP_SENIORITIES)}},
                "enrich_email": False, "enrich_phone": False, "per_page": 25, "page": 1}
        r = self._request("POST", GP_BASE + "/v2/people/search", body)
        d = self._json(r)
        if r.status_code >= 400:
            msg = str((d.get("payload") or {}).get("code") or d.get("error") or "")[:80]
            raise ProviderStop(f"search rejected (HTTP {r.status_code})" + (f": {msg}" if msg else ""))
        out = []
        for p in d.get("data") or []:
            if not isinstance(p, dict) or not p.get("id"):
                continue
            pos = p.get("primary_position") if isinstance(p.get("primary_position"), dict) else {}
            comp = pos.get("company") if isinstance(pos.get("company"), dict) else {}
            if not same_company(str(comp.get("website") or ""), domain):
                continue
            first, last = str(p.get("first_name") or "").strip(), str(p.get("last_name") or "").strip()
            email = p.get("email") if isinstance(p.get("email"), dict) else {}
            status = str(email.get("status") or "").lower()
            out.append(Person("getprospect", str(p["id"]), first, last, str(pos.get("job_title") or "").strip(),
                              str(comp.get("name") or "").strip(), str(p.get("linkedin_url") or ""),
                              email_hint=status == "valid", hint_label="valid" if status == "valid" else "",
                              surname_hidden=hidden(last)))
        return out

    def reveal(self, person: Person) -> dict:
        """One person's email: 1 email credit, charged only when a valid address comes back."""
        body = {"data": {"id": person.id}, "enrich_email": True, "enrich_phone": False}
        for attempt in (1, 2):
            r = self._request("POST", GP_BASE + "/v2/people/enrich", body)
            d = self._json(r)
            if r.status_code >= 400:
                raise ProviderStop(f"email reveal rejected (HTTP {r.status_code})")
            data = d.get("data") if isinstance(d.get("data"), dict) else {}
            email = data.get("email") if isinstance(data.get("email"), dict) else {}
            status = str(email.get("status") or "").lower()
            wait = email.get("retry_after") or data.get("retry_after")
            if status == "searching" and attempt == 1 and isinstance(wait, (int, float)) and wait <= 30:
                self.sleep(float(wait) + 1)
                continue
            break
        if not d.get("success") or not data:
            return {"emails": []}
        addr = str(email.get("address") or "").strip()
        emails = []
        if addr and status in ("valid", "accept_all"):
            emails.append((addr, "verified" if status == "valid" else "accept_all", False))
            if status == "valid" and self.credits is not None:
                self.credits = max(0, self.credits - 1)
        # mobile_phone and other positions in the answer are ignored on purpose.
        return {"emails": emails, "first": str(data.get("first_name") or ""),
                "last": str(data.get("last_name") or ""),
                "title": str(((data.get("primary_position") or {}) if isinstance(data.get("primary_position"), dict)
                              else {}).get("job_title") or "")}


class LushaApi(_Api):
    name = "lusha"
    label = "Lusha"
    gap_s = LUSHA_GAP_S
    search_costs_credits = True
    # The live credit balance is the real limit (run() stops at 0). A search that finds nobody is
    # often free: in December 2026, 20 searches + 10 reveals used 11 credits, not 30, so a fixed cap
    # of 20 searches left 29 credits to expire. These caps only bound a run that goes wrong.
    max_searches_per_day = 40           # daily limit is 100 requests: a search plus its reveals
    max_searches_per_month = 100
    max_searches_without_balance = 20   # the balance could not be read: stay careful

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.low_daily = False

    def _headers(self) -> dict:
        return {"api_key": self.key, "Content-Type": "application/json", "Accept": "application/json"}

    def _request(self, method: str, url: str, body=None):
        r = super()._request(method, url, body)
        left = str(r.headers.get("x-daily-requests-left") or "").strip()
        if left.isdigit() and int(left) <= LOW_DAILY_LEFT:
            self.low_daily = True
        return r

    def _charge(self, d: dict) -> None:
        b = d.get("billing") if isinstance(d.get("billing"), dict) else {}
        c = b.get("creditsCharged")
        if isinstance(c, (int, float)) and self.credits is not None:
            self.credits = max(0, self.credits - int(c))
        if b.get("lowBalance") is True and self.credits is None:
            self.credits = 0

    def check(self) -> None:
        r = self._request("GET", LUSHA_BASE + "/v3/account/usage")
        if r.status_code >= 400:
            raise ProviderStop(f"usage check failed (HTTP {r.status_code})")
        d = self._json(r)
        v = (d.get("credits") or {}).get("remaining")
        self.credits = int(v) if isinstance(v, (int, float)) else None
        daily = ((d.get("rateLimits") or {}).get("daily") or {}).get("remaining")
        if isinstance(daily, (int, float)) and daily <= LOW_DAILY_LEFT:
            raise ProviderStop("daily request limit almost used; the rest waits for tomorrow")

    def search(self, domain: str, company: str) -> list[Person]:
        """Senior people with a known work email. Costs about 1 credit per page."""
        if self.low_daily:
            raise ProviderStop("daily request limit almost used; the rest waits for tomorrow")
        body = {"pagination": {"page": 0, "size": LUSHA_PAGE_SIZE},
                "filters": {"contacts": {"include": {"seniority": list(LUSHA_SENIORITY_IDS),
                                                     "existingDataPoints": ["work_email"]}},
                            "companies": {"include": {"domains": [domain]}}}}
        r = self._request("POST", LUSHA_BASE + "/v3/contacts/prospecting", body)
        d = self._json(r)
        if r.status_code >= 400:
            raise ProviderStop(f"search rejected (HTTP {r.status_code})" + (
                f": {str(d.get('message'))[:80]}" if d.get("message") else ""))
        self._charge(d)
        out = []
        for x in d.get("results") or []:
            if not isinstance(x, dict) or not x.get("id"):
                continue
            comp = x.get("company") if isinstance(x.get("company"), dict) else {}
            if not same_company(str(comp.get("domain") or ""), domain):
                continue
            first, last = str(x.get("firstName") or "").strip(), str(x.get("lastName") or "").strip()
            jt = x.get("jobTitle") if isinstance(x.get("jobTitle"), dict) else {}
            can = [c for c in x.get("canReveal") or [] if isinstance(c, dict)]
            hint = any(c.get("field") == "emails" and c.get("availability", "available") == "available" for c in can) \
                or "emails" in (x.get("has") or [])
            linkedin = str(((x.get("socialLinks") or {}) if isinstance(x.get("socialLinks"), dict) else {})
                           .get("linkedin") or "")
            out.append(Person("lusha", str(x["id"]), first, last, str(jt.get("title") or "").strip(),
                              str(comp.get("name") or "").strip(), linkedin, email_hint=hint,
                              hint_label="work" if hint else "", surname_hidden=hidden(last)))
        return out

    def reveal(self, person: Person) -> dict:
        """One person's work email (1 credit). Phones are never requested."""
        if self.low_daily:
            raise ProviderStop("daily request limit almost used; the rest waits for tomorrow")
        body = {"ids": [person.id], "reveal": ["emails"], "waterfallEnabled": False}
        r = self._request("POST", LUSHA_BASE + "/v3/contacts/enrich", body)
        d = self._json(r)
        if r.status_code >= 400:
            raise ProviderStop(f"email reveal rejected (HTTP {r.status_code})")
        self._charge(d)
        if str(d.get("status") or "").upper() in ("OUT_OF_CREDITS", "PARTIAL_OUT_OF_CREDITS"):
            self.credits = 0
        res = next((x for x in d.get("results") or [] if isinstance(x, dict) and str(x.get("id")) == person.id),
                   None)
        if res is None or res.get("error"):
            return {"emails": []}
        emails = []
        for e in res.get("emails") or []:
            if not isinstance(e, dict) or e.get("type") != "work" or not e.get("email"):
                continue                       # private and unknown-type addresses are dropped
            conf = str(e.get("confidence") or "").upper()
            emails.append((str(e["email"]), "found" if conf.startswith("A") else "likely", False))
        return {"emails": emails, "first": str(res.get("firstName") or ""), "last": str(res.get("lastName") or ""),
                "title": str(((res.get("jobTitle") or {}) if isinstance(res.get("jobTitle"), dict)
                              else {}).get("title") or "")}


CLIENTS = {"getprospect": GetProspectApi, "lusha": LushaApi}
REVEALS_PER_MONTH = {"getprospect": 50, "lusha": 40}   # the free plans' credits; the live balance is checked too
