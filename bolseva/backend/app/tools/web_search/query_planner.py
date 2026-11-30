"""Turn a research request into 1-3 focused queries. No service-specific templates:
queries come from the planner LLM when given, otherwise from generic patterns."""

from __future__ import annotations

from ...knowledge import domain_policy
from .schemas import ResearchRequest, SearchInput

MAX_QUERIES = 3


def official_domains() -> list[str]:
    pol = domain_policy()
    return list(pol.official_suffixes) + list(pol.trusted)


def plan(req: ResearchRequest) -> list[SearchInput]:
    where = f" {req.region}" if req.region else ""
    if req.queries:
        texts = [q.strip() for q in req.queries if q.strip()]
    elif req.purpose == "status_check":
        texts = [f"{req.service} status check online{where} official"]
    elif req.purpose == "local_service":
        texts = [f"{req.service}{where} office address timings official", f"{req.service}{where} helpline number"]
    else:
        texts = [
            f"{req.service}{where} official process apply online",
            f"{req.service}{where} eligibility documents required",
        ]
    # De-duplicate, cap, and attach filters by purpose.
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
