"""Load lazy / infinite-scroll content in bounded steps until the page stops growing."""

from __future__ import annotations

from . import scripts
from .schemas import ScriptId


async def scroll_until_stable(page, max_steps: int = 8) -> dict:
    stable, steps = 0, 0
    info = await scripts.run(page, ScriptId.DETECT_SCROLL_CONTAINER)
    last_h = info["scroll_height"]
    for steps in range(1, max_steps + 1):
        await page.mouse.wheel(0, max(300, int(info["client_height"] * 0.9)))
        try:  # wait for new content: height grows or network settles; bounded
            await page.wait_for_function(
                "(h) => (document.scrollingElement || document.documentElement).scrollHeight > h",
                arg=last_h, timeout=1200)
        except Exception:  # noqa: BLE001
            pass
        info = await scripts.run(page, ScriptId.DETECT_SCROLL_CONTAINER)
        if info["scroll_height"] <= last_h:
            stable += 1
            if stable >= 2:
                break
        else:
            stable = 0
            last_h = info["scroll_height"]
    return {"steps": steps, "scroll_height": last_h}
