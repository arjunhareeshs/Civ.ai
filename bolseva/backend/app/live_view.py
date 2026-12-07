from __future__ import annotations

"""Live mode: watch the agent's browser and take over (e.g. to type an OTP).

- Frames: Chrome DevTools `Page.startScreencast` (JPEG) on the task's page, fanned out to
  WebSocket subscribers. Slow viewers drop old frames; they never slow the agent.
- Input: mouse/keyboard from the viewer is replayed on the page ONLY while the user holds
  control. The agent's own actions are refused while the user holds control (control lock).
- What the user types (OTP, password) goes straight to the page; it is never logged or
  shown to the LLM.
"""


import asyncio
import base64
import contextlib
import logging


log = logging.getLogger("bolseva.live")

ALLOWED_KEYS = {"Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp",
                "ArrowDown", "Home", "End", "PageUp", "PageDown", "Space", "Shift+Tab"}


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
        self._listener = None
        self.frames_sent = 0

    async def start(self) -> None:
        self._tb = await self.manager.get(self.task_id)
        await self._attach(self._tb.page)
        self._listener = lambda page: asyncio.ensure_future(self._attach(page))
        self._tb.listeners.append(self._listener)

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
        await self.refresh_frame()

    async def refresh_frame(self) -> None:
        """Force an immediate JPEG frame so static pages render cleanly without waiting for DOM mutations."""
        if self._cdp is None:
            return
        with contextlib.suppress(Exception):
            res = await self._cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": self.quality})
            raw_b64 = res.get("data") if isinstance(res, dict) else None
            if raw_b64:
                self._broadcast(base64.b64decode(raw_b64), {})

    def _broadcast(self, raw: bytes, meta: dict) -> None:
        self.latest = raw
        self.meta = meta
        self.frames_sent += 1
        for q in list(self._subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(self.latest)

    def _on_frame(self, params: dict) -> None:
        self._broadcast(base64.b64decode(params["data"]), params.get("metadata", {}))
        cdp = self._cdp
        if cdp is not None:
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
        """Co-pilot manual interaction: left/right/middle click, key, text, scroll.
        Always available to the human co-pilot and serialized cleanly with AI actions via `tb.lock`."""
        tb = self._tb
        if tb is None:
            raise ValueError("no active browser page")
        async with tb.lock:
            page = tb.page
            w, h = self.manager.viewport
            t = ev.get("type")
            if t == "click":
                x, y = float(ev["x"]), float(ev["y"])
                if not (0 <= x <= 1 and 0 <= y <= 1):
                    raise ValueError("click coordinates must be 0..1")
                button = ev.get("button", "left")
                if button not in ("left", "right", "middle"):
                    button = "left"
                click_count = max(1, min(3, int(ev.get("clickCount", 1))))
                await page.mouse.click(x * w, y * h, button=button, click_count=click_count)
                await self.refresh_frame()
                return {"ack": "click", "button": button, "focus": await self.focused()}
            if t == "key":
                key = str(ev.get("key", ""))
                if key not in ALLOWED_KEYS:
                    raise ValueError("key not allowed")
                await page.keyboard.press(key)
                await self.refresh_frame()
                return {"ack": "key", "key": key, "focus": await self.focused()}
            if t == "text":
                focus = await self.focused()
                if not focus.get("editable"):
                    raise ValueError("Tap the box on the page first, then type.")
                text = str(ev.get("text", ""))[:200]
                await page.keyboard.insert_text(text)
                await self.refresh_frame()
                return {"ack": "text", "chars": len(text), "focus": focus}
            if t == "scroll":
                await page.mouse.wheel(0, max(-2000, min(2000, float(ev.get("dy", 0)))))
                await self.refresh_frame()
                return {"ack": "scroll"}
            raise ValueError(f"unknown input type {t}")

    async def stop(self) -> None:
        if self._tb is not None and self._listener is not None:
            with contextlib.suppress(ValueError):
                self._tb.listeners.remove(self._listener)
            self._listener = None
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