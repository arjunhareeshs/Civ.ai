"""The browser interface the agent depends on. Real (Playwright) and fake implementations match it."""

from __future__ import annotations

from typing import Literal, Protocol

from ...agent.state import BrowserObservation
from ..registry import ToolResult

Controller = Literal["agent", "user"]


class BrowserService(Protocol):
    async def execute(self, task_id: str, call, value: str | None) -> ToolResult:
        """Run ONE typed call (schemas.BrowserCall), wait for real signals, observe again.
        `value` is the resolved fill value (may be a secret; never logged).
        Raises BrowserError(kind=locator|timeout|site_down|blocked|control|bad_args|other)."""
        ...

    async def observe(self, task_id: str) -> BrowserObservation: ...

    async def screenshot(self, task_id: str, full_page: bool = False) -> bytes | None: ...

    def set_policy(self, task_id: str, approved_domains: list[str]) -> None: ...

    async def set_control(self, task_id: str, who: Controller) -> None: ...

    def control(self, task_id: str) -> Controller: ...

    def has_session(self, task_id: str) -> bool: ...

    async def attach_file(self, task_id: str, name: str, mime: str, data: bytes) -> bool:
        """Put a user-uploaded file into the page's file input (upload handoff). False if the
        task has no browser or the page has no file input."""
        ...

    async def close(self, task_id: str) -> None: ...

    async def shutdown(self) -> None: ...
