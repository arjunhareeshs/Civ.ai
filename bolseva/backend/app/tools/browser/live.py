"""Live mode: watch the agent's browser and take over (e.g. to type an OTP).

- Frames: Chrome DevTools `Page.startScreencast` (JPEG) on the task's page, fanned out to
  WebSocket subscribers. Slow viewers drop old frames; they never slow the agent.
- Input: mouse/keyboard from the viewer is replayed on the page ONLY while the user holds
  control. The agent's own actions are refused while the user holds control (control lock).
- What the user types (OTP, password) goes straight to the page; it is never logged or
  shown to the LLM.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging

from .session_manager import BrowserSessionManager, TaskBrowser

log = logging.getLogger("bolseva.live")

ALLOWED_KEYS = {"Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp",
                "ArrowDown", "Home", "End", "PageUp", "PageDown", "Space"}


class LiveView:
    def __init__(self, manager: BrowserSessionManager, task_id: str, *, quality: int = 60, every_nth: int = 1):
        self.manager = manager
        self.task_id = task_id
        self.quality = quality
        self.every_nth = every_nth
        self.latest: bytes | None = None
        self.meta: dict = {}
        self._subs: set[asyncio.Queue] = set()
        self._cdp = None
        self._tb: TaskBrowser | None = None
        self.frames_sent = 0

    async def start(self) -> None:
        self._tb = await self.manager.get(self.task_id)
        await self._attach(self._tb.page)
        self._tb.listeners.append(lambda page: asyncio.ensure_future(self._attach(page)))

    async def _attach(self, page) -> None:
        if self._cdp is not None:
            with contextlib.suppress(Exception):
                await self._cdp.send("Page.stopScreencast")
                await self._cdp.detach()
        self._cdp = await self._tb.context.new_cdp_session(page)
        self._cdp.on("Page.screencastFrame", self._on_frame)
        w, h = self.manager.viewport
        await self._cdp.send("Page.startScreencast", {
            "format": "jpeg", "quality": self.quality, "maxWidth": w, "maxHeight": h,
            "everyNthFrame": self.every_nth})

    def _on_frame(self, params: dict) -> None:
        self.latest = base64.b64decode(params["data"])
        self.meta = params.get("metadata", {})
        self.frames_sent += 1
        for q in list(self._subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(self.latest)
        cdp = self._cdp
        asyncio.ensure_future(cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]}))

    @contextlib.asynccontextmanager
    async def subscribe(self):
        q: asyncio.Queue = asyncio.Queue(2)
        if self.latest:
            q.put_nowait(self.latest)
        self._subs.add(q)
        try:
            yield q
        finally:
            self._subs.discard(q)

    @property
    def control(self) -> str:
        return self._tb.control if self._tb else "agent"

    async def focused(self) -> dict:
        """Which field has focus: label and type only, never its value (it may be an OTP)."""
        page = self._tb.page
        return await page.evaluate("""() => {
            const el = document.activeElement;
            if (!el || el === document.body) return {editable: false, label: ""};
            const editable = el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName);
            const lab = (el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute("aria-label")
                || el.getAttribute("placeholder") || el.getAttribute("name") || el.id || el.tagName.toLowerCase();
            return {editable, label: String(lab).trim().slice(0, 60), type: el.type || el.tagName.toLowerCase()};
        }""")

    async def user_input(self, ev: dict) -> dict:
        """ev: {type: click, x, y} (0..1 of the frame) | {type: key, key} | {type: text, text} |
        {type: scroll, dy}. Raises PermissionError unless the user holds control.

        Returns an acknowledgement for the app: which field has focus after a click, how much text
        went where, or a ValueError when there is no field to type into."""
        tb = self._tb
        if tb is None or tb.control != "user":
            raise PermissionError("take control first")
        page = tb.page
        w, h = self.manager.viewport
        t = ev.get("type")
        if t == "click":
            x, y = float(ev["x"]), float(ev["y"])
            if not (0 <= x <= 1 and 0 <= y <= 1):
                raise ValueError("click coordinates must be 0..1")
            await page.mouse.click(x * w, y * h)
            return {"ack": "click", "focus": await self.focused()}
        if t == "key":
            key = str(ev.get("key", ""))
            if key not in ALLOWED_KEYS:
                raise ValueError("key not allowed")
            await page.keyboard.press(key)
            return {"ack": "key", "key": key, "focus": await self.focused()}
        if t == "text":
            focus = await self.focused()
            if not focus.get("editable"):
                raise ValueError("No box is selected. Tap the box on the page first, then type.")
            text = str(ev.get("text", ""))[:200]
            await page.keyboard.insert_text(text)
            return {"ack": "text", "chars": len(text), "focus": focus}
        if t == "scroll":
            await page.mouse.wheel(0, max(-2000, min(2000, float(ev.get("dy", 0)))))
            return {"ack": "scroll"}
        raise ValueError(f"unknown input type {t}")

    async def stop(self) -> None:
        if self._cdp is not None:
            with contextlib.suppress(Exception):
                await self._cdp.send("Page.stopScreencast")
                await self._cdp.detach()
        self._cdp = None


class LiveHub:
    """One LiveView per task, started on first viewer."""

    def __init__(self, manager: BrowserSessionManager | None):
        self.manager = manager
        self._views: dict[str, LiveView] = {}

    @property
    def available(self) -> bool:
        return self.manager is not None

    async def view(self, task_id: str) -> LiveView:
        if self.manager is None:
            raise RuntimeError("live view needs the real browser")
        if task_id not in self._views:
            v = LiveView(self.manager, task_id)
            await v.start()
            self._views[task_id] = v
        return self._views[task_id]

    async def close(self, task_id: str) -> None:
        v = self._views.pop(task_id, None)
        if v:
            await v.stop()

    async def shutdown(self) -> None:
        for tid in list(self._views):
            await self.close(tid)
