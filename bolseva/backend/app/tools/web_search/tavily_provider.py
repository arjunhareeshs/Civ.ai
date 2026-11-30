"""Tavily client (https://docs.tavily.com). Search + extract over plain HTTPS.

    POST /search   Authorization: Bearer tvly-...   -> {results: [{title, url, content, score, ...}]}
    POST /extract  {urls: [...]}                     -> {results: [{url, raw_content}], failed_results}

Credits: basic search 1, advanced 2; extract basic 1 per 5 successful URLs.
"""

from __future__ import annotations

import httpx

from ..registry import ToolError
from .schemas import SearchHit, SearchInput

BASE_URL = "https://api.tavily.com"

# Tavily takes lowercase country names, and only for topic=general.
_COUNTRY = {"IN": "india"}


class TavilyProvider:
    name = "tavily"

    def __init__(self, api_key: str, client: httpx.AsyncClient | None = None, timeout_s: float = 15.0):
        self._key = api_key
        self._client = client or httpx.AsyncClient(base_url=BASE_URL, timeout=timeout_s)

    async def close(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: dict) -> dict:
        try:
            r = await self._client.post(path, json=body, headers={"Authorization": f"Bearer {self._key}"})
        except httpx.TimeoutException as e:
            raise ToolError("timeout", "search timed out") from e
        except httpx.TransportError as e:
            raise ToolError("site_down", f"search unreachable: {type(e).__name__}") from e
        if r.status_code == 200:
            return r.json()
        detail = _detail(r)
        if r.status_code == 401:
            raise ToolError("unavailable", "search API key is missing or wrong")
        if r.status_code in (429,):
            raise ToolError("timeout", f"search rate limited: {detail}")
        if r.status_code in (432, 433, 434):
            raise ToolError("quota", f"search plan limit reached: {detail}")
        if r.status_code >= 500:
            raise ToolError("site_down", f"search server error {r.status_code}")
        raise ToolError("bad_args", f"search rejected the request ({r.status_code}): {detail}")

    def credits_for_search(self, inp: SearchInput) -> int:
        return 2 if inp.depth == "advanced" else 1

    @staticmethod
    def credits_for_extract(n_urls: int, depth: str = "basic") -> int:
        per = 2 if depth == "advanced" else 1
        return per * max(1, -(-n_urls // 5))

    async def search(self, inp: SearchInput) -> list[SearchHit]:
        body: dict = {
            "query": inp.query,
            "search_depth": inp.depth,
            "max_results": inp.max_results,
            "topic": "general",
            "include_answer": False,
            "include_raw_content": False,
        }
        if inp.country in _COUNTRY:
            body["country"] = _COUNTRY[inp.country]
        if inp.required_domains:
            body["include_domains"] = inp.required_domains
        if inp.excluded_domains:
            body["exclude_domains"] = inp.excluded_domains
        if inp.recency_days:
            body["time_range"] = "week" if inp.recency_days <= 7 else "month" if inp.recency_days <= 31 else "year"
        data = await self._post("/search", body)
        return [
            SearchHit(url=x.get("url", ""), title=x.get("title", ""), content=x.get("content", ""),
                      score=float(x.get("score") or 0), published=x.get("published_date"), query=inp.query)
            for x in data.get("results", []) if x.get("url")
        ]

    async def extract(self, urls: list[str], query: str | None = None) -> dict[str, str]:
        body: dict = {"urls": urls[:20], "extract_depth": "basic", "format": "text"}
        if query:
            body["query"] = query
        data = await self._post("/extract", body)
        return {x["url"]: x.get("raw_content") or "" for x in data.get("results", []) if x.get("url")}


def _detail(r: httpx.Response) -> str:
    try:
        d = r.json().get("detail")
        return (d.get("error") if isinstance(d, dict) else str(d))[:200]
    except Exception:  # noqa: BLE001
        return r.text[:200]
