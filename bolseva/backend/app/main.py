"""ASGI entry point.

    cd backend
    uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
    # then open http://127.0.0.1:8000  (BROWSER_HEADLESS=false also opens a real window)
"""

from __future__ import annotations

import asyncio
import contextlib
import sys

from fastapi import FastAPI

from .agent.factory import build_app
from .api.server import create_api
from .config import get_settings

if sys.platform == "win32":  # Playwright needs subprocess support from the event loop
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


class _Lazy:
    """Build the real app inside the server's event loop (aiosqlite/Playwright bind to it)."""

    def __init__(self) -> None:
        self._api: FastAPI | None = None
        self._lock = asyncio.Lock()

    async def __call__(self, scope, receive, send):
        if self._api is None:
            async with self._lock:
                if self._api is None:
                    # The server owns the app: the DB connection and browser close on shutdown.
                    self._api = create_api(await build_app(get_settings()), owns_app=True)
        if scope["type"] == "lifespan":
            async with self._api.router.lifespan_context(self._api):
                await _lifespan_loop(receive, send)
            return
        await self._api(scope, receive, send)


async def _lifespan_loop(receive, send):
    while True:
        msg = await receive()
        if msg["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        elif msg["type"] == "lifespan.shutdown":
            with contextlib.suppress(Exception):
                await send({"type": "lifespan.shutdown.complete"})
            return


app = _Lazy()
