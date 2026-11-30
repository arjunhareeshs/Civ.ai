"""Monthly credit guard for the search API, persisted to disk so restarts don't reset it.

Tavily's free plan is 1,000 credits/month; we stop well before that (TAVILY_MONTHLY_CREDITS).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from ..registry import ToolError


class CreditGuard:
    def __init__(self, state_file: Path, monthly_limit: int):
        self._file = state_file
        self._limit = monthly_limit

    @staticmethod
    def _month() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def _load(self) -> dict:
        try:
            s = json.loads(self._file.read_text("utf-8"))
        except (FileNotFoundError, ValueError):
            s = {}
        return s if s.get("month") == self._month() else {"month": self._month(), "used": 0}

    def remaining(self) -> int:
        return max(0, self._limit - self._load()["used"])

    def reserve(self, credits: int) -> None:
        s = self._load()
        if s["used"] + credits > self._limit:
            raise ToolError("quota", f"monthly search budget used ({s['used']}/{self._limit})")
        s["used"] += credits
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(s), "utf-8")
        os.replace(tmp, self._file)
