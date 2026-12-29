"""The people pass shared by the free API clients (GetProspect and Lusha, in freeapis.py).

Each client offers check / search / reveal and a live credit balance; run() drives them per
company with the same caps, dedupe, email-format learning and state:

* free allowance only: reveals stay under the live credit balance the service reports, a monthly
  cap and a per-company cap; with --no-credits only free calls are made;
* a daily (and, where set, monthly) search cap per service; a company is searched again only
  after the refresh period;
* a refusal, sign-out of the key or exhausted plan stops that service for the run;
* only work emails on the company's own domain are kept.

State lives in out/enrich-state.json (key "collect"), next to Hunter's. Version 1.6.0 removed
the browser collectors (Apollo and ContactOut web apps) that used to share this pass; their old
state entries are kept and ignored.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from enrich import ProviderStop, Result, key_id, month_key, size_tiers, today

LABEL = {"getprospect": "GetProspect", "lusha": "Lusha"}
SOURCE = {"getprospect": "getprospect", "lusha": "lusha"}      # `source` column prefix
SEARCHES_PER_DAY = 100
REVEALS_PER_DOMAIN = 3
MAX_NAMES_PER_DOMAIN = 10


@dataclass
class Person:
    tool: str
    id: str
    first: str
    last: str
    title: str = ""
    company: str = ""
    linkedin: str = ""
    email_hint: bool = False        # the service says it holds a work email for this person
    hint_label: str = ""
    surname_hidden: bool = False


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def tool_state(state, tool: str) -> dict:
    c = state.data.setdefault("collect", {})
    t = c.get(tool) if isinstance(c.get(tool), dict) else {}
    for k in ("searched", "revealed", "days", "months", "by_key"):
        if not isinstance(t.get(k), dict):
            t[k] = {}
    c[tool] = t
    return t


def key_state(ts: dict, kid: str, single_legacy: bool = False) -> dict:
    by_key = ts.setdefault("by_key", {})
    if kid not in by_key or not isinstance(by_key.get(kid), dict):
        if single_legacy and not by_key:
            days = {k: dict(v) for k, v in (ts.get("days") or {}).items() if isinstance(v, dict)}
            months = {k: dict(v) for k, v in (ts.get("months") or {}).items() if isinstance(v, dict)}
            by_key[kid] = {"days": days, "months": months}
        else:
            by_key[kid] = {"days": {}, "months": {}}
    ks = by_key[kid]
    for k in ("days", "months"):
        if not isinstance(ks.get(k), dict):
            ks[k] = {}
    return ks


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
    src = SOURCE.get(p.tool, p.tool)
    stamp = lf.utc_now()
    company = company or p.company
    if p.surname_hidden:
        f, initial = lf.name_key(p.first), lf.name_key(p.last[:1])
        local = f if pattern == "first" else (f + initial if pattern == "firstl" and initial else "")
        if local and not lf.is_role(local):
            # The company's format needs only the first name (and initial), so the hidden surname does not matter.
            return ("people", lf.make_row(email=f"{local}@{domain}", first=p.first, last=p.last, title=p.title,
                                          company=company, domain=domain, status="unverified", confidence=0.6,
                                          source=f"{src}:search; surname hidden{hint}; email=pattern:{pattern}", found_at=stamp))
        return ("review", lf.make_row(first=p.first, last=p.last, title=p.title, company=company, domain=domain,
                                      status="name_only", confidence=0.5,
                                      source=f"{src}:search; surname hidden{hint}", found_at=stamp))
    cands = lf.permutations(p.first, p.last, domain, pattern)
    how = f"guessed:{pattern or lf.pattern_order(domain)[0]}"
    return ("people", lf.make_row(email=cands[0] if cands else "", first=p.first, last=p.last, title=p.title,
                                  company=company, domain=domain, linkedin=lf.normalize_linkedin(p.linkedin),
                                  status="unverified" if cands else "name_only",
                                  confidence=0.65 if p.email_hint else 0.6,
                                  source=f"{src}:search{hint}; email={how}", found_at=stamp))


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
                      source=f"{SOURCE.get(p.tool, p.tool)}:reveal; email={p.tool}:{status}", found_at=lf.utc_now())
    learned = None
    if not guess and first and last:
        learned = lf.infer_pattern(first, last, email.split("@", 1)[0])
    return ("people" if first and last else "review", row), learned


@dataclass
class Options:
    searches_per_day: int = SEARCHES_PER_DAY
    reveals_per_domain: int = REVEALS_PER_DOMAIN
    reveals_per_month: dict = field(default_factory=dict)      # per service, e.g. {"lusha": 20}
    refresh_days: int = 90
    spend_credits: bool = True
    budget_s: float | None = None


# --------------------------------------------------------------------------
# The pass
# --------------------------------------------------------------------------
def run(lf, out_dir, domains: list[str], opts: Options, tools: list, state, log=print,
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

    per_tool_count: dict[str, int] = {}
    for t in tools:
        per_tool_count[t.name] = per_tool_count.get(t.name, 0) + 1
    seen_idx: dict[str, int] = {}
    labels: dict[int, str] = {}
    kids: dict[int, str] = {}
    active = []
    for t in tools:
        seen_idx[t.name] = seen_idx.get(t.name, 0) + 1
        lbl = f"{t.label} #{seen_idx[t.name]}" if per_tool_count[t.name] > 1 else t.label
        labels[id(t)] = lbl
        kids[id(t)] = key_id(getattr(t, "key", "") or f"{t.name}-{seen_idx[t.name]}")
        try:
            t.check()
        except ProviderStop as e:
            res.stops.append(f"{lbl}: {e}")
            continue
        active.append(t)
        log(f"{lbl}: {getattr(t, 'ready_text', 'ready')}" + (f", {t.credits} credit(s) left" if t.credits is not None else ""))

    tiers = size_tiers(out)
    order = sorted(domains, key=lambda d: (tiers.get(d.lower(), 1), len(seen.get(d, ())), d))
    for i, d in enumerate(order, 1):
        if not active or out_of_time():
            break
        company = company_of(d)
        known = seen.setdefault(d, set())
        for t in list(active):
            if t not in active:
                continue
            lbl = labels[id(t)]
            ts = tool_state(state, t.name)
            if searched_recently(ts, d, opts.refresh_days):
                continue
            if getattr(t, "search_costs_credits", False) and (not opts.spend_credits or
                                                               (t.credits is not None and t.credits < 1)):
                # Lusha bills its search too: no free calls there, so --no-credits or 0 credits skips it.
                res.stops.append(f"{lbl}: " + ("its search costs credits; skipped with --no-credits"
                                               if not opts.spend_credits else "no credits left this month"))
                active.remove(t)
                continue
            ks = key_state(ts, kids[id(t)], single_legacy=per_tool_count[t.name] == 1)
            kday = _count(ks["days"], today(), "searches")
            day_cap = min(opts.searches_per_day, getattr(t, "max_searches_per_day", opts.searches_per_day))
            if kday["searches"] >= day_cap:
                res.stops.append(f"{lbl}: daily search cap ({day_cap}) reached; "
                                 "the rest waits for tomorrow")
                active.remove(t)
                continue
            kmonth_s = _count(ks["months"], month_key(), "searches")
            month_cap = getattr(t, "max_searches_per_month", None)
            if t.credits is None:
                month_cap = getattr(t, "max_searches_without_balance", month_cap)
            if month_cap is not None and kmonth_s["searches"] >= month_cap:
                res.stops.append(f"{lbl}: monthly search cap ({month_cap}) reached; "
                                 "the rest waits for next month")
                active.remove(t)
                continue
            try:
                people = t.search(d, company)
            except ProviderStop as e:
                res.stops.append(f"{lbl}: {e}")
                active.remove(t)
                continue
            day = _count(ts["days"], today(), "searches")
            month_s = _count(ts["months"], month_key(), "searches")
            kday["searches"] += 1
            kmonth_s["searches"] += 1
            day["searches"] += 1
            month_s["searches"] += 1
            ts["searched"][d] = today()
            _prune_days(ks)
            _prune_days(ts)
            res.bump(f"{t.name}_searches")
            fresh = [p for p in people if p.first and
                     (p.surname_hidden or (lf.name_key(p.first), lf.name_key(p.last)) not in known)]
            fresh.sort(key=lambda p: rank(p, lf.SENIOR_RE, lf.TITLE_RE))

            revealed = set()
            kmonth = _count(ks["months"], month_key(), "reveals")
            month = _count(ts["months"], month_key(), "reveals")
            cap = opts.reveals_per_month.get(t.name, 0)
            budget = 0
            if opts.spend_credits and t.credits:
                budget = max(0, min(opts.reveals_per_domain, cap - kmonth["reveals"], t.credits))
            for p in [p for p in fresh if p.email_hint and p.id not in ts["revealed"]][:budget]:
                try:
                    info = t.reveal(p)
                except ProviderStop as e:
                    res.stops.append(f"{lbl}: {e}")
                    if t in active:
                        active.remove(t)
                    break
                ts["revealed"][p.id] = today()
                kmonth["reveals"] += 1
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
                    state.set_pattern(d, learned, SOURCE.get(t.name, t.name))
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
