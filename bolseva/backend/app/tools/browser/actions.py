"""Perform one typed browser call with Playwright. Auto-waiting locators; no fixed sleeps."""

from __future__ import annotations

import re
from functools import partial

from . import lazy_load, screenshots, scripts
from .errors import BrowserError
from .locators import resolve

ACTION_MS = 8000
NAV_MS = 25000

_STALE_RX = re.compile(r"stale|detached|not attached|no longer in the dom|intercepts pointer", re.I)


def _map_error(e: Exception, blocked: list[str]) -> BrowserError:
    from playwright.async_api import TimeoutError as PwTimeout

    if isinstance(e, BrowserError):
        return e
    if isinstance(e, PwTimeout):
        return BrowserError("timeout", str(e).splitlines()[0][:200])
    msg = str(e).splitlines()[0][:200]
    if blocked or "ERR_BLOCKED_BY_CLIENT" in msg:
        return BrowserError("blocked", f"request blocked by policy: {(blocked or [msg])[0]}")
    if _STALE_RX.search(msg):
        return BrowserError("locator", f"{msg} (the page changed while acting; read the page again)")
    if any(k in msg for k in ("ERR_NAME_NOT_RESOLVED", "ERR_CONNECTION", "ERR_TIMED_OUT", "ERR_ADDRESS")):
        return BrowserError("site_down", msg)
    return BrowserError("other", msg)


async def _act_with_retry(page, target, action):
    """Resolve, scroll into view, act. If the page re-rendered mid-action, resolve once more.

    The second failure propagates; `_map_error` turns stale errors into kind=locator so the
    planner re-reads the page instead of repeating a doomed call.
    """
    loc = await resolve(page, target)
    try:
        await loc.scroll_into_view_if_needed(timeout=ACTION_MS)
        return await action(loc)
    except Exception as e:  # noqa: BLE001
        if not _STALE_RX.search(str(e)):
            raise
        loc = await resolve(page, target)
        await loc.scroll_into_view_if_needed(timeout=ACTION_MS)
        return await action(loc)


async def _read_loc(loc, max_chars: int) -> dict:
    text = await loc.inner_text(timeout=ACTION_MS)
    return {"text": text[:max_chars]}


async def _fill_loc(loc, value: str) -> dict:
    await loc.fill(value or "", timeout=ACTION_MS)
    return {}


async def _touch_loc(loc, call, option: str) -> dict:
    if call.action == "click":
        await loc.click(timeout=ACTION_MS)
    elif call.action == "check":
        await loc.check(timeout=ACTION_MS)
    elif call.action == "uncheck":
        await loc.uncheck(timeout=ACTION_MS)
    else:
        try:
            await loc.select_option(label=option, timeout=ACTION_MS)
        except Exception:  # noqa: BLE001 - some sites only match by value
            await loc.select_option(value=option, timeout=ACTION_MS)
    return {}


async def _wait_visible(loc, timeout_ms: int) -> dict:
    await loc.wait_for(state="visible", timeout=timeout_ms)
    return {}


async def perform(tb, call, value: str | None) -> dict:
    page = tb.page
    t = call.tool
    try:
        if t == "navigate":
            tb.profile = call.profile
            resp = await page.goto(call.url, wait_until="domcontentloaded", timeout=NAV_MS)
            if resp is not None and resp.status >= 400:
                raise BrowserError("site_down" if resp.status >= 500 else "other", f"HTTP {resp.status} for {call.url}")
            return {}
        if t == "read":
            if call.target:
                return await _act_with_retry(page, call.target, partial(_read_loc, max_chars=call.max_characters))
            text = await scripts.run(page, "extract_visible_text", {"max": call.max_characters})
            return {"text": text[: call.max_characters]}
        if t == "write":
            tb.profile = "interactive"
            return await _act_with_retry(page, call.target, partial(_fill_loc, value=value or ""))
        if t == "touch":
            tb.profile = "interactive"
            return await _act_with_retry(page, call.target,
                                         partial(_touch_loc, call=call, option=value or call.option or ""))
        if t == "press":
            await page.keyboard.press(call.key)
            return {}
        if t == "wait_for_state":
            if call.target:
                return await _act_with_retry(page, call.target, partial(_wait_visible, timeout_ms=call.timeout_ms))
            if call.visible_text:
                await page.get_by_text(call.visible_text, exact=False).first.wait_for(
                    state="visible", timeout=call.timeout_ms)
            return {}
        if t == "screenshot":
            return {"png": await screenshots.capture(page, call.full_page)}
        if t == "run_script":
            result = await scripts.run(page, call.script_id, call.arguments)
            return {"result": result}
        if t == "scroll":
            return await lazy_load.scroll_until_stable(page, call.max_steps)
        if t == "back":
            await page.go_back(wait_until="domcontentloaded", timeout=NAV_MS)
            return {}
        raise BrowserError("bad_args", f"unknown tool {t}")
    except Exception as e:  # noqa: BLE001
        raise _map_error(e, tb.network.blocked) from e
