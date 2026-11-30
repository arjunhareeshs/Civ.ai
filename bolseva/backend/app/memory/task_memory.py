"""Mere Kaam: the user's tasks across sessions, with status lines and lookup."""

from __future__ import annotations

from dataclasses import dataclass

from ..agent.state import Status, TaskState

OPEN = {Status.RUNNING, Status.WAITING_USER, Status.WAITING_EXTERNAL, Status.SCHEDULED}


@dataclass(frozen=True)
class TaskLine:
    task_id: str
    goal: str
    goal_original: str
    status: str
    stage: str
    reference_id: str | None
    service: str | None


def line(t: TaskState) -> TaskLine:
    return TaskLine(t.task_id, t.goal_en or t.goal_original, t.goal_original or t.goal_en, t.status.value,
                    t.stage.value, t.reference_id, t.service)


class TaskMemory:
    def __init__(self, store):
        self._store = store

    async def all(self, user_id: str) -> list[TaskLine]:
        return [line(t) for t in await self._store.list_tasks(user_id)]

    async def open(self, user_id: str, exclude: str | None = None) -> list[TaskLine]:
        return [line(t) for t in await self._store.list_tasks(user_id)
                if t.status in OPEN and t.task_id != exclude]

    async def recent(self, user_id: str, exclude: str | None = None, limit: int = 5) -> list[TaskLine]:
        return [line(t) for t in await self._store.list_tasks(user_id) if t.task_id != exclude][:limit]

    async def in_session(self, user_id: str, session_id: str, exclude: str | None = None) -> list[TaskState]:
        return [t for t in await self._store.list_tasks(user_id) if t.session_id == session_id
                and t.task_id != exclude]

    async def find(self, user_id: str, text: str) -> TaskLine | None:
        """By reference id, then by word overlap with the goal."""
        tasks = await self._store.list_tasks(user_id)
        t_low = text.lower()
        for t in tasks:
            if t.reference_id and t.reference_id.lower() in t_low:
                return line(t)
        words = {w.strip("?.,!") for w in t_low.split() if len(w.strip("?.,!")) > 2}
        best, score = None, 0
        for t in tasks:
            goal_words = set((t.goal_en + " " + (t.service or "")).lower().split())
            s = len(words & goal_words)
            if s > score:
                best, score = t, s
        return line(best) if best and score >= 2 else None
