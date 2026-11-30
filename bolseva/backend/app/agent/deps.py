"""Everything a node needs, injected once. Tests swap in fakes; nodes never import globals."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, TypeAdapter

from ..memory import MemoryHub
from ..memory.privacy import scrub
from ..tools.browser.base import BrowserService
from ..tools.browser.schemas import BrowserCall
from ..tools.registry import ToolCall, ToolError, ToolRegistry, ToolResult, ToolSpec
from ..tools.web_search import ResearchRequest, SearchService
from .events import AgentEvent, EventBus
from .executor.dispatcher import Dispatcher
from .executor.scheduler import LoopCaps
from .policies.engine import Limits

T = TypeVar("T", bound=BaseModel)
_CALL = TypeAdapter(BrowserCall)


class AgentLLM(Protocol):
    """The slice of app.llm.LLMClient the agent uses. Fakes implement just this."""

    async def generate_json(
        self, messages: Any, schema: type[T], *, system: str | None = None, prefer: str = "fast",
        temperature: float | None = None, max_output_tokens: int | None = None, use_cache: bool = True,
    ) -> T: ...


@dataclass(frozen=True)
class AgentConfig:
    dev_hosts: Sequence[str] = ()  # exact private hosts allowed in dev (local mock sites)
    helpline: str = ""  # fallback only; the procedure's official helpline is preferred
    limits: Limits = field(default_factory=Limits)
    caps: LoopCaps = field(default_factory=LoopCaps)
    recent_turns_window: int = 8
    packet_token_cap: int = 3500
    approval_ttl_s: int = 600
    max_repairs: int = 2
    max_locator_retries: int = 2
    max_stage_steps: int = 25
    follow_up_delay_s: int = 24 * 3600
    reminder_delay_s: int = 24 * 3600
    site_retry_delay_s: int = 30 * 60
    llm_retry_delay_s: int = 60
    lease_ttl_s: float = 120.0
    screenshot_milestones: bool = True


@dataclass
class AgentDeps:
    llm: AgentLLM
    store: Any  # SqliteStore
    memory: MemoryHub
    browser: BrowserService
    search: SearchService
    config: AgentConfig
    bus: EventBus = field(default_factory=EventBus)
    registry: ToolRegistry = field(default_factory=ToolRegistry)
    clock: Callable[[], float] = time.time
    dispatcher: Dispatcher | None = None

    @property
    def vault(self):
        return self.memory.vault

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc)

    def emit(self, type_: str, task, **data) -> None:
        self.bus.publish(AgentEvent(type=type_, task_id=task.task_id, session_id=task.session_id, data=data))

    def __post_init__(self) -> None:
        if "browser" not in self.registry.names():
            self.registry.register(ToolSpec("browser", "One typed browser action", "medium",
                                            self._browser_tool, ["browse", "fill_form", "read_page"]))
        if "web_search" not in self.registry.names():
            self.registry.register(ToolSpec("web_search", "Research official sources", "low",
                                            self._search_tool, ["research"]))
        if self.dispatcher is None:
            self.dispatcher = Dispatcher(self.registry, self.store, self.memory.vault)

    async def save_png(self, task_id: str, png: bytes, title: str, kind: str = "screenshot") -> str:
        task = await self.store.get_task(task_id)
        ref = await self.memory.artifacts.put(
            user_id=task.user_id if task else "unknown", session_id=task.session_id if task else None,
            task_id=task_id, kind=kind, data=png, mime="image/png", title=title,
        )
        return ref.artifact_id

    async def known_secrets(self, task_id: str) -> list[str]:
        """Plain values of every secret this task holds (vaulted facts), for exact scrubbing."""
        task = await self.store.get_task(task_id)
        refs = [f.secret_ref for f in task.facts.values() if f.secret_ref] if task else []
        return await self.memory.vault.values(refs)

    async def scrub_result(self, task_id: str, result: ToolResult, extra: str | None = None) -> ToolResult:
        """Nothing a page echoes back (a typed ID, a confirmation screen) leaves as plain text."""
        known = await self.known_secrets(task_id) + ([extra] if extra else [])
        if not known:
            return result
        obs = result.observation
        if obs is not None:
            obs.text = scrub(obs.text, known)
            obs.errors = [scrub(e, known) for e in obs.errors]
            obs.dialogs = [scrub(d, known) for d in obs.dialogs]
            obs.tables = [[[scrub(c, known) for c in row] for row in t] for t in obs.tables]
            for f in obs.fields:
                f.value = scrub(f.value, known)
            from ..tools.browser.observer import page_hash

            obs.page_hash = page_hash(obs)
        if "text" in result.data:
            result.data["text"] = scrub(result.data["text"], known)
        if "result" in result.data:
            import json

            result.data["result"] = json.loads(scrub(json.dumps(result.data["result"], ensure_ascii=False), known))
        return result

    async def _browser_tool(self, call: ToolCall) -> ToolResult:
        bc = _CALL.validate_python(call.args)
        result = await self.browser.execute(call.task_id, bc, call.secret_value)
        result = await self.scrub_result(call.task_id, result, call.secret_value)
        png = result.data.pop("png", None)
        if png:  # bytes never go into the ledger or the LLM: store as an encrypted artifact
            result.artifact_ids.append(await self.save_png(call.task_id, png, f"screenshot ({bc.reason})"))
        return result

    async def _search_tool(self, call: ToolCall) -> ToolResult:
        if not self.search.available:
            raise ToolError("unavailable", "web search is not configured")
        req = ResearchRequest(service=call.args["service"], region=call.args.get("region"),
                              queries=call.args.get("queries") or [], purpose=call.args.get("purpose") or
                              "official_process", language=call.args.get("language") or "en")
        bundle = await self.search.research(req)
        return ToolResult(ok=True, data={"bundle": bundle.model_dump(mode="json")})
