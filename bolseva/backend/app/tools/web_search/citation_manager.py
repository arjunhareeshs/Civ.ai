"""Citations: which source backs which procedure step. Built from extracted pages."""

from __future__ import annotations

import hashlib

from ...agent.policies.permissions import host_of, is_official
from ...agent.state import Citation, Procedure
from .schemas import ExtractedPage, SearchHit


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
