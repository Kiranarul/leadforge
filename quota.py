"""Per-tool limits for the dashboard (`leadforge.py --quota`).

Supports one or more API keys per provider (Hunter, GetProspect, Lusha, Apollo company details,
and QuickEmailVerification). Totals are summed across all configured keys per provider, and a
non-secret per-key summary (`accounts`) reports each key's status and balance using free balance
calls only. Keys never appear in the output.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import apiverify
import collect
import companyinfo
import enrich
import freeapis

READY, EXHAUSTED, PAUSED, NO_KEY, PAID, CLOSED, ERROR = (
    "ready", "exhausted", "paused", "no_key", "paid_plan", "chrome_closed", "error")


def next_month(now: datetime | None = None) -> str:
    n = now or datetime.now(timezone.utc)
    y, m = (n.year + 1, 1) if n.month == 12 else (n.year, n.month + 1)
    return f"{y:04d}-{m:02d}-01"


def _status(has_key: bool, used: int, cap: int, left) -> str:
    if not has_key:
        return NO_KEY
    if (left is not None and left <= 0) or used >= cap:
        return EXHAUSTED
    return READY


def _as_key_list(val) -> list[str]:
    if isinstance(val, (list, tuple)):
        return [str(k).strip() for k in val if str(k).strip()]
    if isinstance(val, str) and val.strip():
        return enrich.parse_keys(val)
    return []


def _roll_status(accounts: list[dict], daily: bool = False) -> str:
    if not accounts:
        return NO_KEY
    statuses = [a["status"] for a in accounts]
    if READY in statuses:
        return READY
    if PAUSED in statuses:
        return PAUSED
    if EXHAUSTED in statuses:
        return PAUSED if daily else EXHAUSTED
    return ERROR


def _sum_opt(values: list) -> int | None:
    nums = [v for v in values if isinstance(v, (int, float))]
    return int(sum(nums)) if nums else None


def report(out_dir, keys: dict, live: bool = True, make=None) -> dict:
    """keys: provider env name -> key string or list of keys. make(name, key) builds a client (tests)."""
    now = datetime.now(timezone.utc)
    month, day = enrich.month_key(now), enrich.today()
    state = enrich.State(Path(out_dir) / enrich.STATE_FILE)          # read only, never saved here
    usage = state.data["usage"].get(month) if isinstance(state.data["usage"].get(month), dict) else {}
    resets = next_month(now)
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")

    def client(name, key):
        if make:
            return make(name, key)
        if name == "hunter":
            return enrich.Hunter(key)
        if name == "apollo":
            return companyinfo.ApolloOrg(key)
        return freeapis.CLIENTS[name](key)

    tools = []

    # Hunter: 1 credit per domain search that returns emails
    h_keys = _as_key_list(keys.get("HUNTER_API_KEY"))
    h_by_key = usage.get("by_key") if isinstance(usage.get("by_key"), dict) else {}
    h_accounts = []
    if not h_keys:
        tools.append({"name": "hunter", "label": "Hunter", "kind": "api", "unit": "searches",
                      "used": int(usage.get("hunter_credits") or 0), "cap": enrich.HUNTER_FREE_CREDITS, "left": None,
                      "resets": resets, "keys_count": 0, "keys_ready": 0,
                      "note": "Domain search: company emails and the email format", "status": NO_KEY})
    else:
        for idx, key in enumerate(h_keys, 1):
            kid = enrich.key_id(key)
            ku = h_by_key.get(kid) if isinstance(h_by_key.get(kid), dict) else None
            used = int(ku.get("hunter_credits") or 0) if ku else (int(usage.get("hunter_credits") or 0) if len(h_keys) == 1 and not h_by_key else 0)
            left = None
            st = None
            note = "Domain search: company emails and the email format"
            if live:
                try:
                    left = client("hunter", key).remaining()
                except enrich.ProviderStop as e:
                    st, note = ERROR, str(e)
            if st is None:
                st = _status(True, used, enrich.HUNTER_FREE_CREDITS, left)
            h_accounts.append({"id": kid, "label": f"#{idx}", "used": used, "cap": enrich.HUNTER_FREE_CREDITS,
                               "left": left, "status": st, "note": note})
        tools.append({
            "name": "hunter", "label": "Hunter", "kind": "api", "unit": "searches",
            "used": sum(a["used"] for a in h_accounts), "cap": enrich.HUNTER_FREE_CREDITS * len(h_accounts),
            "left": _sum_opt([a["left"] for a in h_accounts]), "resets": resets,
            "keys_count": len(h_accounts), "keys_ready": sum(1 for a in h_accounts if a["status"] == READY),
            "accounts": h_accounts if len(h_accounts) > 1 else [],
            "status": _roll_status(h_accounts),
            "note": h_accounts[0]["note"] if len(h_accounts) == 1 else f"{len(h_accounts)} keys configured; rotates automatically when one runs out",
        })

    # GetProspect and Lusha
    notes = {"getprospect": "Free people search; 1 email credit per valid email revealed",
             "lusha": "1 credit per search page and 1 per email; phones never bought"}
    for name in ("getprospect", "lusha"):
        p_keys = _as_key_list(keys.get(freeapis.KEYS[name]))
        cls = freeapis.CLIENTS[name] if isinstance(freeapis.CLIENTS[name], type) else None
        m_cap = getattr(cls, "max_searches_per_month", None)
        d_cap = getattr(cls, "max_searches_per_day", None)
        ts = (state.data.get("collect") or {}).get(name) or {}
        by_key = ts.get("by_key") if isinstance(ts.get("by_key"), dict) else {}
        if not p_keys:
            mo = (ts.get("months") or {}).get(month) or {}
            dy = (ts.get("days") or {}).get(day) or {}
            tools.append({
                "name": name, "label": collect.LABEL[name], "kind": "api", "unit": "emails",
                "used": int(mo.get("reveals") or 0), "cap": freeapis.REVEALS_PER_MONTH[name], "left": None, "resets": resets,
                "searches_month": int(mo.get("searches") or 0), "searches_month_cap": m_cap,
                "searches_today": int(dy.get("searches") or 0), "searches_day_cap": d_cap,
                "keys_count": 0, "keys_ready": 0, "note": notes[name], "status": NO_KEY,
            })
            continue
        accts = []
        for idx, key in enumerate(p_keys, 1):
            kid = enrich.key_id(key)
            ks = by_key.get(kid) if isinstance(by_key.get(kid), dict) else None
            if ks is None and len(p_keys) == 1 and not by_key:
                ks = ts
            mo = ((ks or {}).get("months") or {}).get(month) or {}
            dy = ((ks or {}).get("days") or {}).get(day) or {}
            reveals = int(mo.get("reveals") or 0)
            m_searches = int(mo.get("searches") or 0)
            d_searches = int(dy.get("searches") or 0)
            left = None
            st = None
            note = notes[name]
            if live:
                c = client(name, key)
                try:
                    c.check()
                    left = c.credits
                except enrich.ProviderStop as e:
                    left = c.credits
                    msg = str(e)
                    if "daily" in msg:
                        st, note = PAUSED, "Daily request limit almost used; runs again tomorrow"
                    elif c.credits == 0 or "credits" in msg:
                        st = EXHAUSTED
                    else:
                        st, note = ERROR, msg
            if st is None:
                st = _status(True, reveals, freeapis.REVEALS_PER_MONTH[name], left)
                if name == "lusha" and st == READY and m_cap is not None and m_searches >= m_cap:
                    st = EXHAUSTED
            accts.append({"id": kid, "label": f"#{idx}", "used": reveals, "cap": freeapis.REVEALS_PER_MONTH[name],
                          "left": left, "searches_month": m_searches, "searches_today": d_searches,
                          "status": st, "note": note})
        tools.append({
            "name": name, "label": collect.LABEL[name], "kind": "api", "unit": "emails",
            "used": sum(a["used"] for a in accts), "cap": freeapis.REVEALS_PER_MONTH[name] * len(accts),
            "left": _sum_opt([a["left"] for a in accts]), "resets": resets,
            "searches_month": sum(a["searches_month"] for a in accts),
            "searches_month_cap": m_cap * len(accts) if m_cap is not None else None,
            "searches_today": sum(a["searches_today"] for a in accts),
            "searches_day_cap": d_cap * len(accts) if d_cap is not None else None,
            "keys_count": len(accts), "keys_ready": sum(1 for a in accts if a["status"] == READY),
            "accounts": accts if len(accts) > 1 else [],
            "status": _roll_status(accts),
            "note": accts[0]["note"] if len(accts) == 1 else f"{len(accts)} keys configured; rotates automatically when one runs out",
        })

    # Apollo company details
    a_keys = _as_key_list(keys.get(companyinfo.KEY))
    org = state.data.get("apollo_org") if isinstance(state.data.get("apollo_org"), dict) else {}
    a_by_key = org.get("by_key") if isinstance(org.get("by_key"), dict) else {}
    companies = len(org.get("checked") or {}) if isinstance(org.get("checked"), dict) else 0
    if not a_keys:
        tools.append({
            "name": "apollo", "label": "Apollo (company details)", "kind": "api", "unit": "lookups today",
            "used": companyinfo.used_today(state), "cap": companyinfo.PER_DAY, "left": None, "resets": tomorrow,
            "companies": companies, "keys_count": 0, "keys_ready": 0,
            "note": "Company facts only (industry, size, address, phone); no people. Saved to company-info.csv", "status": NO_KEY,
        })
    else:
        accts = []
        for idx, key in enumerate(a_keys, 1):
            kid = enrich.key_id(key)
            ks = a_by_key.get(kid) if isinstance(a_by_key.get(kid), dict) else None
            if ks is None and len(a_keys) == 1 and not a_by_key:
                ks = org
            used = int((((ks or {}).get("days") or {}).get(day)) or 0)
            lim = (ks or {}).get("limits") if isinstance((ks or {}).get("limits"), dict) else {}
            left = max(0, lim["day_limit"] - lim["day_used"]) if (
                lim.get("date") == day and isinstance(lim.get("day_limit"), int) and isinstance(lim.get("day_used"), int)
            ) else None
            st = None
            note = "Company facts only (industry, size, address, phone); no people. Saved to company-info.csv"
            if live:
                try:
                    client("apollo", key).check()
                except enrich.ProviderStop as e:
                    st, note = ERROR, str(e)
            if st is None:
                raw_st = _status(True, used, companyinfo.PER_DAY, left)
                st = PAUSED if raw_st == EXHAUSTED else raw_st
            accts.append({"id": kid, "label": f"#{idx}", "used": used, "cap": companyinfo.PER_DAY,
                          "left": left, "status": st, "note": note})
        tools.append({
            "name": "apollo", "label": "Apollo (company details)", "kind": "api", "unit": "lookups today",
            "used": sum(a["used"] for a in accts), "cap": companyinfo.PER_DAY * len(accts),
            "left": _sum_opt([a["left"] for a in accts]), "resets": tomorrow, "companies": companies,
            "keys_count": len(accts), "keys_ready": sum(1 for a in accts if a["status"] == READY),
            "accounts": accts if len(accts) > 1 else [],
            "status": _roll_status(accts, daily=True),
            "note": accts[0]["note"] if len(accts) == 1 else f"{len(accts)} keys configured (company details only; no people)",
        })

    # Email check API (apiverify.py)
    vstate = apiverify.State(Path(out_dir) / apiverify.STATE_FILE)   # read only, never saved here
    for name, cls in apiverify.CLIENTS.items():
        v_keys = _as_key_list(keys.get(apiverify.KEYS[name]))
        if not v_keys:
            tools.append({
                "name": name, "label": cls.label + " (email check)", "kind": "api", "unit": "checks today",
                "used": vstate.used(name), "cap": cls.per_day, "left": vstate.left(name), "resets": tomorrow,
                "keys_count": 0, "keys_ready": 0,
                "note": "Checks that an address exists, without port 25. No new leads come from it", "status": NO_KEY,
            })
            continue
        accts = []
        for idx, key in enumerate(v_keys, 1):
            kid = enrich.key_id(key)
            single_leg = len(v_keys) == 1 and not (vstate.data.get("by_key") or {}).get(name)
            used = vstate.used(name, kid=kid, single_legacy=single_leg)
            left = vstate.left(name, kid=kid, single_legacy=single_leg)
            st = None
            note = "Checks that an address exists, without port 25. No new leads come from it"
            if live:
                try:
                    (make(name, key) if make else cls(key)).check()
                except enrich.ProviderStop as e:
                    st, note = ERROR, str(e)
            if st is None:
                raw_st = _status(True, used, cls.per_day, left)
                st = PAUSED if raw_st == EXHAUSTED else raw_st
            accts.append({"id": kid, "label": f"#{idx}", "used": used, "cap": cls.per_day,
                          "left": left, "status": st, "note": note})
        tools.append({
            "name": name, "label": cls.label + " (email check)", "kind": "api", "unit": "checks today",
            "used": sum(a["used"] for a in accts), "cap": cls.per_day * len(accts),
            "left": _sum_opt([a["left"] for a in accts]), "resets": tomorrow,
            "keys_count": len(accts), "keys_ready": sum(1 for a in accts if a["status"] == READY),
            "accounts": accts if len(accts) > 1 else [],
            "status": _roll_status(accts, daily=True),
            "note": accts[0]["note"] if len(accts) == 1 else f"{len(accts)} keys configured; rotates automatically daily",
        })

    return {"version": 1, "checked": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "month": month, "tools": tools}
