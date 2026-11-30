"""SearchService: the one research entry point the agent uses.

plan 1-3 queries -> (cache) -> provider search -> rank -> extract top official pages ->
citations. Every call is checked against the monthly credit guard first.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from typing import Protocol

from ...llm.cache import ResponseCache
from ..registry import ToolError
from . import citation_manager, query_planner, ranker
from .credits import CreditGuard
from .schemas import ExtractedPage, ResearchBundle, ResearchRequest, SearchHit, SearchInput

log = logging.getLogger("bolseva.search")

PAGE_CHARS = 6000
EXTRACT_TOP = 2


class SearchProvider(Protocol):
    name: str

    async def search(self, inp: SearchInput) -> list[SearchHit]: ...

    async def extract(self, urls: list[str], query: str | None = None) -> dict[str, str]: ...

    def credits_for_search(self, inp: SearchInput) -> int: ...

    @staticmethod
    def credits_for_extract(n_urls: int, depth: str = "basic") -> int: ...


def clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:PAGE_CHARS]  # public pages: no user data; untrusted, wrapped in the packet


class SearchService:
    def __init__(self, provider: SearchProvider | None, guard: CreditGuard, cache: ResponseCache,
                 max_parallel: int = 3):
        self._p = provider
        self._guard = guard
        self._cache = cache
        self._sem = asyncio.Semaphore(max_parallel)

    @property
    def available(self) -> bool:
        return self._p is not None

    def remaining_credits(self) -> int:
        return self._guard.remaining()

    async def _search_one(self, inp: SearchInput) -> tuple[list[SearchHit], int]:
        key = ResponseCache.make_key(kind="search", provider=self._p.name, inp=inp.model_dump())
        if hit := self._cache.get(key):
            return [SearchHit.model_validate(h) for h in json.loads(hit.text)], 0
        cost = self._p.credits_for_search(inp)
        self._guard.reserve(cost)
        async with self._sem:
            hits = await self._p.search(inp)
        self._cache.put(key, json.dumps([h.model_dump() for h in hits]), self._p.name)
        return hits, cost

    async def _extract(self, urls: list[str], query: str) -> tuple[list[ExtractedPage], int]:
        if not urls:
            return [], 0
        key = ResponseCache.make_key(kind="extract", provider=self._p.name, urls=sorted(urls))
        if hit := self._cache.get(key):
            return [ExtractedPage.model_validate(p) for p in json.loads(hit.text)], 0
        cost = self._p.credits_for_extract(len(urls))
        self._guard.reserve(cost)
        raw = await self._p.extract(urls, query)
        pages = [ExtractedPage(url=u, text=clean(t), content_hash=hashlib.sha256(t.encode()).hexdigest()[:16])
                 for u, t in raw.items() if t.strip()]
        self._cache.put(key, json.dumps([p.model_dump() for p in pages]), self._p.name)
        return pages, cost

    async def research(self, req: ResearchRequest) -> ResearchBundle:
        if self._p is None:
            raise ToolError("unavailable", "web search is not configured (set TAVILY_API_KEY)")
        queries = query_planner.plan(req)
        results = await asyncio.gather(*(self._search_one(q) for q in queries), return_exceptions=True)
        hits: list[SearchHit] = []
        credits, notes = 0, []
        for q, r in zip(queries, results):
            if isinstance(r, ToolError):
                if r.kind == "quota":
                    raise r
                notes.append(f"query failed: {q.query[:60]} ({r.kind})")
                continue
            if isinstance(r, BaseException):
                raise r
            hits += r[0]
            credits += r[1]
        if not hits and notes:
            raise ToolError("site_down", "; ".join(notes))
        ranked = ranker.rank(hits, req.region)
        top = [h.url for h in ranked if h.official][:EXTRACT_TOP] or [h.url for h in ranked[:1]]
        try:
            pages, c = await self._extract(top, f"{req.service} {req.region or ''}".strip())
            credits += c
        except ToolError as e:
            if e.kind == "quota":
                raise
            pages = []
            notes.append(f"extract failed ({e.kind}); using snippets")
        cites = citation_manager.build(ranked, pages)
        for h in ranked:
            h.content = clean(h.content)[:600]
        log.info("research '%s' region=%s hits=%d pages=%d credits=%d left=%d",
                 req.service, req.region, len(ranked), len(pages), credits, self._guard.remaining())
        return ResearchBundle(request=req, queries=queries, hits=ranked, pages=pages, citations=cites,
                              credits_used=credits, notes=notes)
