"""Web search: Tavily-backed research with official-source ranking and citations."""

from .schemas import ExtractedPage, ResearchBundle, ResearchRequest, SearchHit, SearchInput
from .service import SearchProvider, SearchService

__all__ = ["ExtractedPage", "ResearchBundle", "ResearchRequest", "SearchHit", "SearchInput",
           "SearchProvider", "SearchService"]
