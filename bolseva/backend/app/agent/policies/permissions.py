"""Where the agent may go. Domain policy comes from knowledge/domains.yaml.

Navigation outcome:
  allow   -> official (.gov.in, .nic.in ...), trusted, or approved for this task
  approve -> a public site outside those: the user must say yes for this task
  deny    -> not http(s), private/internal host (SSRF), or blocked
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from typing import Literal
from urllib.parse import urlparse

from ...knowledge import domain_policy

Outcome = Literal["allow", "approve", "deny"]


def host_of(url: str) -> str | None:
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return p.hostname.lower().rstrip(".")


def _is_private(host: str) -> bool:
    if host == "localhost" or host.endswith((".localhost", ".internal", ".local")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast


def _matches(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in (x.lower().strip(".") for x in domains if x))


def is_official(host: str) -> bool:
    pol = domain_policy()
    return _matches(host, pol.official_suffixes) or _matches(host, pol.trusted)


def navigation_policy(url: str, approved: Iterable[str] = (), dev_hosts: Iterable[str] = ()) -> tuple[Outcome, str]:
    """Decide a main-frame navigation. `approved` = hosts the user OK'd for this task;
    `dev_hosts` = exact hosts allowed even if private (local mock sites)."""
    host = host_of(url)
    if host is None:
        return "deny", "only http(s) URLs are allowed"
    dev = {h.lower() for h in dev_hosts}
    if host in dev:
        return "allow", ""
    if _is_private(host):
        return "deny", f"private or internal host {host}"
    pol = domain_policy()
    if _matches(host, pol.blocked):
        return "deny", f"{host} is blocked"
    if is_official(host) or _matches(host, approved):
        return "allow", ""
    return "approve", f"{host} is not an official government site"


def subresource_allowed(url: str, approved: Iterable[str] = (), dev_hosts: Iterable[str] = ()) -> bool:
    """Scripts/styles/images a page loads. CDNs are fine unless strict mode is on."""
    if url.startswith(("data:", "blob:", "about:")):
        return True
    outcome, _ = navigation_policy(url, approved, dev_hosts)
    if outcome == "allow":
        return True
    if outcome == "deny":
        return False
    return not domain_policy().strict_subresources


def url_allowed(url: str, approved: Iterable[str] = (), dev_hosts: Iterable[str] = ()) -> tuple[bool, str]:
    """Strict check (no approval path): allowed right now?"""
    outcome, why = navigation_policy(url, approved, dev_hosts)
    return outcome == "allow", why
