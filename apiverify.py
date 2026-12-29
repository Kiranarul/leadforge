"""Email checks through a free verification API, for machines without port 25.

`leadforge.py --verify-pending --verify-api` asks a verification service whether an address
exists instead of talking to the company's mail server itself. That works from GitHub runners
and other clouds, where outbound port 25 is blocked, so no home PC is needed.

Service used: QuickEmailVerification (free plan: 100 checks a day, API included; checked
2026-12-16). One GET per address; the key travels in the query string, so URLs and error
texts are never logged. More services can be added to CLIENTS; they are used in order, each
until its daily allowance is spent.

What is checked, each address once (out/verify-state.json remembers): people.csv rows still
`unverified` or `greylist`, and catchall.csv rows (the SMTP check files every Microsoft 365 domain
there unprobed). The best leads go first, because the daily allowance is small:

1. companies already known to accept everything (settled without spending a check)
2. addresses that stand on a public page
3. IT and security people
4. everyone else, found addresses before guesses
5. leads whose company may have closed, or whose evidence is old

Credits are spent carefully: one answer of "accepts everything" settles the whole company
(and is remembered for 90 days), a confirmed email format is tried first for the next person
at that company, and at most MAX_CANDIDATES guesses are tried per person.

Only email addresses leave this machine: no names, titles or phone numbers are sent.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from enrich import STALE_RE, ProviderStop, is_it, key_id, today

STATE_FILE = "verify-state.json"
QEV_URL = "https://api.quickemailverification.com/v1/verify"
QEV_SANDBOX_URL = QEV_URL + "/sandbox"
KEYS = {"quickemailverification": "QUICKEMAILVERIFICATION_API_KEY"}
TIMEOUT = (5, 60)                   # the service talks to the mail server while we wait
MAX_CANDIDATES = 3                  # guesses tried per person (the SMTP check tries up to 6)
MAX_PER_DOMAIN = 25                 # people per company and run, like the SMTP check
DOMAIN_UNKNOWN_STOP = 2             # "could not tell" answers before a company is left for later
ACCEPT_ALL_DAYS = 90                # how long "this company accepts everything" is trusted
USAGE_KEEP_DAYS = 45
DEAD_REASONS = ("invalid_domain", "no_mx_record")
KIND_RANK = {"unverified": 0, "greylist": 1, "catchall": 2}


@dataclass
class Answer:
    result: str                     # valid | invalid | unknown
    reason: str = ""
    accept_all: bool = False


def _flag(v) -> bool:
    return v is True or str(v).strip().lower() == "true"


class QuickEmailVerification:
    name = "quickemailverification"
    label = "QuickEmailVerification"
    per_day = 100                   # free plan
    gap_s = 1.0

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
        self.credits: int | None = None       # what the service says is left (daily + bought)

    def _get(self, url: str, email: str):
        wait = self._last + self.gap_s - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last = self.clock()
        self.calls += 1
        try:
            r = self.session.get(url, params={"email": email, "apikey": self.key}, timeout=TIMEOUT)
        except Exception as e:                # never log the message: it holds the URL with the key
            raise ProviderStop(f"network error ({type(e).__name__})") from None
        left = str(r.headers.get("X-QEV-Remaining-Credits") or "").strip()
        if left.isdigit():
            self.credits = int(left)
        code = r.status_code
        if code == 401:
            raise ProviderStop("key refused (HTTP 401)")
        if code == 402:
            self.credits = 0
            raise ProviderStop("today's free checks are used up (HTTP 402); the rest waits for tomorrow")
        if code == 403:
            raise ProviderStop("access refused (HTTP 403): account disabled or this IP is not allowed for the key")
        if code == 429:
            raise ProviderStop("rate limit reached (HTTP 429); the rest waits for the next run")
        if code >= 500:
            raise ProviderStop(f"server error (HTTP {code})")
        return r

    @staticmethod
    def _json(r) -> dict:
        try:
            d = r.json()
        except Exception:
            return {}
        return d if isinstance(d, dict) else {}

    def _answer(self, r) -> Answer:
        if r.status_code == 400:
            return Answer("unknown", "bad_request")
        d = self._json(r)
        if r.status_code != 200 or not d:
            raise ProviderStop(f"unexpected answer (HTTP {r.status_code})")
        if not _flag(d.get("success")):
            if "credit" in str(d.get("message") or "").lower():   # the text itself is never logged
                self.credits = 0
                raise ProviderStop("today's free checks are used up; the rest waits for tomorrow")
            raise ProviderStop("the service refused the request")
        result = str(d.get("result") or "").lower()
        if result not in ("valid", "invalid"):
            result = "unknown"
        return Answer(result, str(d.get("reason") or "").lower(), _flag(d.get("accept_all")))

    def check(self) -> None:
        """Key check against the sandbox: free, no credit spent, no real address sent."""
        self._answer(self._get(QEV_SANDBOX_URL, "valid@example.com"))

    def verify(self, email: str) -> Answer:
        """One real check: 1 credit."""
        return self._answer(self._get(QEV_URL, email))


CLIENTS = {"quickemailverification": QuickEmailVerification}


# --------------------------------------------------------------------------
# State: checks used per day, addresses already asked about, known accept-all companies
# --------------------------------------------------------------------------
def email_id(email: str) -> str:
    return hashlib.sha256((email or "").strip().lower().encode("utf-8")).hexdigest()[:20]


class State:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        data = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
        if not isinstance(data, dict):
            data = {}
        self.data = {"version": 1}
        for k in ("usage", "left", "tried", "accept_all", "by_key"):
            self.data[k] = data.get(k) if isinstance(data.get(k), dict) else {}

    def _key_bucket(self, provider: str, kid: str | None, single_legacy: bool = False) -> dict | None:
        if not kid:
            return None
        pmap = self.data.setdefault("by_key", {}).setdefault(provider, {})
        if not isinstance(pmap, dict):
            pmap = {}
            self.data["by_key"][provider] = pmap
        if kid not in pmap or not isinstance(pmap.get(kid), dict):
            if single_legacy and not pmap:
                pmap[kid] = {
                    "usage": {d: u.get(provider, 0) for d, u in self.data["usage"].items()
                              if isinstance(u, dict) and isinstance(u.get(provider), int)},
                    "left": dict(self.data["left"].get(provider)) if isinstance(self.data["left"].get(provider), dict) else {},
                }
            else:
                pmap[kid] = {"usage": {}, "left": {}}
        return pmap[kid]

    def used(self, provider: str, day: str | None = None, kid: str | None = None, single_legacy: bool = False) -> int:
        if kid:
            b = self._key_bucket(provider, kid, single_legacy=single_legacy)
            v = (b["usage"] if b else {}).get(day or today(), 0)
            return v if isinstance(v, int) else 0
        u = self.data["usage"].get(day or today())
        v = u.get(provider) if isinstance(u, dict) else 0
        return v if isinstance(v, int) else 0

    def add(self, provider: str, kid: str | None = None, single_legacy: bool = False) -> None:
        d = today()
        u = self.data["usage"].setdefault(d, {})
        u[provider] = self.used(provider, d) + 1
        if kid:
            b = self._key_bucket(provider, kid, single_legacy=single_legacy)
            if b is not None:
                b["usage"][d] = int(b["usage"].get(d) or 0) + 1

    def set_left(self, provider: str, left: int, kid: str | None = None, single_legacy: bool = False) -> None:
        self.data["left"][provider] = {"date": today(), "left": left}
        if kid:
            b = self._key_bucket(provider, kid, single_legacy=single_legacy)
            if b is not None:
                b["left"] = {"date": today(), "left": left}

    def left(self, provider: str, kid: str | None = None, single_legacy: bool = False) -> int | None:
        if kid:
            b = self._key_bucket(provider, kid, single_legacy=single_legacy)
            v = b["left"] if b else None
            if isinstance(v, dict) and v.get("date") == today() and isinstance(v.get("left"), int):
                return v["left"]
            return None
        v = self.data["left"].get(provider)
        if isinstance(v, dict) and v.get("date") == today() and isinstance(v.get("left"), int):
            return v["left"]
        return None

    def tried(self, email: str) -> bool:
        return email_id(email) in self.data["tried"]

    def mark_tried(self, email: str) -> None:
        if email:
            self.data["tried"][email_id(email)] = today()

    def accepts_all(self, domain: str) -> bool:
        when = self.data["accept_all"].get(domain)
        try:
            d = datetime.strptime(str(when), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        return datetime.now(timezone.utc) - d < timedelta(days=ACCEPT_ALL_DAYS)

    def mark_accept_all(self, domain: str) -> None:
        self.data["accept_all"][domain] = today()

    def save(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=USAGE_KEEP_DAYS)).strftime("%Y-%m-%d")
        self.data["usage"] = {d: u for d, u in self.data["usage"].items() if str(d) >= cutoff}
        for pmap in self.data.get("by_key", {}).values():
            if isinstance(pmap, dict):
                for b in pmap.values():
                    if isinstance(b, dict) and isinstance(b.get("usage"), dict):
                        b["usage"] = {d: v for d, v in b["usage"].items() if str(d) >= cutoff}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------
# The check
# --------------------------------------------------------------------------
@dataclass
class Options:
    max_checks: int | None = None           # per run; None = only the daily allowances apply
    per_day: dict = field(default_factory=dict)   # provider -> daily cap override
    retry: bool = False                     # ask again about addresses asked before
    catchall: bool = True                   # also re-check catchall.csv rows
    max_candidates: int = MAX_CANDIDATES
    budget_s: float | None = None


@dataclass
class Item:
    row: dict
    kind: str                               # unverified | greylist | catchall
    email: str                              # the address in the row when the run started
    cands: list


def worth(lf, r: dict) -> tuple[int, int]:
    """(turn, order within the turn): the lower, the sooner a check is spent on this lead."""
    src = r.get("source") or ""
    if STALE_RE.search(src):
        return 3, 0
    if "email=published" in src and "email=published-old" not in src:
        return 0, 0
    if "email=reported" in src:
        return 0, 1
    if is_it(r.get("title") or ""):
        return 1, 0
    return 2, 1 if lf.GUESSED_RE.search(src) else 0


def plan(lf, people: list[dict], catchall: list[dict], state: State, opts: Options) -> list[tuple[str, list[Item]]]:
    """Rows to ask about, grouped by company and turn; a company can come back in a later turn."""
    groups: dict[tuple[str, int], list[Item]] = {}
    sources = [(people, ("unverified", "greylist"))]
    if opts.catchall:
        sources.append((catchall, ("catchall",)))
    for rows, kinds in sources:
        for r in rows:
            kind = r.get("status")
            if kind not in kinds or not r.get("email") or not r.get("domain"):
                continue
            email = r["email"].strip().lower()
            if state.tried(email) and not opts.retry:
                continue
            # Staff mail can live on another domain than the website: the check is about the mail domain.
            domain = email.rpartition("@")[2]
            m = lf.GUESSED_RE.search(r.get("source") or "")
            cands = [email]
            if m and r.get("first") and r.get("last"):
                cands += [c for c in lf.permutations(r["first"], r["last"], domain, m.group(1)) if c != email]
            turn = -1 if state.accepts_all(domain) else worth(lf, r)[0]
            groups.setdefault((domain, turn), []).append(Item(r, kind, email, cands[:max(1, opts.max_candidates)]))
    order = []
    for (domain, turn), items in groups.items():
        items.sort(key=lambda it: (KIND_RANK[it.kind], worth(lf, it.row)))
        researched = any("via=research" in (it.row.get("source") or "") for it in items)
        order.append((turn, KIND_RANK[items[0].kind], worth(lf, items[0].row), not researched, domain, items if turn < 0 else items[:MAX_PER_DOMAIN]))
    order.sort(key=lambda g: g[:5])
    return [(g[4], g[5]) for g in order]


def run(lf, out_dir: str | Path, clients: list, state: State, opts: Options, log=print) -> Counter:
    """Check pending rows through the API(s) and rewrite people/valid/catchall/new-leads atomically."""
    out = Path(out_dir)
    people = lf.read_csv_rows(out / "people.csv")
    catchall = lf.read_csv_rows(out / "catchall.csv")
    groups = plan(lf, people, catchall, state, opts)
    counts: Counter = Counter()
    start = time.monotonic()
    per_name: dict[str, int] = {}
    for c in clients:
        per_name[c.name] = per_name.get(c.name, 0) + 1
    live = list(clients)
    seen_idx: dict[str, int] = {}
    client_meta: dict[int, tuple[str, str | None, bool]] = {}
    for c in clients:
        seen_idx[c.name] = seen_idx.get(c.name, 0) + 1
        lbl = f"{c.label} #{seen_idx[c.name]}" if per_name[c.name] > 1 else c.label
        raw_k = getattr(c, "key", "") or ""
        kid = key_id(raw_k) if raw_k else None
        client_meta[id(c)] = (lbl, kid, per_name[c.name] == 1)
    stops: list[str] = []
    checks = 0
    touched: list[dict] = []
    log(f"API check: {sum(len(i) for _, i in groups)} row(s) pending across {len({d for d, _ in groups})} compan(ies).")

    def ask(email: str) -> Answer | None:
        """One check with the first service/key that still has allowance. None = nothing left to ask with."""
        nonlocal checks
        if opts.max_checks is not None and checks >= opts.max_checks:
            return None
        if opts.budget_s is not None and time.monotonic() - start >= opts.budget_s:
            return None
        while live:
            c = live[0]
            lbl, kid, single_leg = client_meta[id(c)]
            cap = opts.per_day.get(c.name, c.per_day)
            if state.used(c.name, kid=kid, single_legacy=single_leg) >= cap or c.credits == 0:
                stops.append(f"{lbl}: today's allowance of {cap} check(s) is used; the rest waits for tomorrow.")
                live.pop(0)
                continue
            try:
                a = c.verify(email)
            except ProviderStop as e:
                stops.append(f"{lbl}: {e}")
                live.pop(0)
                continue
            checks += 1
            state.add(c.name, kid=kid, single_legacy=single_leg)
            if c.credits is not None:
                state.set_left(c.name, c.credits, kid=kid, single_legacy=single_leg)
            return a
        return None

    def settle(it: Item, status: str | None) -> None:
        if status == "invalid":
            lf.mark_invalid(it.row)
        elif status:
            it.row["status"] = status
        it.row["verified_at"] = lf.utc_now()
        state.mark_tried(it.email)
        touched.append(it.row)
        counts[it.row.get("status") or "unverified"] += 1

    halted = False
    confirmed: dict[str, int] = {}                      # company -> position of the guess that was confirmed
    closed: set[str] = set()                            # no mail server, or it would not say: not asked again in this run
    try:
        for n, (domain, items) in enumerate(groups, 1):
            if halted:
                counts["not_reached"] += len(items)
                continue
            before = Counter(counts)
            if state.accepts_all(domain):               # known from an earlier run: no check spent
                for it in items:
                    settle(it, "catchall")
                items = []
            elif domain in closed:
                counts["not_reached"] += len(items)
                items = []
            hit = confirmed.get(domain)
            unknowns = 0
            for pos, it in enumerate(items):
                cands = list(it.cands)
                if hit and hit < len(cands):
                    cands.insert(0, cands.pop(hit))
                outcome = "invalid"
                for cand in cands:
                    a = ask(cand)
                    if a is None:
                        outcome = "halt"
                    elif a.result == "valid":
                        outcome = "catchall" if a.accept_all else "valid"
                        if outcome == "valid":
                            it.row["email"] = cand
                            hit = confirmed[domain] = it.cands.index(cand)
                    elif a.result == "invalid":
                        if a.reason in DEAD_REASONS:
                            outcome = "dead"
                        else:
                            continue                    # that guess does not exist: try the next
                    else:
                        outcome = "greylist" if a.reason == "temporarily_blocked" else "unknown"
                    break
                if outcome == "halt":
                    halted = True
                    counts["not_reached"] += len(items) - pos
                    break
                if outcome == "catchall":
                    state.mark_accept_all(domain)
                    for rest in items[pos:]:
                        settle(rest, "catchall")
                    break
                if outcome == "dead":                   # no mail server for this company at all
                    for rest in items[pos:]:
                        settle(rest, None)
                    counts["no_mail_server"] += 1
                    closed.add(domain)
                    break
                if outcome == "valid":
                    settle(it, "valid")
                elif outcome == "invalid":
                    settle(it, "invalid")
                elif outcome == "greylist":
                    settle(it, "greylist")
                else:
                    settle(it, None)
                    unknowns += 1
                    if unknowns >= DOMAIN_UNKNOWN_STOP:
                        counts["not_reached"] += len(items) - pos - 1
                        closed.add(domain)
                        break
            delta = counts - before
            log(f"[{lf.dlabel(domain)}] " + (", ".join(f"{k}={v}" for k, v in sorted(delta.items())) or "nothing"))
            log(f"PROGRESS {n}/{len(groups)}")
    finally:
        if touched:
            _write(lf, out, people, catchall, touched)
        state.save()
    for s in stops:
        log(s)
    counts["checks"] = checks
    return counts


def _write(lf, out: Path, people: list[dict], catchall: list[dict], touched: list[dict]) -> None:
    rows = people + catchall
    keep = [r for r in rows if r.get("status") != "catchall"]
    moved = [r for r in rows if r.get("status") == "catchall"]
    keep = sorted(lf.dedupe_rows(keep), key=lf.sort_key)
    lf.write_csv_atomic(out / "people.csv", keep)
    lf.write_csv_atomic(out / "catchall.csv", sorted(lf.dedupe_rows(moved), key=lf.sort_key))
    valid = lf.dedupe_rows(lf.read_csv_rows(out / "valid.csv") + [r for r in keep if r.get("status") == "valid"])
    lf.write_csv_atomic(out / "valid.csv", sorted(valid, key=lf.sort_key))
    new_path = out / lf.NEW_FILE
    if new_path.exists():
        updated = {lf.person_key(r): r for r in touched if r.get("first")}
        new_rows = [updated.get(lf.person_key(r), r) if r.get("first") else r for r in lf.read_csv_rows(new_path)]
        lf.write_csv_atomic(new_path, new_rows)
