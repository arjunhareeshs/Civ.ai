"""Long-term facts about the user (language, state, district, preferred name...).

Saved only after the user says yes. Sensitive values are refused: they belong in the vault.
"""

from __future__ import annotations

import re

from .privacy import looks_sensitive

_KEY = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


class UserMemory:
    def __init__(self, store):
        self._store = store

    async def all(self, user_id: str) -> dict[str, str]:
        return await self._store.user_memories(user_id)

    async def remember(self, user_id: str, key: str, value: str, *, consented: bool, source: str = "user") -> bool:
        if not consented or not _KEY.match(key) or not value.strip():
            return False
        if looks_sensitive(value):  # never keep an identifier or credential in long-term memory
            return False
        await self._store.set_user_memory(user_id, key, value.strip()[:200], source, True)
        return True

    async def forget(self, user_id: str, key: str) -> None:
        await self._store.delete_user_memory(user_id, key)
