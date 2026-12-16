"""Per-tool limits for the dashboard (`leadforge.py --quota`).

For every lead source it reports whether it can run, what LeadForge used this calendar month
(from out/enrich-state.json) and, where the tool offers a free balance call, what the tool
itself says is left. Balance calls used: Hunter `/account`, GetProspect `/v2/credits`,
Lusha `/v3/account/usage` (counts as 1 of Lusha's 100 daily requests), Apollo `/auth/health`
(key check only; what is left today comes from the headers of the last run's lookups). Nothing
is searched, looked up or revealed and no credit is spent. Keys never appear in the output.

Apollo's people API row was removed in 1.5.0 (its free plan refuses people calls) and the browser
collector rows (apollo-web, contactout-web) in 1.6.0. Since 1.7.0 the "apollo" row is Apollo's
free company lookup (companyinfo.py), counted per day. PAID and CLOSED stay in the status list
because the dashboard still knows the values.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import apiverify
import collect
import companyinfo
import enrich
import freeapis

# status values understood by the dashboard
READY, EXHAUSTED, PAUSED, NO_KEY, PAID, CLOSED, ERROR = (
    "ready", "exhausted", "paused", "no_key", "paid_plan", "chrome_closed", "error")


def next_month(now: datetime | None = None) -> str:
    n = now or datetime.now(timezone.utc)
    y, m = (n.year + 1, 1) if n.month == 12 else (n.year, n.month + 1)
    return f"{y:04d}-{m:02d}-01"


def _status(key: bool, used: int, cap: int, left) -> str:
    if not key:
        return NO_KEY
    if (left is not None and left <= 0) or used >= cap:
        return EXHAUSTED
    return READY


def report(out_dir, keys: dict, live: bool = True, make=None) -> dict:
    """keys: provider env name -> key ('' when missing). make(name, key) builds a client (tests)."""
    now = datetime.now(timezone.utc)
    month, day = enrich.month_key(now), enrich.today()
    state = enrich.State(Path(out_dir) / enrich.STATE_FILE)          # read only, never saved here
    usage = state.data["usage"].get(month) if isinstance(state.data["usage"].get(month), dict) else {}
    resets = next_month(now)

    def client(name, key):
        if make:
            return make(name, key)
        if name == "hunter":
            return enrich.Hunter(key)
        if name == "apollo":
            return companyinfo.ApolloOrg(key)
        return freeapis.CLIENTS[name](key)

    def coll(name):
        ts = (state.data.get("collect") or {}).get(name) or {}
        mo = (ts.get("months") or {}).get(month) or {}
        dy = (ts.get("days") or {}).get(day) or {}
        return int(mo.get("reveals") or 0), int(mo.get("searches") or 0), int(dy.get("searches") or 0)

    tools = []

    # Hunter: 1 credit per domain search that returns emails
    key = keys.get("HUNTER_API_KEY", "")
    t = {"name": "hunter", "label": "Hunter", "kind": "api", "unit": "searches",
         "used": int(usage.get("hunter_credits") or 0), "cap": enrich.HUNTER_FREE_CREDITS, "left": None,
         "resets": resets, "note": "Domain search: company emails and the email format"}
    if key and live:
        try:
            t["left"] = client("hunter", key).remaining()
        except enrich.ProviderStop as e:
            t["status"], t["note"] = ERROR, str(e)
    t.setdefault("status", _status(bool(key), t["used"], t["cap"], t["left"]))
    tools.append(t)

    # GetProspect and Lusha (API, state kept by collect.run)
    notes = {"getprospect": "Free people search; 1 email credit per valid email revealed",
             "lusha": "1 credit per search page and 1 per email; phones never bought"}
    for name in ("getprospect", "lusha"):
        key = keys.get(freeapis.KEYS[name], "")
        cls = freeapis.CLIENTS[name] if isinstance(freeapis.CLIENTS[name], type) else None
        reveals, m_searches, d_searches = coll(name)
        t = {"name": name, "label": collect.LABEL[name], "kind": "api", "unit": "emails",
             "used": reveals, "cap": freeapis.REVEALS_PER_MONTH[name], "left": None, "resets": resets,
             "searches_month": m_searches, "searches_month_cap": getattr(cls, "max_searches_per_month", None),
             "searches_today": d_searches, "searches_day_cap": getattr(cls, "max_searches_per_day", None),
             "note": notes[name]}
        if key and live:
            c = client(name, key)
            try:
                c.check()
                t["left"] = c.credits
            except enrich.ProviderStop as e:
                t["left"] = c.credits
                msg = str(e)
                if "daily" in msg:
                    t["status"], t["note"] = PAUSED, "Daily request limit almost used; runs again tomorrow"
                elif c.credits == 0 or "credits" in msg:
                    t["status"] = EXHAUSTED
                else:
                    t["status"], t["note"] = ERROR, msg
        st = _status(bool(key), t["used"], t["cap"], t["left"])
        if name == "lusha" and st == READY and t["searches_month_cap"] is not None \
                and m_searches >= t["searches_month_cap"]:
            st = EXHAUSTED
        t.setdefault("status", st)
        tools.append(t)

    # Apollo company details: free lookups, limited per day (no people, no credits)
    key = keys.get(companyinfo.KEY, "")
    org = state.data.get("apollo_org") if isinstance(state.data.get("apollo_org"), dict) else {}
    lim = org.get("limits") if isinstance(org.get("limits"), dict) else {}
    left = None
    if lim.get("date") == day and isinstance(lim.get("day_limit"), int) and isinstance(lim.get("day_used"), int):
        left = max(0, lim["day_limit"] - lim["day_used"])
    t = {"name": "apollo", "label": "Apollo (company details)", "kind": "api", "unit": "lookups today",
         "used": companyinfo.used_today(state), "cap": companyinfo.PER_DAY, "left": left,
         "resets": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
         "companies": len(org.get("checked") or {}) if isinstance(org.get("checked"), dict) else 0,
         "note": "Company facts only (industry, size, address, phone); no people. Saved to company-info.csv"}
    if key and live:
        try:
            client("apollo", key).check()
        except enrich.ProviderStop as e:
            t["status"], t["note"] = ERROR, str(e)
    st = _status(bool(key), t["used"], t["cap"], t["left"])
    t.setdefault("status", PAUSED if st == EXHAUSTED else st)       # a daily limit: back tomorrow
    tools.append(t)

    # Email check API (apiverify.py): free checks per day; the key check uses the free sandbox
    vstate = apiverify.State(Path(out_dir) / apiverify.STATE_FILE)   # read only, never saved here
    for name, cls in apiverify.CLIENTS.items():
        key = keys.get(apiverify.KEYS[name], "")
        t = {"name": name, "label": cls.label + " (email check)", "kind": "api", "unit": "checks today",
             "used": vstate.used(name), "cap": cls.per_day, "left": vstate.left(name),
             "resets": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
             "note": "Checks that an address exists, without port 25. No new leads come from it"}
        if key and live:
            try:
                (make(name, key) if make else cls(key)).check()
            except enrich.ProviderStop as e:
                t["status"], t["note"] = ERROR, str(e)
        st = _status(bool(key), t["used"], t["cap"], t["left"])
        t.setdefault("status", PAUSED if st == EXHAUSTED else st)   # a daily limit: back tomorrow
        tools.append(t)

    return {"version": 1, "checked": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "month": month, "tools": tools}
