"""Masked screenshots: password, OTP and ID inputs are blacked out before pixels leave Chromium."""

from __future__ import annotations

from functools import cache

from ...knowledge import ui_signals


@cache
def mask_selectors() -> list[str]:
    sel = ["input[type=password]", "input[autocomplete=one-time-code]"]
    for w in ui_signals().sensitive_field_words:
        sel += [f"input[name*={w} i]", f"input[id*={w} i]", f"input[aria-label*={w} i]",
                f"input[placeholder*={w} i]"]
    return sel


async def capture(page, full_page: bool = False) -> bytes:
    masks = [page.locator(s) for s in mask_selectors()]
    return await page.screenshot(full_page=full_page, mask=masks, type="png")
