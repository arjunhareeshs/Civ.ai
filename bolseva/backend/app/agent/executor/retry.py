"""Retry rules per tool error kind. Locator errors are not retried here: verify/replan handles them."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable

from ...tools.registry import ToolError, ToolResult

RETRIES = {"timeout": 2, "site_down": 1, "other": 1}
BASE_DELAY_S = 0.5


async def with_retry(
    fn: Callable[[], Awaitable[ToolResult]], *, retry_allowed: bool, base_delay_s: float = BASE_DELAY_S
) -> ToolResult:
    """Run fn; convert ToolError into a failed ToolResult after the allowed retries.

    `retry_allowed=False` for high-risk actions: a submit that timed out may have gone through,
    so it is never blindly repeated.
    """
    attempt = 0
    while True:
        try:
            return await fn()
        except ToolError as e:
            limit = RETRIES.get(e.kind, 0) if retry_allowed else 0
            if attempt >= limit:
                return ToolResult(ok=False, status="error", error=str(e), error_kind=e.kind)
            attempt += 1
            await asyncio.sleep(base_delay_s * 2 ** (attempt - 1) * random.uniform(0.5, 1.0))
