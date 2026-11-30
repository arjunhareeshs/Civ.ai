"""Wire real dependencies from settings. Tests build AgentDeps themselves with fakes."""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Settings
from ..database.repositories import open_store
from ..llm.cache import ResponseCache
from ..memory import MemoryHub
from ..memory.vault import load_or_create_key
from ..tools.browser.base import BrowserService
from ..tools.web_search import SearchProvider, SearchService
from ..tools.web_search.credits import CreditGuard
from .deps import AgentConfig, AgentDeps, AgentLLM
from .runtime import AgentRuntime
from .session import SessionRuntime


@dataclass
class App:
    runtime: AgentRuntime
    sessions: SessionRuntime
    deps: AgentDeps
    browser_manager: object | None = None
    session_idle_s: float = 0
    voice: object | None = None   # api.voice_rooms.VoiceRooms when LiveKit is configured
    features: dict | None = None  # {"ai", "search", "voice"}: which keys are set
    upload_max_bytes: int = 10 * 1024 * 1024
    _closed: bool = False

    async def close(self) -> None:
        """Release the browser and the database connection. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        try:
            await self.deps.browser.shutdown()
        finally:
            await self.deps.store.close()


def build_search(settings: Settings, provider: SearchProvider | None = None) -> SearchService:
    if provider is None and (key := settings.tavily_key()):
        from ..tools.web_search.tavily_provider import TavilyProvider

        provider = TavilyProvider(key)
    state = settings.llm_state_dir
    return SearchService(
        provider,
        CreditGuard(state / f"search_credits.{provider.name if provider else 'none'}.json",
                    settings.tavily_monthly_credits),
        ResponseCache(state / "search_cache.sqlite", settings.search_cache_ttl_s, enabled=True),
    )


async def build_app(
    settings: Settings, *, llm: AgentLLM | None = None, browser: BrowserService | None = None,
    search_provider: SearchProvider | None = None, extra_dev_hosts: list[str] | None = None,
) -> App:
    if llm is None:
        from ..llm import get_llm

        llm = get_llm()
    dev_hosts = settings.dev_hosts() + (extra_dev_hosts or [])
    manager = None
    if browser is None:
        from ..tools.browser.service import PlaywrightBrowserService
        from ..tools.browser.session_manager import BrowserSessionManager

        manager = BrowserSessionManager(headless=settings.browser_headless, slow_mo_ms=settings.browser_slow_mo_ms,
                                        dev_hosts=dev_hosts)
        browser = PlaywrightBrowserService(manager)
    store = await open_store(settings)
    key = load_or_create_key(settings.vault_key.get_secret_value() or None, settings.vault_key_file)
    deps = AgentDeps(
        llm=llm, store=store, memory=MemoryHub.build(store, key, settings.artifacts_dir), browser=browser,
        search=build_search(settings, search_provider),
        config=AgentConfig(dev_hosts=dev_hosts, helpline=settings.agent_helpline),
    )
    rt = AgentRuntime(deps)
    voice = None
    if settings.livekit_ready():
        from ..api.voice_rooms import VoiceRooms

        voice = VoiceRooms(server_url=settings.livekit_url, public_url=settings.livekit_public_url,
                           api_key=settings.livekit_api_key,
                           api_secret=settings.livekit_api_secret.get_secret_value())
    return App(rt, SessionRuntime(rt), deps, manager, session_idle_s=settings.session_idle_timeout_s,
               voice=voice, upload_max_bytes=settings.upload_max_mb * 1024 * 1024, features=settings.features())
