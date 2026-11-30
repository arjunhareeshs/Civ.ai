"""On-disk response cache (SQLite). The same request twice costs one API call."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CacheHit:
    text: str
    model: str


class ResponseCache:
    def __init__(self, path: Path, ttl_s: int, enabled: bool = True):
        self.enabled = enabled
        self._ttl = ttl_s
        self._db: sqlite3.Connection | None = None
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS responses ("
                "key TEXT PRIMARY KEY, text TEXT NOT NULL, model TEXT NOT NULL, created REAL NOT NULL)"
            )
            self._db.commit()

    @staticmethod
    def make_key(**parts: object) -> str:
        blob = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key: str) -> CacheHit | None:
        if self._db is None:
            return None
        row = self._db.execute(
            "SELECT text, model, created FROM responses WHERE key = ?", (key,)
        ).fetchone()
        if row is None or time.time() - row[2] > self._ttl:
            return None
        return CacheHit(text=row[0], model=row[1])

    def put(self, key: str, text: str, model: str) -> None:
        if self._db is None:
            return
        self._db.execute(
            "INSERT OR REPLACE INTO responses (key, text, model, created) VALUES (?, ?, ?, ?)",
            (key, text, model, time.time()),
        )
        self._db.commit()
