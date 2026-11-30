"""PlaywrightBrowserService: observe -> one action -> wait for real signals -> observe again.

Serialises actions per task (one lock per task) and refuses agent actions while the user
holds control in live mode.
"""

from __future__ import annotations

from ..registry import ToolResult
from . import actions, observer, screenshots, waits
from .errors import control_error
from .schemas import READ_ONLY_TOOLS
from .session_manager import BrowserSessionManager


class PlaywrightBrowserService:
    def __init__(self, manager: BrowserSessionManager):
        self.manager = manager

    async def execute(self, task_id: str, call, value: str | None) -> ToolResult:
        tb = await self.manager.get(task_id)
        if tb.control == "user":
            raise control_error()
        async with tb.lock:
            tb.network.reset()
            before_url = tb.page.url
            data = await actions.perform(tb, call, value)
            if call.tool not in READ_ONLY_TOOLS:
                await waits.settle(tb.page)
            notes = await waits.wait_expected(tb.page, before_url, getattr(call, "expected", None))
            obs = await observer.observe_page(tb.page, tabs=len(tb.context.pages))
            if tb.network.blocked:
                notes.append(f"{len(tb.network.blocked)} request(s) blocked by the domain policy")
            return ToolResult(ok=True, observation=obs, network=tb.network.summary(),
                              verification_notes=notes, data=data)

    async def observe(self, task_id: str):
        tb = await self.manager.get(task_id)
        return await observer.observe_page(tb.page, tabs=len(tb.context.pages))

    async def screenshot(self, task_id: str, full_page: bool = False) -> bytes | None:
        tb = self.manager.peek(task_id)
        if tb is None:
            return None
        return await screenshots.capture(tb.page, full_page)

    def set_policy(self, task_id: str, approved_domains: list[str]) -> None:
        self.manager.set_approved(task_id, approved_domains)

    async def set_control(self, task_id: str, who: str) -> None:
        tb = await self.manager.get(task_id)
        tb.control = who
        if who == "user" and not self.manager.headless:
            try:
                await tb.page.bring_to_front()  # the real Chrome window comes up in front of the user
            except Exception:  # noqa: BLE001 - focusing is a courtesy, never a failure
                pass

    def control(self, task_id: str) -> str:
        tb = self.manager.peek(task_id)
        return tb.control if tb else "agent"

    def has_session(self, task_id: str) -> bool:
        return self.manager.has(task_id)

    async def attach_file(self, task_id: str, name: str, mime: str, data: bytes) -> bool:
        tb = self.manager.peek(task_id)
        if tb is None:
            return False
        async with tb.lock:
            inputs = tb.page.locator("input[type=file]")
            if await inputs.count() == 0:
                return False
            # Bytes go straight to Chromium: the decrypted file never touches the disk.
            await inputs.first.set_input_files(files=[{"name": name, "mimeType": mime, "buffer": data}])
            await waits.settle(tb.page)
            return True

    async def close(self, task_id: str) -> None:
        await self.manager.close(task_id)

    async def shutdown(self) -> None:
        await self.manager.shutdown()
