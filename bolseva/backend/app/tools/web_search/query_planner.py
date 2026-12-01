"""Turn a research request into 1-3 focused queries. No service-specific templates:
queries come from the planner LLM when given, otherwise from generic patterns."""

from __future__ import annotations

from ...knowledge import domain_policy
from .schemas import ResearchRequest, SearchInput

MAX_QUERIES = 3


def official_domains() -> list[str]:
    pol = domain_policy()
    return list(pol.official_suffixes) + list(pol.trusted)


def _facets(req: ResearchRequest) -> list[str]:
    """Three different angles on the same need, so parallel searches do not return the same pages."""
    where = f" {req.region}" if req.region else ""
    s = req.service
    if req.purpose == "status_check":
        return [f"{s} application status check online{where} official", f"{s} track application{where}",
                f"{s} reference number status portal{where}"]
    if req.purpose == "local_service":
        return [f"{s}{where} office address timings official", f"{s}{where} helpline number",
                f"{s}{where} nearest centre list"]
    return [f"{s}{where} official process how to apply online",
            f"{s}{where} eligibility and documents required",
            f"{s}{where} official portal application form link"]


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
