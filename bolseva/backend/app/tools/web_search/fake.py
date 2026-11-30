"""Offline search provider over fixture data (for tests and offline demos). Same interface as Tavily."""

from __future__ import annotations

from .schemas import SearchHit, SearchInput


class FakeSearchProvider:
    name = "fake"

    def __init__(self, corpus: list[dict]):
        """corpus: [{keywords: [...], hits: [{url, title, content, score}], pages: {url: text}}]"""
        self.corpus = corpus
        self.searches: list[SearchInput] = []
        self.extracts: list[list[str]] = []

    def credits_for_search(self, inp: SearchInput) -> int:
        return 2 if inp.depth == "advanced" else 1

    @staticmethod
    def credits_for_extract(n_urls: int, depth: str = "basic") -> int:
        return max(1, -(-n_urls // 5))

    async def search(self, inp: SearchInput) -> list[SearchHit]:
        self.searches.append(inp)
        q = inp.query.lower()
        for entry in self.corpus:
            if any(k.lower() in q for k in entry.get("keywords", [])):
                hits = [SearchHit(**h, query=inp.query) for h in entry.get("hits", [])]
                if inp.required_domains:  # emulate include_domains filtering
                    hits = [h for h in hits if any(d in h.url for d in inp.required_domains)]
                return hits
        return []

    async def extract(self, urls: list[str], query: str | None = None) -> dict[str, str]:
        self.extracts.append(urls)
        out = {}
        for entry in self.corpus:
            for u in urls:
                if u in entry.get("pages", {}):
                    out[u] = entry["pages"][u]
        return out
