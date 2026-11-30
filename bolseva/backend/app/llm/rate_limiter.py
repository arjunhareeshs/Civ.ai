"""Local credit guard: per-model requests-per-minute and requests-per-day caps.

The daily count is saved to disk, so restarting the server or re-running tests does not
reset it. Gemini's free-tier daily quota resets at midnight Pacific time, so we do too.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .types import BudgetExceededError

QUOTA_TZ = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True)
class Limits:
    rpm: int
    rpd: int


class UsageGuard:
    def __init__(self, state_file: Path, limits: dict[str, Limits], max_wait_s: float = 2.0):
        self._file = state_file
        self._limits = limits
        self._max_wait = max_wait_s
        self._minute: dict[str, deque[float]] = {m: deque() for m in limits}
        self._lock = asyncio.Lock()
        self._state = self._load()

    # -- persistence ---------------------------------------------------------

    @staticmethod
    def _today() -> str:
        return datetime.now(QUOTA_TZ).date().isoformat()

    def _fresh(self) -> dict:
        return {"day": self._today(), "counts": {}, "exhausted": []}

    def _load(self) -> dict:
        try:
            state = json.loads(self._file.read_text("utf-8"))
        except (FileNotFoundError, ValueError):
            return self._fresh()
        return state if state.get("day") == self._today() else self._fresh()

    def _save(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state), "utf-8")
        os.replace(tmp, self._file)  # atomic: a crash never leaves a half-written file

    # -- queries -------------------------------------------------------------

    def remaining_today(self, model: str) -> int:
        if self._state.get("day") != self._today():
            self._state = self._fresh()
        if model in self._state["exhausted"]:
            return 0
        return max(0, self._limits[model].rpd - self._state["counts"].get(model, 0))

    def report(self) -> dict[str, dict[str, int]]:
        return {
            m: {"used_today": self._state["counts"].get(m, 0), "left_today": self.remaining_today(m)}
            for m in self._limits
        }

    # -- the gate ------------------------------------------------------------

    async def acquire(self, model: str) -> None:
        """Reserve one request for `model`, or raise BudgetExceededError."""
        limits = self._limits[model]
        async with self._lock:
            self._state = self._load()  # pick up counts written by other processes
            if self.remaining_today(model) <= 0:
                raise BudgetExceededError(f"{model}: daily budget used up")

            window = self._minute[model]
            now = time.monotonic()
            while window and now - window[0] >= 60:
                window.popleft()
            if len(window) >= limits.rpm:
                wait = 60 - (now - window[0])
                if wait > self._max_wait:
                    # Don't stall the user; let the client try another model instead.
                    raise BudgetExceededError(
                        f"{model}: per-minute budget used, frees in {wait:.0f}s", retry_after=wait
                    )
                await asyncio.sleep(wait)
                window.popleft()

            window.append(time.monotonic())
            self._state["counts"][model] = self._state["counts"].get(model, 0) + 1
            self._save()

    def mark_exhausted(self, model: str) -> None:
        """The provider says the daily quota is gone; stop trying this model today."""
        if model not in self._state["exhausted"]:
            self._state["exhausted"].append(model)
            self._save()
