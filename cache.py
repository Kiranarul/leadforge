"""Disk cache for fetched URLs. Checked before every request, so a second run over the
same sites makes no HTTP request for a URL it already has.

One gzip-compressed JSON file per URL, named by the SHA-256 of the URL. Writes are
atomic (temp file + rename), so parallel site workers never see half-written entries.
PDFs are stored as extracted text, not as the original file.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import threading
import time
from pathlib import Path


class DiskCache:
    def __init__(self, root: str | Path, max_age_days: float = 30.0) -> None:
        self.root = Path(root)          # created on the first write
        self.max_age_s = max_age_days * 86400 if max_age_days and max_age_days > 0 else None
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.root / h[:2] / f"{h}.json.gz"

    def get(self, key: str) -> dict | None:
        p = self._path(key)
        try:
            if self.max_age_s is not None and time.time() - p.stat().st_mtime > self.max_age_s:
                self._count(False)
                return None
            with gzip.open(p, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError, EOFError):
            self._count(False)
            return None
        if not isinstance(data, dict) or data.get("key") != key:
            self._count(False)
            return None
        self._count(True)
        return data

    def put(self, key: str, value: dict) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                json.dump({**value, "key": key, "stored": int(time.time())}, fh)
            os.replace(tmp, p)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _count(self, hit: bool) -> None:
        with self._lock:
            if hit:
                self.hits += 1
            else:
                self.misses += 1
