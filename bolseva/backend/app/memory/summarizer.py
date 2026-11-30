"""Rolling summary, built deterministically from state (no LLM, no credits, no drift).

Older turns leave `recent_turns` and become short notes; the summary is regenerated from
facts + stage history + notes every checkpoint, never from the previous summary.
"""

from __future__ import annotations

from ..agent.state import TaskState, Turn

MAX_NOTES = 12
NOTE_CHARS = 100
SUMMARY_CHARS = 900


def trim_turns(task: TaskState, window: int) -> None:
    """Keep the last `window` turns; fold older user turns into notes."""
    if len(task.recent_turns) <= window:
        return
    old, task.recent_turns = task.recent_turns[:-window], task.recent_turns[-window:]
    for t in old:
        if t.role == "user" and t.text_en.strip():
            task.notes.append(f"t{t.turn}: {t.text_en[:NOTE_CHARS]}")
    task.notes = task.notes[-MAX_NOTES:]


def summarize(task: TaskState) -> str:
    parts: list[str] = []
    if task.goal_en:
        parts.append(f"Goal: {task.goal_en[:200]}")
    if task.stage_history:
        path = " > ".join([*task.stage_history[-6:], task.stage.value])
        parts.append(f"Stages so far: {path}")
    confirmed = [f"{k}={f.shown()}" for k, f in task.facts.items() if f.status == "confirmed"]
    if confirmed:
        parts.append("Confirmed: " + ", ".join(confirmed))
    open_ = [k for k, f in task.facts.items() if f.status in ("needed", "asked", "pending_readback")]
    if open_:
        parts.append("Still needed: " + ", ".join(open_))
    if task.reference_id:
        parts.append(f"Reference: {task.reference_id}")
    if task.notes:
        parts.append("Earlier the user said: " + " | ".join(task.notes[-6:]))
    return "\n".join(parts)[:SUMMARY_CHARS]


def last_agent_turn(task: TaskState) -> Turn | None:
    for t in reversed(task.recent_turns):
        if t.role == "agent":
            return t
    return None
