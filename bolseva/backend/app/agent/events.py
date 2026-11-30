"""In-process event bus: progress, replies, form card, approvals, handoffs, browser state.

The UI / voice layer subscribes per session (or per task) over a WebSocket. Publishing never
blocks the agent: slow subscribers drop old events.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import defaultdict
from typing import Any

from pydantic import BaseModel, Field

from .state import utcnow


class AgentEvent(BaseModel):
    type: str  # reply | progress | form_card | approval | handoff | browser | status | research
    task_id: str | None = None
    session_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    at: str = Field(default_factory=lambda: utcnow().isoformat())


class EventBus:
    def __init__(self, queue_size: int = 200):
        self._subs: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._size = queue_size
        self.history: list[AgentEvent] = []  # bounded; useful for tests and late subscribers

    def publish(self, ev: AgentEvent) -> None:
        self.history = (self.history + [ev])[-500:]
        for key in {f"session:{ev.session_id}", f"task:{ev.task_id}", "*"}:
            for q in list(self._subs.get(key, ())):
                if q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                q.put_nowait(ev)

    @contextlib.contextmanager
    def subscribe(self, key: str):
        q: asyncio.Queue = asyncio.Queue(self._size)
        self._subs[key].add(q)
        try:
            yield q
        finally:
            self._subs[key].discard(q)
