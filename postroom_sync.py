"""Copy LeadForge contacts into Postroom CRM, each marked as checked or not."""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests


def parse_source_date(raw):
    text = (raw or "").strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _domain_matches(host, blocked):
    return bool(host and blocked and (host == blocked or host.endswith("." + blocked)))


def is_ignored(address, domain, ignored_emails, ignored_domains):
    if address in ignored_emails:
        return True
    mail_domain = address.partition("@")[2]
    return any(_domain_matches(host, blocked) for host in (domain, mail_domain) for blocked in ignored_domains)


def fetch_ignored(client, origin, token, state=None):
    response = client.get(f"{origin}/api/integrations/leadforge/ignored", headers={"Authorization": f"Bearer {token}"},
                          allow_redirects=False, timeout=40)
    if response.status_code != 200:
        raise ValueError(f"Postroom returned HTTP {response.status_code} while reading the ignored list.")
    data = response.json()
    emails = {str(item).strip().lower() for item in (data.get("emails") or []) if str(item).strip()}
    domains = {str(item).strip().lower() for item in (data.get("domains") or []) if str(item).strip()}
    if state is not None:                                # what Postroom already has, and whether it wants to be left alone
        state.update(paused=bool(data.get("paused")), synced=data.get("synced") if isinstance(data.get("synced"), dict) else {})
    return emails, domains


# A heading or a department taken for a name on a website, such as "Associate Medical" or "Hope Hospitals".
NOT_A_PERSON_RE = re.compile(r"\b(hospitals?|clinics?|medical|surgery|lab|administration|coordinators?|oncologist|testimonials|foundation|surgeon|physician|non-executive|nominee|"
                             r"appointments?|improvement|department|services|institute|cent(?:er|re))\b", re.I)
# What is known about an address, from least to most. A person or address that stands in several files goes with the most.
EVIDENCE = ("dead", "unchecked", "published", "checked")
TRIED_RE = re.compile(r"tried=([^;\s]+@[^;\s]+)")


def contacts_to_send(path):
    """One entry per person and per address, the best known one."""
    rank = lambda row: EVIDENCE.index(row["evidence"])                       # noqa: E731
    people, addresses = {}, {}
    for row in sorted(all_contacts(path), key=rank, reverse=True):
        person = (row["first_name"].lower(), row["last_name"].lower(), row["source_domain"]) if row["evidence"] != "dead" else row["email"]
        if person not in people and row["email"] not in addresses:
            people[person] = addresses[row["email"]] = row
    return list(addresses.values())


def all_contacts(path):
    profiles = {}
    company_file = path.with_name("company-info.csv")
    if company_file.exists():
        with company_file.open(encoding="utf-8-sig", newline="") as source:
            profiles = {r["domain"].strip().lower(): r for r in csv.DictReader(source) if r.get("domain")}
    # published.csv: companies whose server accepts every address, so no check can confirm one, but
    # the person's own address stands on a public page. The rest of people.csv and catchall.csv is not confirmed.
    yield from _contacts(path, profiles, ("valid",), "checked")
    for name, wanted, evidence in (("published.csv", ("catchall",), "published"), ("people.csv", ("unverified", "greylist"), "unchecked"),
                                   ("catchall.csv", ("catchall",), "unchecked")):
        extra = path.with_name(name)
        if extra != path and extra.exists():
            yield from _contacts(extra, profiles, wanted, evidence)
    people = path.with_name("people.csv")
    if people.exists():                                  # addresses the mail server refused: Postroom stops using them
        with people.open(encoding="utf-8-sig", newline="") as source:
            for row in csv.DictReader(source):
                for address in TRIED_RE.findall(row.get("source") or "") if row.get("status") == "invalid" else ():
                    yield {"evidence": "dead", "email": address.lower(), "source_domain": (row.get("domain") or "").strip().lower()}


def _contacts(path, profiles, wanted, evidence):
    with path.open(encoding="utf-8-sig", newline="") as source:
        records = csv.DictReader(source)
        if not {"email", "domain", "status", "first", "last"}.issubset(records.fieldnames or []):
            raise ValueError("The verified lead export is missing required columns.")
        for row in records:
            address = (row.get("email") or "").strip().lower()
            domain = (row.get("domain") or "").strip().lower()
            first = (row.get("first") or "").strip()
            last = (row.get("last") or "").strip()
            local, _, mail_domain = address.partition("@")
            # Staff mail on another domain than the website counts only when research proved it.
            proven = "email=published" in (row.get("source") or "") or "via=research" in (row.get("source") or "")
            if row.get("status") not in wanted or not (first or last) or "*" in first or "*" in last or not local or not domain or (mail_domain != domain and not proven):
                continue
            if "; stale=closed" in (row.get("source") or ""):        # the organisation has closed
                continue
            if evidence == "unchecked" and NOT_A_PERSON_RE.search(f"{first} {last}"):
                continue
            if evidence == "published" and "email=published" not in (row.get("source") or ""):
                continue
            profile = profiles.get(domain, {})
            source_date = (row.get("found_at") or row.get("verified_at") or profile.get("checked_at") or "").strip()[:30]
            company_source_date = (profile.get("checked_at") or source_date).strip()[:30]
            yield {"evidence": evidence, "source_domain": domain, "website": profile.get("website") or domain,
                   **{field: (profile.get(field) or "")[:300] for field in ("city", "state", "country", "address")},
                   "email": address, "first_name": first[:100], "last_name": last[:100],
                   "company": (row.get("company") or domain)[:150], "title": (row.get("title") or "")[:200],
                   "linkedin": (row.get("linkedin") or "").strip()[:300],
                   "company_linkedin": (profile.get("linkedin") or "").strip()[:300],
                   "company_phone": (row.get("company_phone_e164") or row.get("company_phone") or "")[:40],
                   "source_date": source_date, "company_source_date": company_source_date}


PART = 8                            # contacts per part, at most this many on average
BATCH = 50                          # contacts per request, more only for a single larger part


def parts(contacts):
    """Contacts in fixed parts: (name, fingerprint, contacts). A contact always lands in the same part, so one
    new or changed lead means one part to send again, not the whole list."""
    n = 8
    while n * PART < len(contacts):
        n *= 2
    split = {}
    for row in contacts:
        split.setdefault(int(hashlib.sha256(row["email"].encode()).hexdigest()[:8], 16) % n, []).append(row)
    for i, rows in sorted(split.items()):
        rows.sort(key=lambda r: r["email"])
        yield f"{n}:{i}", hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(), rows


def requests_of(changed):
    """Whole parts put together into requests, so a few small changes travel in one."""
    batch, names = [], {}
    for name, fingerprint, rows in changed:
        if batch and len(batch) + len(rows) > BATCH:
            yield batch, names
            batch, names = [], {}
        batch, names = batch + rows, {**names, name: fingerprint}
    if batch:
        yield batch, names


def _send(client, url, token, body, sleep):
    """One batch. A passing server error is tried again: the import skips contacts it already has."""
    for wait in (3, 10, 30, None):
        try:
            response = client.post(url, headers={"Authorization": f"Bearer {token}"}, json=body, allow_redirects=False, timeout=40)
            code = response.status_code
        except (requests.ConnectionError, requests.Timeout):
            code = 0
        if code == 200:
            return 200, response.json()
        if wait is None or (code and code < 500):
            return code, {}
        sleep(wait)


def sync(path, origin, token, max_age_days=None, now=None, sleep=time.sleep):
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment or not token:
        raise ValueError("Postroom requires an HTTPS origin and an import credential.")
    if max_age_days is not None and max_age_days <= 0:
        raise ValueError("max_age_days must be greater than zero.")
    contacts = contacts_to_send(path)
    totals = dict(added=0, skipped=0, unchanged=0, ignored=0, outdated=0, invalid=0, companies_created=0)
    state = {}
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=max_age_days)) if max_age_days else None
    with requests.Session() as client:
        ignored_emails, ignored_domains = fetch_ignored(client, origin, token, state)
        if state["paused"]:
            return {**totals, "paused": True}
        sendable = []
        for row in contacts:
            if is_ignored(row["email"], row["source_domain"], ignored_emails, ignored_domains):
                totals["ignored"] += 1
                continue
            if cutoff is not None:
                sourced = parse_source_date(row.get("source_date"))
                if sourced is not None and sourced < cutoff:
                    totals["outdated"] += 1
                    continue
            sendable.append(row)
        changed = []
        for name, fingerprint, rows in parts(sendable):
            if state["synced"].get(name) == fingerprint:
                totals["unchanged"] += len(rows)
            else:
                changed.append((name, fingerprint, rows))
        failed = []
        for number, (rows, names) in enumerate(requests_of(changed), 1):
            code, result = _send(client, f"{origin}/api/integrations/leadforge/contacts", token, {"contacts": rows, "parts": names}, sleep)
            if code == 429:                              # close to its daily limit: tomorrow's sync goes on from here
                return {**totals, "paused": True}
            if code and 200 != code < 500:               # refused, not a hiccup: the next request would be refused too
                raise ValueError(f"Postroom returned HTTP {code} on batch {number}.")
            if code != 200:
                failed.append((number, code))
                continue
            for key in ("added", "skipped", "ignored", "invalid", "companies_created"):
                totals[key] += int(result.get(key) or 0)
        if failed:                                       # the other batches are in; the next sync brings these
            raise ValueError("Postroom returned " + ", ".join(f"HTTP {code} on batch {n}" if code else f"no answer on batch {n}" for n, code in failed) + "; the other batches were saved.")
    return totals


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Copy LeadForge contacts into Postroom CRM.")
    parser.add_argument("path", help="Path to valid.csv")
    parser.add_argument("--max-age-days", type=int, default=None, help="Skip leads sourced more than N days ago")
    args = parser.parse_args(argv)
    if args.max_age_days is None:
        raw_env = (os.environ.get("LEADFORGE_MAX_AGE_DAYS") or "").strip()
        if raw_env:
            args.max_age_days = int(raw_env)
    return args


def main(argv):
    try:
        args = _parse_args(argv[1:])
        result = sync(Path(args.path), os.environ.get("POSTROOM_URL", "").rstrip("/"),
                      os.environ.get("LEADFORGE_IMPORT_TOKEN", ""), max_age_days=args.max_age_days)
    except (ValueError, SystemExit) as error:
        if isinstance(error, SystemExit):
            return int(error.code or 1)
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, requests.RequestException):
        print("Postroom sync could not complete. Accepted batches can be retried safely.", file=sys.stderr)
        return 1
    if result.pop("paused", False):
        print("Postroom is close to its daily database limit. The rest is sent with the next sync after midnight UTC.")
    summary = [(key, value) for key, value in result.items() if key != "outdated" or value]
    print("Postroom CRM: " + ", ".join(f"{value} {key.replace('_', ' ')}" for key, value in summary))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
