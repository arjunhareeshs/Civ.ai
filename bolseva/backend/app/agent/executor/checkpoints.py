"""Save progress. Mid-loop saves make a crash resume after the last finished step."""

from __future__ import annotations

from ...memory.summarizer import summarize, trim_turns
from ..state import TaskState, utcnow


async def save(store, task: TaskState, window: int, processed_event_id: str | None = None) -> None:
    trim_turns(task, window)
    task.summary = summarize(task)
    task.updated_at = utcnow()
    await store.save_task(task, processed_event_id=processed_event_id)
