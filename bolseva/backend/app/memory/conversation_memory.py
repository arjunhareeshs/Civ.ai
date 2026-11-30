"""Full conversation transcript, per session and per task.

User text arrives already protected (privacy guard at ingest); agent text is the masked
log form of each reply, so the transcript never holds identifiers or credentials.
"""

from __future__ import annotations

import uuid


class ConversationMemory:
    def __init__(self, store):
        self._store = store

    async def add(self, *, role: str, text_en: str, text_original: str | None, lang: str,
                  session_id: str | None, task_id: str | None, kind: str = "say",
                  message_id: str | None = None, meta: dict | None = None) -> None:
        """`meta` holds per-turn extras that are not user data (stt confidence, offered choices)."""
        await self._store.add_message(
            message_id or uuid.uuid4().hex, session_id, task_id, role,
            text_en, text_original, lang, kind, meta,
        )

    async def for_session(self, session_id: str, limit: int = 200) -> list[dict]:
        return await self._store.messages(session_id=session_id, limit=limit)

    async def for_task(self, task_id: str, limit: int = 200) -> list[dict]:
        return await self._store.messages(task_id=task_id, limit=limit)

    async def summarize_session(self, session_id: str, max_chars: int = 800) -> str:
        """Deterministic session summary: what the user asked, in order (no LLM)."""
        user_lines = [m["text_en"] for m in await self.for_session(session_id) if m["role"] == "user"]
        out = " | ".join(line[:100] for line in user_lines[-8:])
        return out[:max_chars]
