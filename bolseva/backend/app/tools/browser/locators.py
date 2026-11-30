"""Target -> Playwright locator. Accessibility-aware, frame-aware, never coordinates."""

from __future__ import annotations

from .errors import BrowserError
from .schemas import LocatorKind, Target

ROLES = {"button", "link", "checkbox", "radio", "combobox", "textbox", "tab", "menuitem", "option",
         "switch", "listbox", "searchbox", "spinbutton", "heading", "cell", "row"}

# SPA pages can render the target after settle(); wait a bounded moment before "not found".
APPEAR_MS = 1500


def _in(scope, t: Target):
    k = t.kind
    if k == LocatorKind.ROLE:
        role = (t.role or "button").lower()
        if role not in ROLES:
            raise BrowserError("bad_args", f"unknown role '{role}'")
        return scope.get_by_role(role, name=t.value, exact=t.exact)
    if k == LocatorKind.LABEL:
        return scope.get_by_label(t.value, exact=t.exact)
    if k == LocatorKind.PLACEHOLDER:
        return scope.get_by_placeholder(t.value, exact=t.exact)
    if k == LocatorKind.TEST_ID:
        return scope.get_by_test_id(t.value)
    return scope.get_by_text(t.value, exact=t.exact)


def _visible_first(loc):
    """Prefer the visible match: pages duplicate navs/buttons into hidden layers for mobile.

    Locators auto-wait, so if nothing is visible yet this waits for a visible match
    instead of acting on a hidden duplicate.
    """
    return loc.filter(visible=True).first


async def _find(scope, t: Target, wait_ms: int):
    loc = _in(scope, t)
    try:
        await loc.first.wait_for(state="attached", timeout=wait_ms)
    except Exception:  # noqa: BLE001 - nothing appeared; count() below decides
        pass
    return _visible_first(loc) if await loc.count() else None


async def resolve(page, t: Target, wait_ms: int = APPEAR_MS):
    """First visible match in the main frame, then in child frames (government sites love iframes)."""
    found = await _find(page, t, wait_ms)
    if found is not None:
        return found
    for frame in page.frames[1:]:
        try:
            found = await _find(frame, t, max(250, wait_ms // 3))
            if found is not None:
                return found
        except Exception:  # noqa: BLE001 - detached frame
            continue
    # Fallback: a role target whose name is visible text (e.g. a styled <div> button).
    if t.kind == LocatorKind.ROLE:
        alt = page.get_by_text(t.value, exact=t.exact)
        if await alt.count():
            return _visible_first(alt)
        try:
            await alt.first.wait_for(state="attached", timeout=wait_ms)
        except Exception:  # noqa: BLE001
            pass
        if await alt.count():
            return _visible_first(alt)
    raise BrowserError("locator", f"no {t.describe()} on the page")
