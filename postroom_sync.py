"""Copy verified LeadForge contacts into Postroom CRM."""

import csv
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests


def verified_contacts(path):
    profiles = {}
    company_file = path.with_name("company-info.csv")
    if company_file.exists():
        with company_file.open(encoding="utf-8-sig", newline="") as source:
            profiles = {r["domain"].strip().lower(): r for r in csv.DictReader(source)}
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
            if row.get("status") != "valid" or not (first or last) or not local or not domain or mail_domain != domain:
                continue
            profile = profiles.get(domain, {})
            yield {"source_domain": domain, "website": profile.get("website") or domain,
                   **{field: (profile.get(field) or "")[:300] for field in ("city", "state", "country", "address")},
                   "email": address, "first_name": first[:100], "last_name": last[:100],
                   "company": (row.get("company") or domain)[:150], "title": (row.get("title") or "")[:200],
                   "company_phone": (row.get("company_phone_e164") or row.get("company_phone") or "")[:40]}


def sync(path, origin, token):
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment or not token:
        raise ValueError("Postroom requires an HTTPS origin and an import credential.")
    contacts = list({row["email"]: row for row in verified_contacts(path)}.values())
    totals = dict(added=0, skipped=0, invalid=0, companies_created=0)
    with requests.Session() as client:
        for index in range(0, len(contacts), 100):
            response = client.post(f"{origin}/api/integrations/leadforge/contacts", headers={"Authorization": f"Bearer {token}"},
                                   json={"contacts": contacts[index:index + 100]}, allow_redirects=False, timeout=40)
            if response.status_code != 200:
                raise ValueError(f"Postroom returned HTTP {response.status_code} on batch {index // 100 + 1}.")
            result = response.json()
            for key in totals:
                totals[key] += int(result[key])
    return totals


def main(argv):
    try:
        result = sync(Path(argv[1]), os.environ.get("POSTROOM_URL", "").rstrip("/"), os.environ.get("LEADFORGE_IMPORT_TOKEN", ""))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, IndexError, KeyError, TypeError, requests.RequestException):
        print("Postroom sync could not complete. Accepted batches can be retried safely.", file=sys.stderr)
        return 1
    print("Postroom CRM: " + ", ".join(f"{value} {key.replace('_', ' ')}" for key, value in result.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
