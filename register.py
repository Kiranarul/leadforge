"""New contacts from the US register of healthcare providers (NPPES NPI Registry).

The register is a free public API of the US government, without a key. Every organisation in it
names one "authorized official" with a job title and a telephone number. This module walks the
states and care types that fit, keeps decision-makers whose record is recent, and appends the new
ones to out/register.csv until the day's target is reached. The register has no email addresses
and no websites; research.py asks for those.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

URL = "https://npiregistry.cms.hhs.gov/api/"
FIELDS = ["found_at", "company", "type", "city", "state", "first", "last", "title", "phone", "sites", "updated", "npi", "source_url", "website", "status"]
FILE, STATE_FILE = "register.csv", "register-state.json"
KEEP_ROWS = 6000                    # newest rows shown; older ones move to a monthly archive file
PAGE, PAGES = 200, 5                # the API serves at most 1,000 records per question
GAP_S = 0.4
FRESH_YEARS = 3
# Regions of the daily lead run first, then the other states by population.
STATES = ("NY MA IL TX CA PA GA WA FL DC AZ CO MN OH NC MI NJ VA TN IN MO MD WI SC AL LA KY OR OK CT UT IA NV AR MS KS NM NE ID WV HI NH ME MT RI DE SD ND AK VT WY").split()
TYPES = {"General Acute Care Hospital": "Hospital", "Federally Qualified Health Center": "Community health centre", "Psychiatric Hospital": "Psychiatric hospital",
         "Ambulatory Surgical": "Surgery centre", "Clinical Medical Laboratory": "Medical laboratory", "Radiology": "Imaging centre",
         "Skilled Nursing Facility": "Nursing facility", "Rehabilitation Hospital": "Rehabilitation hospital", "Mental Health": "Mental health provider", "Home Health": "Home care provider"}
SMALL_TYPES = {"Mental Health", "Home Health"}      # mostly tiny: kept only with two or more sites
ROLES = [(1, r"\b(CIO|CISO|CTO|CHIEF INFORMATION|CHIEF TECH|INFORMATION (TECH|SEC|SYS)|IT (DIRECTOR|MANAGER))"), (2, r"\b(COMPLIANCE|PRIVACY|RISK)\b"),
         (3, r"\b(COO|CHIEF OPERATING|OPERATIONS)\b"),
         (4, r"\b(CEO|CHIEF EXECUTIVE|PRESIDENT|EXECUTIVE DIRECTOR|MANAGING (MEMBER|PARTNER|DIRECTOR)|OWNER|FOUNDER|PRINCIPAL)\b"),
         (5, r"\b(CFO|CHIEF FINANCIAL|CAO|CHIEF ADMIN|CHIEF|ADMINISTRATOR|SVP|EVP|VP|VICE PRESIDENT|FINANCE)\b")]
NOT_ROLE = re.compile(r"\b(AR|RCM|ACCOUNTS?|BILLING|ENROLL|CREDENTIAL|REIMBURSE|REVENUE|PATIENT FINANCIAL|PAYER|PROVIDER|ASSISTANT|ASST|SECRETARY|COORDINATOR|CLERK|"
                      r"SPECIALIST|MEDICARE|LICENS|MANAGED CARE|CONTRACT|PHARMACY|SOCIAL WORKER|PRACTITIONER|LEGAL|TAX)")
TINY = re.compile(r"OWNER|MEMBER|CHIROPRACT|DENTIST|PHYSICIAN|THERAPIST|FOUNDER|PRINCIPAL|PARTNER")
GOVERNMENT = re.compile(r"\b(COUNTY|CITY OF|STATE OF|DEPARTMENT|DEPT|VETERANS|US ARMY|NAVY)\b")
_ACRONYM = re.compile(r"\b(Ceo|Coo|Cfo|Cio|Ciso|Cto|Cao|Vp|Svp|Evp|It|Hr)\b")
_SUFFIX = re.compile(r"\b(the|inc|incorporated|llc|pllc|pc|pa|corp|corporation|company|co|ltd|lp|llp)\b|[^a-z0-9]")


def org_key(name: str) -> str:
    return _SUFFIX.sub("", re.sub(r"[.,]", "", (name or "").lower()))


def _norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "").upper().replace(".", "").strip())


def role_rank(title: str) -> int:
    """1 = IT or security ... 5 = finance and administration; 0 = not a decision-maker."""
    t = _norm(title)
    return 0 if NOT_ROLE.search(t) else next((n for n, p in ROLES if re.search(p, t)), 0)


def pick(records: list[tuple[str, dict]], today: date | None = None) -> list[dict]:
    """One lead per official: active, recent, a decision-maker, and not a one-person practice."""
    oldest = str((today or date.today()).year - FRESH_YEARS)
    people: dict[tuple, list] = {}
    for kind, x in records:
        b = x.get("basic") or {}
        title = _norm(b.get("authorized_official_title_or_position"))
        first, last = _norm(b.get("authorized_official_first_name")), _norm(b.get("authorized_official_last_name"))
        phone = re.sub(r"\D", "", str(b.get("authorized_official_telephone_number") or ""))
        rank = role_rank(title)
        if (b.get("status") != "A" or not rank or len(first) < 2 or len(last) < 2 or len(phone) != 10
                or (b.get("last_updated") or "")[:4] < oldest or GOVERNMENT.search(_norm(b.get("organization_name")))):
            continue
        people.setdefault((first, last), []).append((rank, kind, title, phone, x))
    out = []
    for (first, last), hits in people.items():
        sites = len({h[4].get("number") for h in hits})
        hits.sort(key=lambda h: (h[0], -int(re.sub(r"\D", "", h[4]["basic"].get("last_updated") or "0") or 0)))
        rank, kind, title, phone, x = hits[0]
        if sites == 1 and (kind in SMALL_TYPES or TINY.search(title)):
            continue
        place = next((a for a in x.get("addresses") or [] if a.get("address_purpose") == "LOCATION"), {})
        out.append({"company": re.sub(r"\s+", " ", x["basic"].get("organization_name") or "").strip(), "type": TYPES.get(kind, kind),
                    "city": str(place.get("city") or "").title(), "state": place.get("state") or "", "first": first.title(), "last": last.title(),
                    "title": _ACRONYM.sub(lambda m: m[0].upper(), title.title()), "phone": f"+1{phone}", "sites": str(sites), "updated": x["basic"].get("last_updated") or "",
                    "npi": str(x.get("number") or ""), "source_url": f"https://npiregistry.cms.hhs.gov/provider-view/{x.get('number')}", "website": "", "status": "new", "_rank": rank, "_also": trading_names(x)})
    out.sort(key=lambda r: (r["_rank"] > 3, -min(int(r["sites"]), 5), r["_rank"], r["company"]))
    return out


def trading_names(x: dict) -> list[str]:
    """The names on the door: what the register lists as "Doing Business As" or as another name in use."""
    own = org_key((x.get("basic") or {}).get("organization_name") or "")
    got = [re.sub(r"\s+", " ", str(n.get("organization_name") or "")).strip()[:120] for n in x.get("other_names") or [] if str(n.get("code")) in ("3", "5")]
    return [n for n in dict.fromkeys(got) if org_key(n) and org_key(n) != own][:2]


def wants_website(r: dict) -> bool:
    """Large enough to be worth a question about its website."""
    return not r["website"] and (r["type"] in ("Hospital", "Community health centre", "Psychiatric hospital", "Rehabilitation hospital") or int(r["sites"] or 0) >= 3)


def known_names(out_dir) -> dict[str, list]:
    try:
        return json.loads((Path(out_dir) / STATE_FILE).read_text(encoding="utf-8")).get("names") or {}
    except (OSError, ValueError):
        return {}


def ask_names(session, rows: list[dict], names: dict, budget_s: float = 60) -> int:
    """Trading names of rows that were stored without them, a part of the list in each run."""
    started, asked = time.monotonic(), 0
    for r in rows:
        if r["npi"] in names or not r["npi"] or not wants_website(r):
            continue
        if time.monotonic() - started > budget_s:
            break
        try:
            got = session.get(URL, params={"version": "2.1", "number": r["npi"]}, timeout=20)
            found = got.json().get("results") or [] if got.status_code == 200 else None
        except (requests.RequestException, ValueError):
            found = None
        if found is None:                # the register is busy: the next run goes on here
            break
        names[r["npi"]] = trading_names(found[0]) if found else []
        asked += 1
        time.sleep(GAP_S / 2)
    return asked


def lead_key(r: dict) -> str:
    return f"{r['first']}|{r['last']}|{r['phone'][-10:]}".lower()


def fetch(session, state: str, kind: str) -> list[dict]:
    rows = []
    for n in range(PAGES):
        for attempt in (0, 1):
            try:
                r = session.get(URL, params={"version": "2.1", "enumeration_type": "NPI-2", "state": state, "taxonomy_description": kind, "limit": PAGE, "skip": n * PAGE}, timeout=30)
                got = r.json().get("results") or [] if r.status_code == 200 else None
            except (requests.RequestException, ValueError):
                got = None
            if got is not None:
                break
            time.sleep(3)
        if got is None:
            raise RuntimeError("the US register did not answer")
        rows += got
        time.sleep(GAP_S)
        if len(got) < PAGE:
            break
    return rows


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return [{k: r.get(k) or "" for k in FIELDS} for r in csv.DictReader(fh)]


def write_rows(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, FIELDS, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        # A cell that starts like a formula would run when the file is opened in Excel.
        w.writerows([{k: ("'" + v if v and v[0] in "=@-" or (v[:1] == "+" and k != "phone") else v) for k, v in ((k, str(r.get(k, ""))) for k in FIELDS)} for r in rows])
    os.replace(tmp, path)


def run(out_dir, target: int = 500, session=None, budget_s: float = 420, ignored_names=(), now=None, names_budget_s: float = 60) -> Counter:
    out = Path(out_dir)
    now = now or datetime.now(timezone.utc)
    stamp = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    day = (now + timedelta(hours=5, minutes=30)).date().isoformat()       # the working day, in India time
    try:
        state = json.loads((out / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    rows = read_rows(out / FILE)
    seen = set(state.get("seen") or []) | {lead_key(r) for r in rows}
    todays = state.get("today", 0) if state.get("day") == day else 0
    slices = [(s, k) for s in STATES for k in TYPES]
    pos = int(state.get("next", 0)) % len(slices)
    counts: Counter = Counter()
    spare = [r for r in state.get("spare") or [] if lead_key(r) not in seen]      # found on an earlier day, over that day's target
    session = session or requests.Session()
    started, skip = time.monotonic(), set(ignored_names)
    fresh: list[dict] = []
    per_org: Counter = Counter()
    per_phone: Counter = Counter()

    def take(leads):
        left = []
        for r in leads:
            k = lead_key(r)
            if k in seen or org_key(r["company"]) in skip:
                continue
            if todays + len(fresh) >= target:
                left.append(r)
                continue
            if per_org[org_key(r["company"])] >= 2 or per_phone[r["phone"]] >= 2:
                continue
            per_org[org_key(r["company"])] += 1
            per_phone[r["phone"]] += 1
            seen.add(k)
            fresh.append({**r, "found_at": stamp})
        return left

    spare = take(spare)
    asked = 0
    while todays + len(fresh) < target and asked < len(slices) and time.monotonic() - started < budget_s:
        st, kind = slices[pos]
        try:
            records = fetch(session, st, kind)
        except RuntimeError as e:
            print(f"US register: stopped early, {e}.")
            break
        counts["records"] += len(records)
        spare += take(pick([(kind, x) for x in records], now.date()))
        pos, asked = (pos + 1) % len(slices), asked + 1
    rows = fresh + rows
    if len(rows) > KEEP_ROWS:
        for month, old in _by_month(rows[KEEP_ROWS:]).items():
            path = out / f"register-{month}.csv"
            write_rows(path, old + read_rows(path))
        rows = rows[:KEEP_ROWS]
    write_rows(out / FILE, rows)
    names = {r["npi"]: (state.get("names") or {})[r["npi"]] for r in rows if r["npi"] in (state.get("names") or {})}
    names.update({r["npi"]: r["_also"] for r in fresh if "_also" in r})
    counts["names"] = ask_names(session, rows, names, names_budget_s)
    for r in spare:
        r.pop("_rank", None)
    (out / STATE_FILE).write_text(json.dumps({"next": pos, "day": day, "today": todays + len(fresh), "seen": sorted(seen), "spare": spare[:4000], "names": names}, ensure_ascii=False) + "\n", encoding="utf-8")
    counts.update(new=len(fresh), today=todays + len(fresh), questions=asked, spare=len(spare[:4000]))
    return counts


def _by_month(rows):
    out: dict[str, list] = {}
    for r in rows:
        out.setdefault((r["found_at"] or "older")[:7], []).append(r)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default="out")
    ap.add_argument("--target", type=int, default=500, help="new contacts a day")
    a = ap.parse_args(argv)
    c = run(a.out, max(0, a.target))
    print(f"US register: {c['new']} new contact(s), {c['today']} today, from {c['records']} record(s); {c['spare']} kept for the next days, {c['names']} trading name(s) looked up.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
