"""One Chromium process, one isolated context per task. Never shares cookies between tasks/users.

Profiles:  fast_read   -> images, media and fonts blocked (reading official guidance)
           interactive -> everything an official form needs
Every request passes the domain guard; main-frame navigations are strict, sub-resources only
refuse private/blocked hosts (unless strict_subresources is set in domains.yaml).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from ...agent.policies.permissions import navigation_policy, subresource_allowed
from .network import NetworkRecorder

log = logging.getLogger("bolseva.browser")

HEAVY = {"image", "media", "font"}


@dataclass
class TaskBrowser:
    task_id: str
    context: object
    page: object
    network: NetworkRecorder
    approved: set[str] = field(default_factory=set)
    profile: str = "interactive"
    control: str = "agent"
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    listeners: list = field(default_factory=list)  # live-view hooks (page swapped, etc.)


class BrowserSessionManager:
    def __init__(self, *, headless: bool = True, slow_mo_ms: int = 0, dev_hosts: list[str] | None = None,
                 viewport: tuple[int, int] = (1280, 800)):
        self.headless = headless
        self.slow_mo_ms = slow_mo_ms
        self.dev_hosts = list(dev_hosts or [])
        self.viewport = viewport
        self._pw = None
        self._browser = None
        self._tasks: dict[str, TaskBrowser] = {}
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._browser is None:
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(headless=self.headless, slow_mo=self.slow_mo_ms)

    def has(self, task_id: str) -> bool:
        return task_id in self._tasks

    def peek(self, task_id: str) -> TaskBrowser | None:
        return self._tasks.get(task_id)

    async def get(self, task_id: str, storage_state: dict | None = None) -> TaskBrowser:
        async with self._lock:
            if task_id in self._tasks:
                return self._tasks[task_id]
            await self.start()
            w, h = self.viewport
            context = await self._browser.new_context(
                accept_downloads=False, service_workers="block", viewport={"width": w, "height": h},
                storage_state=storage_state, locale="en-IN", timezone_id="Asia/Kolkata",
            )
            page = await context.new_page()
            tb = TaskBrowser(task_id, context, page, NetworkRecorder())
            tb.network.attach(page)
            await context.route("**/*", self._guard(tb))
            context.on("page", lambda p: self._adopt(tb, p))
            self._tasks[task_id] = tb
            return tb

    def _adopt(self, tb: TaskBrowser, page) -> None:
        """A popup or new tab opened: follow it."""
        tb.page = page
        tb.network.attach(page)
        for cb in tb.listeners:
            try:
                cb(page)
            except Exception:  # noqa: BLE001
                log.exception("page listener failed")

    def _guard(self, tb: TaskBrowser):
        async def guard(route, request):
            url = request.url
            if tb.profile == "fast_read" and request.resource_type in HEAVY:
                await route.abort("blockedbyclient")
                return
            try:
                main = request.is_navigation_request() and request.frame.parent_frame is None
            except Exception:  # noqa: BLE001
                main = False
            if main:
                outcome, why = navigation_policy(url, tb.approved, self.dev_hosts)
                ok = outcome == "allow"
            else:
                ok, why = subresource_allowed(url, tb.approved, self.dev_hosts), "sub-resource blocked"
            if ok:
                await route.continue_()
            else:
                tb.network.blocked.append(url[:150])
                log.warning("blocked %s: %s", url[:120], why)
                await route.abort("blockedbyclient")

        return guard

    def set_approved(self, task_id: str, domains: list[str]) -> None:
        if task_id in self._tasks:
            self._tasks[task_id].approved = set(domains)

    async def storage_state(self, task_id: str) -> dict | None:
        tb = self._tasks.get(task_id)
        return await tb.context.storage_state() if tb else None

    async def close(self, task_id: str) -> None:
        tb = self._tasks.pop(task_id, None)
        if tb:
            await tb.context.close()

    async def shutdown(self) -> None:
        for tid in list(self._tasks):
            await self.close(tid)
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        self._browser = self._pw = None
