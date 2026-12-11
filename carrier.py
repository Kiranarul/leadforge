"""Optional carrier lookup through numverify (free tier: 100 lookups a month, no card).

Used only with --carrier-sample, at most 100 lookups a run, for calibration: it tells
you how often "unknown" US numbers near a name really are mobiles. It is never a bulk
filter. The key comes from the NUMVERIFY_KEY environment variable and is never logged.
Each lookup sends one phone number to numverify (apilayer); see README.
"""

from __future__ import annotations

import json
import os
import threading

import phones

MAX_PER_RUN = 100
MAX_PER_DOMAIN = 10
_BIND_ORDER = {"same_node": 0, "same_block": 1, "same_document": 2}


class CarrierLookup:
    def __init__(self, key: str, limit: int, cache=None, session_factory=None, allow_http: bool = False,
                 log=print) -> None:
        self.key = key
        self.limit = max(0, min(int(limit), MAX_PER_RUN))
        self.used = 0
        self.cache = cache
        self.allow_http = allow_http
        self.log = log
        self.stopped = False
        self._lock = threading.Lock()
        self._session_factory = session_factory

    @classmethod
    def from_env(cls, limit: int, cache=None, log=print, redact=None):
        key = os.environ.get("NUMVERIFY_KEY", "").strip()
        if not key:
            log("Carrier lookup skipped: NUMVERIFY_KEY is not set.")
            return None
        if redact:
            redact(key)
        return cls(key, limit, cache, allow_http=os.environ.get("NUMVERIFY_ALLOW_HTTP", "") == "1", log=log)

    def _reserve(self) -> bool:
        with self._lock:
            if self.stopped or self.used >= self.limit:
                return False
            self.used += 1
            return True

    def _call(self, e164: str) -> dict | None:
        import requests
        session = self._session_factory() if self._session_factory else requests
        number = e164.lstrip("+")
        schemes = ["https"] + (["http"] if self.allow_http else [])
        for scheme in schemes:
            try:
                r = session.get(f"{scheme}://apilayer.net/api/validate",
                                params={"access_key": self.key, "number": number, "format": 0}, timeout=(5, 10))
                data = r.json()
            except Exception as e:                      # never log the exception text: it can hold the URL
                self.log(f"Carrier lookup failed ({type(e).__name__}).")
                return None
            err = (data or {}).get("error") if isinstance(data, dict) else None
            if err:
                code = err.get("code") if isinstance(err, dict) else None
                if code == 105 and scheme == "https":   # free plan: HTTPS not allowed
                    if not self.allow_http:
                        self.log("Carrier lookup stopped: this numverify plan refuses HTTPS. "
                                 "Set NUMVERIFY_ALLOW_HTTP=1 to allow unencrypted lookups (see README).")
                        self.stopped = True
                        return None
                    continue
                self.log(f"Carrier lookup stopped: numverify error {code}.")
                self.stopped = True
                return None
            return data if isinstance(data, dict) else None
        return None

    def lookup(self, phone: phones.Phone) -> dict | None:
        key = "numverify:" + phone.e164
        if self.cache is not None:
            hit = self.cache.get(key)
            if hit is not None:
                try:
                    return json.loads(hit.get("text") or "null")
                except ValueError:
                    pass
        if not self._reserve():
            return None
        data = self._call(phone.e164)
        if data is not None and self.cache is not None:
            self.cache.put(key, {"url": key, "status": 200, "ctype": "application/json", "text": json.dumps(data)})
        return data

    def enrich(self, records: list) -> int:
        """Look up bound numbers whose line type is unknown, strongest binding first."""
        todo = [r for r in records if r.named and r.phone.line_type == phones.UNKNOWN
                and not r.phone.carrier_checked and r.phone.phone_type not in phones.NOT_PERSONAL_TYPES]
        todo.sort(key=lambda r: _BIND_ORDER.get(r.binding, 9))
        done = 0
        seen: dict[str, dict | None] = {}
        for r in todo[:MAX_PER_DOMAIN]:
            if r.phone.e164 not in seen:
                seen[r.phone.e164] = self.lookup(r.phone)
            res = seen[r.phone.e164]
            if res is None:
                continue
            phones.apply_carrier(r.phone, res)
            done += 1
        return done
