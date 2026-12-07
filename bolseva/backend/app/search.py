from __future__ import annotations

from .agent.guard import host_of, is_official
from .agent.state import Citation, Procedure, ToolError, utcnow
from .knowledge import domain_policy
from .llm import LLMClient, Message, ResponseCache

# --- schemas.py ---
"""Search contracts shared by providers, the planner, the ranker and the agent."""


from typing import Literal

from pydantic import BaseModel, Field


Purpose = Literal["official_process", "local_service", "status_check", "general_research"]


class SearchInput(BaseModel):
    query: str = Field(min_length=2, max_length=400)
    country: str = "IN"
    language: Literal["en", "ta"] = "en"
    required_domains: list[str] = Field(default_factory=list)
    excluded_domains: list[str] = Field(default_factory=list)
    recency_days: int | None = None
    max_results: int = Field(default=5, ge=1, le=10)
    purpose: Purpose = "official_process"
    depth: Literal["basic", "advanced"] = "basic"


class SearchHit(BaseModel):
    url: str
    title: str = ""
    content: str = ""  # provider snippet; untrusted
    score: float = 0.0
    published: str | None = None
    query: str = ""
    rank_score: float = 0.0
    official: bool = False


class ExtractedPage(BaseModel):
    url: str
    text: str  # cleaned, clipped; untrusted
    content_hash: str
    retrieved_at: str = Field(default_factory=lambda: utcnow().isoformat())


class ResearchRequest(BaseModel):
    service: str
    region: str | None = None
    context: str = ""  # conversational + active page context to sharpen queries & ranking
    queries: list[str] = Field(default_factory=list, max_length=3)  # from the planner LLM, optional
    purpose: Purpose = "official_process"
    language: Literal["en", "ta"] = "en"


class ResearchBundle(BaseModel):
    request: ResearchRequest
    queries: list[SearchInput]
    hits: list[SearchHit]
    pages: list[ExtractedPage]
    citations: list[Citation]
    credits_used: int = 0
    from_cache: bool = False
    notes: list[str] = Field(default_factory=list)

# --- credits.py ---
"""Monthly credit guard for the search API, persisted to disk so restarts don't reset it.

Tavily's free plan is 1,000 credits/month; we stop well before that (TAVILY_MONTHLY_CREDITS).
"""


import json
import os
from datetime import datetime, timezone
from pathlib import Path



class CreditGuard:
    def __init__(self, state_file: Path, monthly_limit: int):
        self._file = state_file
        self._limit = monthly_limit

    @staticmethod
    def _month() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def _load(self) -> dict:
        try:
            s = json.loads(self._file.read_text("utf-8"))
        except (FileNotFoundError, ValueError):
            s = {}
        return s if s.get("month") == self._month() else {"month": self._month(), "used": 0}

    def remaining(self) -> int:
        return max(0, self._limit - self._load()["used"])

    def reserve(self, credits: int) -> None:
        s = self._load()
        if s["used"] + credits > self._limit:
            raise ToolError("quota", f"monthly search budget used ({s['used']}/{self._limit})")
        s["used"] += credits
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(s), "utf-8")
        os.replace(tmp, self._file)

# --- ranker.py ---
"""Rank search hits: authority first (official domains), then relevance, locality and freshness,
with domain diversity so one site cannot fill every slot."""


from datetime import datetime, timezone


LOW_QUALITY = ("youtube.com", "facebook.com", "instagram.com", "quora.com", "blogspot.", "wordpress.",
               "medium.com", "reddit.com")


def _freshness(published: str | None) -> float:
    if not published:
        return 0.0
    try:
        d = datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    age_days = (datetime.now(timezone.utc) - d.astimezone(timezone.utc)).days
    return 0.1 if age_days < 365 else 0.0


def score(hit: SearchHit, region: str | None) -> float:
    host = host_of(hit.url) or ""
    s = 0.0
    if is_official(host):
        s += 1.0
    if any(x in host for x in LOW_QUALITY):
        s -= 0.8
    s += 0.5 * max(0.0, min(1.0, hit.score))
    if region and region.lower() in (hit.title + " " + hit.content + " " + hit.url).lower():
        s += 0.2
    s += _freshness(hit.published)
    return round(s, 4)


def rank(hits: list[SearchHit], region: str | None = None, limit: int = 6, per_domain: int = 2) -> list[SearchHit]:
    best: dict[str, SearchHit] = {}
    for h in hits:  # dedupe by URL, keep the best provider score
        if h.url not in best or h.score > best[h.url].score:
            best[h.url] = h
    scored = []
    for h in best.values():
        h.rank_score = score(h, region)
        h.official = is_official(host_of(h.url) or "")
        scored.append(h)
    scored.sort(key=lambda h: h.rank_score, reverse=True)
    out, count = [], {}
    for h in scored:
        host = host_of(h.url) or ""
        if count.get(host, 0) >= per_domain:
            continue
        count[host] = count.get(host, 0) + 1
        out.append(h)
        if len(out) >= limit:
            break
    return out

# --- query_planner.py ---
"""Turn a research request into 1-3 focused queries. No service-specific templates:
queries come from the planner LLM when given, otherwise from generic patterns."""



MAX_QUERIES = 3


def official_domains() -> list[str]:
    pol = domain_policy()
    return list(pol.official_suffixes) + list(pol.trusted)


def _facets(req: ResearchRequest) -> list[str]:
    """Three different angles on the same need, preserving conversational context."""
    where = f" {req.region}" if req.region else ""
    ctx = " ".join(req.context.split()[:12]).strip()
    ctx_suffix = f" {ctx}" if ctx and ctx.lower() not in req.service.lower() else ""
    s = f"{req.service}{ctx_suffix}".strip()
    if req.purpose == "status_check":
        return [f"{s} application status check online{where} official", f"{s} track application{where}",
                f"{s} reference number status portal{where}"]
    if req.purpose == "local_service":
        return [f"{s}{where} office address timings official", f"{s}{where} helpline number",
                f"{s}{where} nearest centre list"]
    return [f"{s}{where} official process how to apply online",
            f"{req.service}{where} eligibility and documents required",
            f"{req.service}{where} official portal application form link"]


def _words(t: str) -> set[str]:
    return set(t.lower().split())


def _distinct(t: str, kept: list[str]) -> bool:
    w = _words(t)
    return all(len(w & _words(k)) / max(1, len(w | _words(k))) < 0.8 for k in kept)


def plan(req: ResearchRequest) -> list[SearchInput]:
    """Rewrite-and-validate: the planner's own queries first, then generic facets, until there are three
    distinct, sensibly sized queries. Each runs in parallel with the official-domain filter."""
    given = [q.strip() for q in req.queries if q.strip()]
    texts: list[str] = []
    for t in given + _facets(req):
        if 2 <= len(t.split()) and len(t) <= 400 and _distinct(t, texts):
            texts.append(t)
        if len(texts) >= MAX_QUERIES:
            break
    if not texts and given:  # very short planner queries are still better than nothing
        texts = given[:MAX_QUERIES]
    seen, out = set(), []
    for t in texts:
        key = " ".join(t.lower().split())
        if key in seen:
            continue
        seen.add(key)
        restrict = req.purpose in ("official_process", "status_check")
        out.append(SearchInput(
            query=t[:400], language=req.language, purpose=req.purpose,
            required_domains=official_domains() if restrict else [],
            excluded_domains=["youtube.com", "facebook.com", "instagram.com", "quora.com"],
            max_results=5,
        ))
        if len(out) >= MAX_QUERIES:
            break
    return out

# --- citation_manager.py ---
"""Citations: which source backs which procedure step. Built from extracted pages."""


import hashlib



def build(hits: list[SearchHit], pages: list[ExtractedPage]) -> list[Citation]:
    by_url = {p.url: p for p in pages}
    out: list[Citation] = []
    for i, h in enumerate(hits, start=1):
        page = by_url.get(h.url)
        excerpt = (page.text if page else h.content)[:600]
        out.append(Citation(
            id=f"c{i}", url=h.url, title=h.title[:160], excerpt=excerpt,
            content_hash=page.content_hash if page else hashlib.sha256(h.content.encode()).hexdigest()[:16],
            official=is_official(host_of(h.url) or ""),
        ))
    return out


def verify(proc: Procedure) -> Procedure:
    """Mark a procedure verified only if it is grounded in official sources.

    - every step cites at least one known citation
    - at least one cited source is official
    - the official_url (if any) is on an official/trusted domain
    """
    notes: list[str] = []
    ids = {c.id for c in proc.citations}
    for s in proc.steps:
        missing = [c for c in s.citations if c not in ids]
        if not s.citations or missing:
            notes.append(f"step {s.n} has no valid citation")
    cited = {c for s in proc.steps for c in s.citations}
    if not any(c.official for c in proc.citations if c.id in cited):
        notes.append("no official source is cited")
    if proc.official_url and not is_official(host_of(proc.official_url) or ""):
        notes.append("official_url is not on an official domain")
    if not proc.steps:
        notes.append("no steps")
    proc.notes = notes
    proc.verified = not notes
    if notes:
        proc.confidence = min(proc.confidence, 0.4)
    return proc

# --- fake.py ---
"""Offline search provider over fixture data (for tests and offline demos). Same interface as Tavily."""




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

# --- tavily_provider.py ---
"""Tavily client (https://docs.tavily.com). Search + extract over plain HTTPS.

    POST /search   Authorization: Bearer tvly-...   -> {results: [{title, url, content, score, ...}]}
    POST /extract  {urls: [...]}                     -> {results: [{url, raw_content}], failed_results}

Credits: basic search 1, advanced 2; extract basic 1 per 5 successful URLs.
"""


import httpx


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

# --- service.py ---
"""SearchService: the one research entry point the agent uses.

plan 1-3 queries -> (cache) -> provider search -> rank -> extract top official pages ->
citations. Every call is checked against the monthly credit guard first.
"""


import asyncio
import hashlib
import json
import logging
import re
from typing import Protocol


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
        queries = plan(req)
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
        ranked = rank(hits, req.region)
        top = [h.url for h in ranked if h.official][:EXTRACT_TOP] or [h.url for h in ranked[:1]]
        try:
            ext_q = f"{req.service} {req.region or ''} {req.context[:120]}".strip()
            pages, c = await self._extract(top, ext_q)
            credits += c
        except ToolError as e:
            if e.kind == "quota":
                raise
            pages = []
            notes.append(f"extract failed ({e.kind}); using snippets")
        cites = build(ranked, pages)
        for h in ranked:
            h.content = clean(h.content)[:600]
        log.info("research '%s' region=%s hits=%d pages=%d credits=%d left=%d",
                 req.service, req.region, len(ranked), len(pages), credits, self._guard.remaining())
        return ResearchBundle(request=req, queries=queries, hits=ranked, pages=pages, citations=cites,
                              credits_used=credits, notes=notes)
