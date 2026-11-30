"""Sessions: one sitting of the user with the app (or one phone call). A session can touch
several tasks; `active_task_id` says which one the next utterance goes to.

Lifecycle: active -> completed. Completing happens on an explicit end (app closed, call hung up)
or, for sittings that just stop, after the idle timeout (see TaskWorker). Each session owns an
artifact folder (`artifacts_dir`, see ArtifactStore) that moves to completed/ when it ends.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from .artifacts import session_folder

ACTIVE, COMPLETED = "active", "completed"


@dataclass
class Session:
    session_id: str
    user_id: str
    channel: str
    lang: str
    active_task_id: str | None
    summary: str
    started_at: float
    ended_at: float | None
    status: str = ACTIVE
    artifacts_dir: str | None = None
    last_activity_at: float | None = None
    voice_room: str | None = None

    @property
    def open(self) -> bool:
        return self.ended_at is None


class SessionMemory:
    def __init__(self, store):
        self._store = store

    async def start(self, user_id: str, channel: str = "app", lang: str = "en") -> Session:
        sid = uuid.uuid4().hex
        await self._store.create_session(sid, user_id, channel, lang, artifacts_dir=session_folder(user_id, sid))
        return await self.get(sid)

    async def get(self, session_id: str) -> Session | None:
        row = await self._store.get_session(session_id)
        return Session(**row) if row else None

    async def set_active(self, session_id: str, task_id: str | None) -> None:
        await self._store.update_session(session_id, active_task_id=task_id)

    async def set_lang(self, session_id: str, lang: str) -> None:
        await self._store.update_session(session_id, lang=lang)

    async def set_voice_room(self, session_id: str, room: str | None) -> None:
        await self._store.update_session(session_id, voice_room=room)

    async def end(self, session_id: str, summary: str) -> None:
        now = self._store.clock()
        await self._store.update_session(session_id, summary=summary[:2000], ended_at=now, status=COMPLETED,
                                         last_activity_at=now)

    async def previous(self, user_id: str, exclude: str | None = None) -> Session | None:
        row = await self._store.last_session(user_id, exclude)
        return Session(**row) if row else None

    async def idle(self, idle_s: float) -> list[str]:
        return await self._store.idle_sessions(self._store.clock() - idle_s)

    async def history(self, user_id: str, limit: int = 50) -> list[dict]:
        """The user's conversations, newest first, with message and artifact counts."""
        return await self._store.conversations(user_id, limit)

    async def overview(self, session_id: str) -> dict | None:
        return await self._store.conversation(session_id)
