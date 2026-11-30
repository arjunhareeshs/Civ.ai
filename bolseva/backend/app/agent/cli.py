"""Text chat with the real agent (real LLM + Tavily; uses credits).

    cd backend
    uv run python -m app.agent.cli                       # headless browser
    uv run python -m app.agent.cli --live                # visible browser window (live mode)
    uv run python -m app.agent.cli --site path/to/site.json --live   # local mock site from a SiteSpec

Commands: 'quit' to exit. Background jobs (follow-ups, continuations) run while you chat.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from ..config import get_settings
from ..tools.http.mock_site import MockSite
from ..tools.http.site_spec import SiteSpec
from ..workers.task_worker import TaskWorker
from .factory import build_app


async def main(args: argparse.Namespace) -> None:
    settings = get_settings()
    if args.live:
        settings.browser_headless = False
        settings.browser_slow_mo_ms = settings.browser_slow_mo_ms or 250
    site = MockSite(SiteSpec.load(Path(args.site))).__enter__() if args.site else None
    if site:
        print(f"Mock site '{site.spec.name}': {site.base_url}  (mention this URL to the agent)")
    app = await build_app(settings, extra_dev_hosts=["127.0.0.1"] if site else None)
    worker = TaskWorker(app.runtime, poll_s=1.0)
    stop = asyncio.Event()
    bg = asyncio.create_task(worker.run_forever(stop))
    start = await app.sessions.start(args.user)
    for r in start.replies:
        print(f"bolseva> {r.text}")
    try:
        while True:
            text = await asyncio.to_thread(input, "you> ")
            if text.strip().lower() in ("quit", "exit"):
                break
            r = await app.sessions.say(start.session.session_id, text)
            for reply in r.extra + r.replies:
                print(f"bolseva> {reply.text}" + (f"   [{' / '.join(reply.choices)}]" if reply.choices else ""))
            print(f"         (task {r.task.task_id[:8]} · {r.task.stage.value} · {r.task.status.value})")
            if r.task.pending_handoff:
                input("         [live] do the step in the browser window, then press Enter... ")
                r = await app.sessions.return_control(r.task.task_id)
                for reply in r.replies:
                    print(f"bolseva> {reply.text}")
    finally:
        print("session summary:", await app.sessions.end(start.session.session_id))
        stop.set()
        await bg
        await app.close()
        if site:
            site.__exit__(None, None, None)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.WARNING)
    p = argparse.ArgumentParser()
    p.add_argument("--live", action="store_true", help="visible browser window")
    p.add_argument("--site", help="SiteSpec JSON for a local mock site")
    p.add_argument("--user", default="cli-user")
    asyncio.run(main(p.parse_args()))
