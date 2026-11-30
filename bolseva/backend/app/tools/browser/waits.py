"""Wait for real signals, never fixed sleeps."""

from __future__ import annotations

import asyncio

from .locators import resolve
from .schemas import ExpectedState

SETTLE_MS = 1500


async def settle(page, timeout_ms: int = 15000) -> None:
    """DOM ready, then a short bounded network-idle wait (ignored if the page polls forever)."""
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        pass
    try:
        await page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
    except Exception:  # noqa: BLE001
        pass


async def _expect_url_changed(page, before_url: str, timeout_ms: int) -> str | None:
    try:
        await page.wait_for_url(lambda u: u != before_url, timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        return "expected the page address to change, it did not"
    return None


async def _expect_text(page, text: str, timeout_ms: int) -> str | None:
    try:
        await page.get_by_text(text, exact=False).first.wait_for(state="visible", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        return f"expected text '{text}' did not appear"
    return None


async def _expect_target(page, target, timeout_ms: int) -> str | None:
    try:
        loc = await resolve(page, target)
        await loc.wait_for(state="visible", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        return f"expected {target.describe()} did not appear"
    return None


async def wait_expected(page, before_url: str, exp: ExpectedState | None, timeout_ms: int = 10000) -> list[str]:
    """Returns notes for expectations that were not met (empty = all met).

    Checks run concurrently: the step costs the slowest expectation, not their sum.
    """
    if exp is None or exp.is_empty():
        return []
    checks: list[asyncio.Future] = []
    if exp.url_changes:
        checks.append(asyncio.ensure_future(_expect_url_changed(page, before_url, timeout_ms)))
    for text in exp.visible_text:
        checks.append(asyncio.ensure_future(_expect_text(page, text, timeout_ms)))
    if exp.target_appears is not None:
        checks.append(asyncio.ensure_future(_expect_target(page, exp.target_appears, timeout_ms)))
    notes = await asyncio.gather(*checks)
    return [n for n in notes if n]
