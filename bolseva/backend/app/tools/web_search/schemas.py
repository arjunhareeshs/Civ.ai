"""Search contracts shared by providers, the planner, the ranker and the agent."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ...agent.state import Citation, utcnow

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
