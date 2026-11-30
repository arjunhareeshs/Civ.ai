"""Verified procedures, cached by (service, region) so repeated tasks cost no search credits.

Only procedures that passed the citation verifier are cached. Entries expire (default 14 days)
because official processes change.
"""

from __future__ import annotations

import hashlib

from ..agent.parsers import slugify
from ..agent.state import Procedure


def service_key(service: str) -> str:
    return slugify(service)[:80]


def region_key(region: str | None) -> str:
    return slugify(region or "india")[:60] or "india"


class KnowledgeCache:
    def __init__(self, store, ttl_days: int = 14):
        self._store = store
        self._ttl_s = ttl_days * 86400

    async def get(self, service: str, region: str | None) -> Procedure | None:
        raw = await self._store.get_knowledge(service_key(service), region_key(region))
        return Procedure.model_validate_json(raw) if raw else None

    async def put(self, proc: Procedure) -> bool:
        if not proc.verified:
            return False
        blob = proc.model_dump_json()
        await self._store.put_knowledge(
            service_key(proc.service_key or proc.service), region_key(proc.region), blob,
            hashlib.sha256(blob.encode()).hexdigest(), self._ttl_s,
        )
        return True
