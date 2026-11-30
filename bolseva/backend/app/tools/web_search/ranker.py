"""Rank search hits: authority first (official domains), then relevance, locality and freshness,
with domain diversity so one site cannot fill every slot."""

from __future__ import annotations

from datetime import datetime, timezone

from ...agent.policies.permissions import host_of, is_official
from .schemas import SearchHit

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
