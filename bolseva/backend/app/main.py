"""ASGI entrypoint: `uvicorn app.main:app --host 127.0.0.1 --port 8000`."""

from __future__ import annotations

import asyncio
import sys

from .agent.session import build_app
from .api import create_api
from .config import get_settings

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


class _Lazy:
    def __init__(self):
        self._inner = None

    async def _build(self):
        return create_api(await build_app(get_settings()), owns_app=True)

    async def __call__(self, scope, receive, send):
        if self._inner is None:
            self._inner = await self._build()
            if scope["type"] == "lifespan":
                await self._inner(scope, receive, send)
                return
        await self._inner(scope, receive, send)


app = _Lazy()
