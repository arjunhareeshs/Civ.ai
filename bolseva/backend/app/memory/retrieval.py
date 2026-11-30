"""What the planner should know beyond the task itself, gathered once per turn:

  session_facts  facts the user confirmed in OTHER tasks of this same session (name, mobile,
                 district...). Secrets are carried as vault handles, never as text. The agent
                 offers them back ("Earlier you told me X. Use the same?") instead of re-asking.
  user_facts     consented long-term facts (language, district).
  other_tasks    the user's other tasks (Mere Kaam) with status and reference.
  last_session   the previous session's summary, for "last time we..." continuity.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..agent.state import Fact
from .task_memory import TaskLine

# Facts that belong to one task's outcome, not to the person.
TASK_LOCAL = {"reference_id", "has_documents", "service"}


@dataclass
class MemoryContext:
    user_facts: dict[str, str] = field(default_factory=dict)
    other_tasks: list[TaskLine] = field(default_factory=list)
    last_session_summary: str = ""
    session_facts: dict[str, Fact] = field(default_factory=dict)


async def gather(hub, task) -> MemoryContext:
    ctx = MemoryContext()
    ctx.user_facts = await hub.users.all(task.user_id)
    ctx.other_tasks = await hub.tasks.recent(task.user_id, exclude=task.task_id, limit=5)
    prev = await hub.sessions.previous(task.user_id, exclude=task.session_id)
    if prev and prev.summary:
        ctx.last_session_summary = prev.summary
    if task.session_id:
        for t in await hub.tasks.in_session(task.user_id, task.session_id, exclude=task.task_id):
            for slot, f in t.facts.items():
                if f.status == "confirmed" and f.source == "user" and slot not in TASK_LOCAL:
                    ctx.session_facts.setdefault(slot, f.model_copy())
    return ctx


def reusable(ctx: MemoryContext | None, slot: str | None, task) -> Fact | str | None:
    """A known answer for `slot` from this session (Fact) or the consented profile (str)."""
    if ctx is None or not slot:
        return None
    have = task.facts.get(slot)
    if have and have.status in ("confirmed", "pending_readback"):
        return None
    if slot in ctx.session_facts:
        return ctx.session_facts[slot]
    return ctx.user_facts.get(slot)
