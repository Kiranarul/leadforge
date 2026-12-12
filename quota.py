"""Per-tool limits for the dashboard (`leadforge.py --quota`).

For every lead source it reports whether it can run, what LeadForge used this calendar month
(from out/enrich-state.json) and, where the tool offers a free balance call, what the tool
itself says is left. Balance calls used: Hunter `/account`, GetProspect `/v2/credits`,
Lusha `/v3/account/usage` (counts as 1 of Lusha's 100 daily requests). Nothing is searched or
revealed and no credit is spent. The browser collectors only get a local check of whether the
collector Chrome is open. Keys never appear in the output.
"""

from __future__ import annotations

import socket
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import collect
import enrich
import freeapis

# status values understood by the dashboard
READY, EXHAUSTED, PAUSED, NO_KEY, PAID, CLOSED, ERROR = (
    "ready", "exhausted", "paused", "no_key", "paid_plan", "chrome_closed", "error")


def next_month(now: datetime | None = None) -> str:
    n = now or datetime.now(timezone.utc)
    y, m = (n.year + 1, 1) if n.month == 12 else (n.year, n.month + 1)
    return f"{y:04d}-{m:02d}-01"


def chrome_open(cdp_url: str) -> bool:
    u = urlparse(cdp_url)
    try:
        with socket.create_connection((u.hostname or "127.0.0.1", u.port or 9222), timeout=1.5):
            return True
    except OSError:
        return False


def _status(key: bool, used: int, cap: int, left) -> str:
    if not key:
        return NO_KEY
    if (left is not None and left <= 0) or used >= cap:
        return EXHAUSTED
    return READY


def report(out_dir, keys: dict, cdp_url: str = collect.DEFAULT_CDP, live: bool = True,
           make=None, chrome=None) -> dict:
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

    # Apollo API: free keys are refused on people calls (checked 2026-12-12)
    key = keys.get("APOLLO_API_KEY", "")
    tools.append({"name": "apollo", "label": "Apollo API", "kind": "api", "unit": "credits",
                  "used": int(usage.get("apollo_credits") or 0), "cap": enrich.APOLLO_FREE_CREDITS, "left": None,
                  "resets": resets, "status": PAID if key else NO_KEY,
                  "note": "The free plan's API refuses people calls; works only on a paid plan"})

    # Browser collectors (opt-in on the dashboard)
    up = chrome_open(cdp_url) if chrome is None else chrome
    for name in collect.TOOLS:
        reveals, m_searches, d_searches = coll(name)
        cap = collect.REVEALS_PER_MONTH[name]
        st = EXHAUSTED if reveals >= cap else READY if up else CLOSED
        tools.append({"name": name + "-web", "label": collect.LABEL[name] + " (browser)", "kind": "browser",
                      "unit": "unlocks", "used": reveals, "cap": cap, "left": None, "resets": resets,
                      "searches_today": d_searches, "searches_day_cap": collect.SEARCHES_PER_DAY,
                      "status": st, "note": "Your signed-in account in the collector Chrome; opt-in per run"})
    return {"version": 1, "checked": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "month": month, "tools": tools}
