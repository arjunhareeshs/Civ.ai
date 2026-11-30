"""Task runtime: one event in, replies out. Holds the task lease for the whole turn.

LangGraph's checkpointer is deliberately not used: every invocation runs to a yield point
and ends, so there is never a paused graph to store. Durable state is our TaskState
(saved after each step and at the end of the turn) plus the append-only event log.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .deps import AgentDeps
from .graph import build_graph
from .state import Event, Reply, TaskState, new_id

log = logging.getLogger("bolseva.agent")

RECURSION_LIMIT = 200  # backstop; the loop caps in executor/scheduler.py stop far earlier


class TaskBusy(Exception):
    """Another turn holds this task's lease. Queue the event and retry."""


@dataclass
class TurnResult:
    task: TaskState
    replies: list[Reply]
    switch: dict[str, Any] | None = None
    extra: list[Reply] = field(default_factory=list)

    @property
    def text(self) -> list[str]:
        return [r.text for r in self.replies]


class AgentRuntime:
    def __init__(self, deps: AgentDeps, owner: str | None = None):
        self.deps = deps
        self.owner = owner or f"rt-{new_id()[:8]}"
        self.graph = build_graph(deps)

    async def create_task(self, user_id: str, *, session_id: str | None = None, lang: str | None = None) -> TaskState:
        profile = await self.deps.store.get_profile(user_id)
        task = TaskState(user_id=user_id, session_id=session_id)
        pref = lang or profile.get("lang") or (await self.deps.memory.users.all(user_id)).get("language")
        if pref in ("en", "ta"):
            task.lang.user_pref = pref
            task.lang.locked = bool(profile.get("lang_locked"))
        await self.deps.store.create_task(task)
        return task

    async def start_task(self, user_id: str, text: str, *, session_id: str | None = None,
                         payload: dict | None = None) -> TurnResult:
        task = await self.create_task(user_id, session_id=session_id)
        return await self.handle(Event(task_id=task.task_id, kind="user_message", text=text, payload=payload or {}))

    async def send(self, task_id: str, text: str, **payload) -> TurnResult:
        return await self.handle(Event(task_id=task_id, kind="user_message", text=text, payload=payload))

    async def handle(self, event: Event, session_id: str | None = None) -> TurnResult:
        store = self.deps.store
        if not await store.acquire_lease(event.task_id, self.owner, self.deps.config.lease_ttl_s):
            raise TaskBusy(event.task_id)
        try:
            task = await store.get_task(event.task_id)
            if task is None:
                raise KeyError(f"unknown task {event.task_id}")
            if session_id and task.session_id != session_id:
                task.session_id = session_id  # the task continues in a new session
            out = await self.graph.ainvoke(
                {"task": task, "event": event, "outbox": [], "inner_steps": 0,
                 "started": time.monotonic(), "assist": None, "switch": None},
                {"recursion_limit": RECURSION_LIMIT},
            )
            return TurnResult(out["task"], out.get("replies", []), out.get("switch"))
        finally:
            await store.release_lease(event.task_id, self.owner)

    async def resume(self, event_id: str) -> TurnResult | None:
        ev = await self.deps.store.get_event(event_id)
        return await self.handle(ev) if ev else None
