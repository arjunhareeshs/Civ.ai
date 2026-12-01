"""Phase 3: search. Tavily over a mocked HTTP transport (no network), planner, ranker, credits."""

from __future__ import annotations

import json

import httpx
import pytest

from app.agent.state import Citation, Procedure, ProcedureStep
from app.llm.cache import ResponseCache
from app.tools.registry import ToolError
from app.tools.web_search import ResearchRequest, SearchHit, SearchInput, SearchService
from app.tools.web_search import citation_manager, query_planner, ranker
from app.tools.web_search.credits import CreditGuard
from app.tools.web_search.tavily_provider import TavilyProvider


def tavily(handler) -> TavilyProvider:
    return TavilyProvider("tvly-test", httpx.AsyncClient(base_url="https://api.tavily.com",
                                                         transport=httpx.MockTransport(handler)))


async def test_tavily_request_shape_and_parsing():
    seen = {}

    def handler(req: httpx.Request):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        seen["path"] = req.url.path
        if req.url.path == "/search":
            return httpx.Response(200, json={"query": "q", "results": [
                {"title": "T", "url": "https://a.gov.in/x", "content": "c", "score": 0.7}], "images": [],
                "response_time": 0.1})
        return httpx.Response(200, json={"results": [{"url": "https://a.gov.in/x", "raw_content": "full"}],
                                         "failed_results": []})

    p = tavily(handler)
    hits = await p.search(SearchInput(query="old age pension apply", required_domains=["gov.in"]))
    assert seen["auth"] == "Bearer tvly-test" and seen["path"] == "/search"
    assert seen["body"]["include_domains"] == ["gov.in"] and seen["body"]["country"] == "india"
    assert seen["body"]["search_depth"] == "basic"
    assert hits[0].url == "https://a.gov.in/x" and hits[0].score == 0.7
    pages = await p.extract(["https://a.gov.in/x"])
    assert pages == {"https://a.gov.in/x": "full"} and seen["body"]["format"] == "text"


@pytest.mark.parametrize("status,kind", [(401, "unavailable"), (432, "quota"), (433, "quota"),
                                         (429, "timeout"), (500, "site_down"), (400, "bad_args")])
async def test_tavily_error_mapping(status, kind):
    p = tavily(lambda req: httpx.Response(status, json={"detail": {"error": "x"}}))
    with pytest.raises(ToolError) as e:
        await p.search(SearchInput(query="anything"))
    assert e.value.kind == kind


def test_planner_is_generic_and_restricts_official_purposes():
    qs = query_planner.plan(ResearchRequest(service="ration card new application", region="Tamil Nadu"))
    assert 1 <= len(qs) <= 3 and all("ration card new application" in q.query for q in qs)
    assert all("gov.in" in q.required_domains for q in qs)
    given = query_planner.plan(ResearchRequest(service="x", queries=["a b", "A  B", "c d"]))
    assert [q.query for q in given][:2] == ["a b", "c d"] and len(given) == 3  # deduped, topped up to three
    assert len({q.query for q in qs}) == 3  # three different angles, searched in parallel
    local = query_planner.plan(ResearchRequest(service="ration shop", purpose="local_service"))
    assert all(q.required_domains == [] for q in local)


def test_ranker_official_first_and_diverse():
    hits = [SearchHit(url="https://blog.example.com/a", score=0.99, title="blog"),
            SearchHit(url="https://www.youtube.com/watch?v=1", score=0.98),
            SearchHit(url="https://x.gov.in/1", score=0.5, title="Madurai office"),
            SearchHit(url="https://x.gov.in/2", score=0.5), SearchHit(url="https://x.gov.in/3", score=0.5)]
    out = ranker.rank(hits, region="Madurai")
    assert out[0].url == "https://x.gov.in/1" and out[0].official
    assert sum(1 for h in out if "x.gov.in" in h.url) == 2  # at most 2 per domain
    assert out[-1].url.startswith("https://www.youtube")


def test_credit_guard(tmp_path):
    g = CreditGuard(tmp_path / "c.json", 3)
    g.reserve(2)
    assert g.remaining() == 1
    with pytest.raises(ToolError) as e:
        g.reserve(2)
    assert e.value.kind == "quota"
    assert CreditGuard(tmp_path / "c.json", 3).remaining() == 1  # survives restart


async def test_search_service_caches_and_counts_credits(tmp_path):
    calls = {"search": 0, "extract": 0}

    def handler(req: httpx.Request):
        calls[req.url.path.strip("/")] += 1
        if req.url.path == "/search":
            return httpx.Response(200, json={"results": [
                {"title": "Official", "url": "https://p.gov.in/", "content": "apply here", "score": 0.6},
                {"title": "Blog", "url": "https://b.example.com/", "content": "tips", "score": 0.9}]})
        return httpx.Response(200, json={"results": [{"url": "https://p.gov.in/", "raw_content": "Official steps."}]})

    svc = SearchService(tavily(handler), CreditGuard(tmp_path / "c.json", 50), ResponseCache(tmp_path / "s.sqlite", 3600))
    req = ResearchRequest(service="old age pension", region="Salem")
    b1 = await svc.research(req)
    assert b1.citations[0].url == "https://p.gov.in/" and b1.citations[0].official
    assert b1.pages[0].text == "Official steps." and b1.credits_used == 4  # 3 parallel searches + 1 extract
    b2 = await svc.research(req)
    assert b2.credits_used == 0 and calls == {"search": 3, "extract": 1}  # second run: all from cache
    assert svc.remaining_credits() == 46


def test_citation_verifier():
    good = Procedure(service="s", steps=[ProcedureStep(n=1, text_en="a", citations=["c1"])],
                     citations=[Citation(id="c1", url="https://a.gov.in", official=True)],
                     official_url="https://a.gov.in")
    assert citation_manager.verify(good).verified
    bad = Procedure(service="s", steps=[ProcedureStep(n=1, text_en="a", citations=["c9"])],
                    citations=[Citation(id="c1", url="https://blog.com", official=False)],
                    official_url="https://blog.com", confidence=0.9)
    v = citation_manager.verify(bad)
    assert not v.verified and v.confidence <= 0.4 and len(v.notes) == 3
