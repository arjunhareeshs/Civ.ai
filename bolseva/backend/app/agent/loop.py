"""ReAct agent loop on LangGraph.

One user turn = one invocation of a compiled StateGraph:

    START -> intake -> reason -> act -> observe -> reason ... -> finish -> END

* intake  - language lock, privacy, deterministic fast-paths, pending question/approval/handoff
* reason  - one native tool-step LLM call (EN+TA) + repeat/completion guards
* act     - guarded tool execution (domain policy, commit-action approval)
* observe - record the result, advance the stage, detect handoffs, loop until the step cap
* finish  - scrub, log and persist replies

Tools are declared once in ``tools.py`` (CATALOGUE). The LLM receives ``AGENT_TOOLS`` built from
it; its function call comes back as ``PlanOut``; ``tool_for(plan.action).executor`` routes it:
control -> handled in reason, search -> SearchService, browser -> guard -> Playwright Chromium.
Limits, model tier, token budgets and timers come from ``Settings`` (``AGENT_*`` env vars).

Render the graph: ``python -m app.agent.loop`` (writes LangGraph_graph.png next to this file).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Protocol, TypeVar

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel

from ..browser import (
    Back,
    BrowserError,
    BrowserService,
    Dismiss,
    Evaluate,
    Find,
    Navigate,
    Press,
    Read,
    Reload,
    Screenshot,
    Scroll,
    Target,
    Touch,
    WaitForState,
    Write,
)
from ..config import Settings
from ..files import parse_uploaded_file, sanitize_filename, sniff_mime
from ..llm import Image, LLMClient, LLMError, Message
from ..memory_store import MemoryHub, build_packet, gather, reusable, summarize, trim_turns
from ..privacy import Context, protect, scrub
from ..search import ResearchRequest, SearchService, verify as verify_procedure
from .guard import (
    HANDOFF_FLAGS,
    Limits,
    action_hash,
    budget_left,
    classify,
    clear_no,
    clear_yes,
    completion_evidence,
    detect_command,
    detect_language,
    extract_digits,
    group_digits,
    host_of,
    is_commit_label,
    is_emergency,
    navigation_policy,
    sanitize_tts_text,
    say,
)
from .tools import AGENT_TOOLS, ActionKind, FactUpdate, PlanOut, tool_for, tool_reference  # noqa: F401  (re-exported)
from .state import (
    AgentEvent,
    Approval,
    BrowserObservation,
    Event,
    EventBus,
    Fact,
    Handoff,
    Procedure,
    Question,
    ReActState,
    Reply,
    Source,
    Stage,
    Status,
    StuckState,
    TaskState,
    ToolError,
    ToolResult,
    Turn,
    can_transition,
    utcnow,
)

log = logging.getLogger("bolseva.agent")

PROMPT_PATH = Path(__file__).with_name("prompt.md")
_SYSTEM_PROMPT = (PROMPT_PATH.read_text("utf-8") if PROMPT_PATH.exists() else "").replace(
    "{{TOOL_REFERENCE}}", tool_reference()  # generated from tools.CATALOGUE: never out of date
)

_STEP_DETAIL_CHARS = {"run_js": 1500, "find": 300}  # tool output the planner must actually see

GRAPH_PNG_PATH = Path(__file__).with_name("LangGraph_graph.png")

# The stored event this turn answers. A ContextVar (not an attribute on the shared runtime) so
# concurrent turns on different tasks never mark each other's events as processed.
_TURN_EVENT_ID: ContextVar[str | None] = ContextVar("bolseva_turn_event_id", default=None)

T = TypeVar("T")


class TaskBusy(Exception):
    pass


class TaskStore(Protocol):
    """The slice of SqliteStore / PostgresStore the runtime uses."""

    def clock(self) -> float: ...
    async def create_task(self, task: TaskState) -> None: ...
    async def get_task(self, task_id: str) -> TaskState | None: ...
    async def save_task(self, task: TaskState, processed_event_id: str | None = None) -> None: ...
    async def acquire_lease(self, task_id: str, owner: str, ttl_s: float) -> bool: ...
    async def release_lease(self, task_id: str, owner: str) -> None: ...
    async def event_status(self, event_id: str) -> bool | None: ...
    async def append_event(self, event: Event, processed: bool = False) -> bool: ...
    async def audit(self, task_id: str, kind: str, data: dict[str, Any]) -> None: ...
    async def schedule_job(self, task_id: str, run_at: float, reason: str) -> Any: ...


async def _with_timeout(aw: Awaitable[T], seconds: float, what: str) -> T:
    """Bound one external call so a hung LLM / browser / search can never hold a task forever."""
    try:
        return await asyncio.wait_for(aw, timeout=seconds)
    except asyncio.TimeoutError as e:
        raise TimeoutError(f"{what} timed out after {seconds:.0f}s") from e


def _node(fn: Callable[[AgentRuntime, ReActState], Awaitable[dict[str, Any]]]):
    """Run a graph node on its own copy of the mutable state and return that copy as the update.

    Nodes never mutate the state they were given, so a retried or checkpointed node starts from
    exactly the state LangGraph recorded for it.
    """

    @functools.wraps(fn)
    async def wrapper(self: AgentRuntime, state: ReActState) -> dict[str, Any]:
        own: ReActState = {
            **state,
            "task": state["task"].model_copy(deep=True),
            "step_messages": list(state.get("step_messages", [])),
            "tool_sigs": list(state.get("tool_sigs", [])),
        }
        update = await fn(self, own)
        update.setdefault("task", own["task"])
        update.setdefault("step_messages", own["step_messages"])
        return update

    return wrapper


@dataclass
class AgentDeps:
    store: TaskStore
    memory: MemoryHub
    llm: LLMClient
    search: SearchService
    browser: BrowserService | None
    events: EventBus
    settings: Settings
    live_hub: Any = None

    @property
    def bus(self) -> EventBus:
        return self.events

    @property
    def vault(self):
        return self.memory.vault


@dataclass
class TurnResult:
    task: TaskState
    replies: list[Reply]
    switch: dict[str, Any] | None = None
    extra: list[Reply] = field(default_factory=list)

    @property
    def text(self) -> list[str]:
        return [r.text for r in self.replies]


class DigestOut(BaseModel):
    procedure: Procedure


def _norm_key(text: str) -> str:
    return " ".join("".join(ch.lower() if ch.isalnum() or ch.isspace() else " " for ch in (text or "")).split())


_SCREEN_ISSUE_CUES = (
    "blank", "empty", "white screen", "nothing", "can't see", "cannot see",
    "not visible", "not showing", "not loading", "stuck", "screen", "error",
    "ஸ்கிரீன்", "தெரியல", "தெரிய மாட்டேங்கு", "ஒண்ணுமே", "காணோம்",
)


def _looks_like_screen_issue(text: str) -> bool:
    low = (text or "").lower()
    return any(cue in low for cue in _SCREEN_ISSUE_CUES)


_UPLOAD_MENTION_CUES = (
    "pdf", "document", "file", "upload", "uploaded", "attachment", "bill",
    "certificate", "receipt", "photo", "image", "டாக்குமெண்ட்", "ஃபைல்",
)


def _mentions_uploaded_doc(text: str) -> bool:
    low = (text or "").lower()
    return any(cue in low for cue in _UPLOAD_MENTION_CUES)


def _as_reply(text_en: str, text_ta: str, lang: str, *, kind: str = "say",
              choices: list[str] | None = None, template: str | None = None) -> Reply:
    clean_en = sanitize_tts_text(text_en) or text_en
    clean_ta = sanitize_tts_text(text_ta) if text_ta else ""
    text = clean_ta if (lang == "ta" and clean_ta.strip()) else clean_en
    return Reply(
        text=text,
        text_en=clean_en,
        lang="ta" if lang == "ta" else "en",
        kind=kind,  # type: ignore[arg-type]
        choices=choices or [],
        template=template,
    )


def _describe_changes(before: BrowserObservation | None, after: BrowserObservation | None) -> str:
    """One line on what an action changed on the page, so the planner can tell if it worked."""
    if after is None:
        return ""
    if before is None:
        return f"opened {after.title or after.url}"
    out: list[str] = []
    if after.url != before.url:
        out.append(f"address changed to {after.url[:120]}")
    elif after.heading != before.heading and after.heading:
        out.append(f"heading is now '{after.heading[:80]}'")
    b_vals = {f.label: f.value for f in before.fields}
    filled = [f"{f.label}='{f.value[:30]}'" for f in after.fields if f.value and b_vals.get(f.label) != f.value]
    if filled:
        out.append("field values: " + ", ".join(filled[:5]))
    new_fields = [f.label for f in after.fields if f.label not in b_vals]
    if new_fields:
        out.append("new fields: " + ", ".join(new_fields[:6]))
    new_err = [e for e in after.errors if e not in before.errors]
    if new_err:
        out.append("NEW ERRORS: " + " | ".join(e[:100] for e in new_err[:3]))
    elif before.errors and not after.errors:
        out.append("errors cleared")
    new_dialogs = [d for d in after.dialogs if d not in before.dialogs]
    if new_dialogs:
        out.append("popup/dialog: " + " | ".join(d[:100] for d in new_dialogs[:2]))
    if after.scroll_y != before.scroll_y:
        out.append(f"scrolled to {after.scroll_pct}%")
    if len(after.text) > len(before.text) + 200:
        out.append("more content loaded")
    if after.page_hash == before.page_hash and not out:
        return "nothing changed on the page"
    return "; ".join(out) or "page updated"


def _completion_gaps(task: TaskState) -> list[str]:
    """What still stands between the task and a verifiable completion (empty = ready)."""
    gaps: list[str] = []
    if task.procedure:
        missing = [i.label_en or i.slot for i in task.procedure.required_info
                   if not (task.facts.get(i.slot) and task.facts[i.slot].status == "confirmed")]
        if missing:
            gaps.append("required details not confirmed: " + ", ".join(missing[:5]))
    obs = task.observation
    if obs and obs.errors:
        gaps.append("the page shows errors: " + " | ".join(e[:80] for e in obs.errors[:2]))
    if obs and any(not f.value for f in obs.fields if f.required) and not task.submitted:
        empty = [f.label for f in obs.fields if f.required and not f.value]
        gaps.append("required form fields are still empty: " + ", ".join(empty[:5]))
    return gaps


def _route(state: ReActState) -> str:
    """Shared conditional edge: ``next`` loops to REASON until the per-turn step cap is hit."""
    route = state.get("route", "finish")
    if route == "next":
        return "reason" if state.get("step_idx", 0) < state["max_steps"] else "finish"
    return route


def build_react_graph(runtime: AgentRuntime) -> CompiledStateGraph:
    """Compile the per-turn ReAct StateGraph whose nodes are bound to ``runtime``.

    No checkpointer: TaskState is persisted by the store in ``_finish``, and the per-task
    lock + heartbeat-renewed lease (``_exclusive``) serialises turns. Every node works on its
    own copy of the task (``@_node``), so adding a checkpointer or node retries stays safe.
    """
    g = StateGraph(ReActState)
    g.add_node("intake", runtime._node_intake)
    g.add_node("reason", runtime._node_reason)
    g.add_node("act", runtime._node_act)
    g.add_node("observe", runtime._node_observe)
    g.add_node("finish", runtime._node_finish)

    g.add_edge(START, "intake")
    g.add_conditional_edges("intake", _route, {"reason": "reason", "end": END})
    g.add_conditional_edges("reason", _route, {"act": "act", "reason": "reason", "finish": "finish", "end": END})
    g.add_conditional_edges("act", _route, {"observe": "observe", "finish": "finish"})
    g.add_conditional_edges("observe", _route, {"reason": "reason", "finish": "finish"})
    g.add_edge("finish", END)
    return g.compile(name="bolseva_react_agent")


def export_graph_png(path: str | Path = GRAPH_PNG_PATH) -> Path:
    """Render the compiled ReAct graph to PNG (LangGraph mermaid renderer via mermaid.ink).

    Only the graph topology (node/edge names) is sent to the renderer, no task data.
    """
    out = Path(path)
    runtime = AgentRuntime(None)  # type: ignore[arg-type]  # topology only; nodes never run
    out.write_bytes(runtime._graph.get_graph().draw_mermaid_png())
    return out


class AgentRuntime:
    def __init__(self, deps: AgentDeps):
        self.deps = deps
        # Unique per process so the store lease really excludes other runtimes / workers.
        self.lease_owner = f"runtime-{uuid.uuid4().hex[:12]}"
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_users: dict[str, int] = {}
        self._graph = build_react_graph(self)

    # --- per-task exclusion: in-process lock + store lease (with heartbeat) ---

    @contextlib.asynccontextmanager
    async def _exclusive(self, task_id: str, *, wait: bool, lease_owner: str | None = None) -> AsyncIterator[None]:
        """Hold the task for one operation.

        ``wait=False`` raises TaskBusy if another turn on this task is running here; ``wait=True``
        queues behind it. ``lease_owner`` is set by a caller that already holds the store lease
        (the job worker): the turn renews that lease instead of taking its own. Otherwise the
        runtime takes the lease under its own owner id and raises TaskBusy if anyone else has it.
        """
        lock = self._locks.setdefault(task_id, asyncio.Lock())
        if not wait and lock.locked():
            raise TaskBusy(f"task {task_id} is busy")
        self._lock_users[task_id] = self._lock_users.get(task_id, 0) + 1
        try:
            async with lock:
                owner = lease_owner or self.lease_owner
                ttl = self.deps.settings.agent_lease_ttl_s
                if not await self.deps.store.acquire_lease(task_id, owner, ttl):
                    raise TaskBusy(f"task {task_id} is leased")
                heartbeat = asyncio.create_task(self._renew_lease(task_id, owner, ttl))
                try:
                    yield
                finally:
                    heartbeat.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat
                    if lease_owner is None:  # the worker releases its own lease
                        await self.deps.store.release_lease(task_id, owner)
        finally:
            self._lock_users[task_id] -= 1
            if self._lock_users[task_id] == 0:  # nobody holds or waits: drop it (no unbounded growth)
                del self._lock_users[task_id]
                self._locks.pop(task_id, None)

    async def _renew_lease(self, task_id: str, owner: str, ttl: float) -> None:
        """Keep the lease alive while a long turn (slow site, slow LLM) is still running."""
        while True:
            await asyncio.sleep(max(ttl / 3, 0.5))
            try:
                if not await self.deps.store.acquire_lease(task_id, owner, ttl):
                    log.error("lost lease on task %s (owner %s)", task_id, owner)
                    return
            except Exception:
                log.exception("lease renewal failed for task %s", task_id)

    async def _load(self, task_id: str) -> TaskState:
        task = await self.deps.store.get_task(task_id)
        if task is None:
            raise KeyError(f"no task {task_id}")
        return task

    async def create_task(self, user_id: str, session_id: str | None = None, lang: str = "en") -> TaskState:
        task = TaskState(user_id=user_id, session_id=session_id)
        task.lang.user_pref = "ta" if lang == "ta" else "en"
        task.lang.detected = task.lang.user_pref
        await self.deps.store.create_task(task)
        return task

    async def start_task(self, user_id: str, text: str, lang: str = "en") -> TurnResult:
        task = await self.create_task(user_id, lang=lang)
        return await self.handle(Event(task_id=task.task_id, kind="user_message", text=text))

    async def send(self, task_id: str, text: str) -> TurnResult:
        return await self.handle(Event(task_id=task_id, kind="user_message", text=text))

    async def handle(self, event: Event, session_id: str | None = None, *, lease_owner: str | None = None) -> TurnResult:
        """Run one turn for ``event``. ``lease_owner``: the caller already holds the task lease."""
        async with self._exclusive(event.task_id, wait=False, lease_owner=lease_owner):
            task = await self._load(event.task_id)
            if event.event_id and await self.deps.store.event_status(event.event_id) is True:
                return TurnResult(task=task, replies=[])
            if event.event_id:
                safe_ev = event.model_copy(update={"text": protect(event.text or "").text}) if event.text else event
                await self.deps.store.append_event(safe_ev)
            if session_id:
                task.session_id = session_id
            token = _TURN_EVENT_ID.set(event.event_id or None)
            try:
                return await self._run_turn_safely(task, event)
            finally:
                _TURN_EVENT_ID.reset(token)

    async def approve(self, task_id: str, approval_id: str, approved: bool) -> TurnResult:
        async with self._exclusive(task_id, wait=True):
            task = await self._load(task_id)
            pa = task.pending_approval
            if pa is None or pa.approval_id != approval_id:
                r = _as_reply(say("no_pending_approval", "en"), say("no_pending_approval", "ta"), task.lang.user_pref)
                return TurnResult(task=task, replies=[r])
            return await self._guard_turn(task, self._resolve_approval(task, approved))

    async def take_control(self, task_id: str) -> TaskState:
        async with self._exclusive(task_id, wait=True):
            task = await self._load(task_id)
            if task.pending_handoff is None:
                page_hash = task.observation.page_hash if task.observation else ""
                task.pending_handoff = Handoff(kind="takeover", reason_en="User took control", page_hash=page_hash)
            task.status = Status.WAITING_USER
            await self.deps.store.save_task(task)
            return task

    async def return_control(self, task_id: str) -> TurnResult:
        return await self.handle(Event(task_id=task_id, kind="user_message", text="done"))

    async def complete_upload(self, task_id: str, path: Path) -> TurnResult:
        async with self._exclusive(task_id, wait=True):
            task = await self._load(task_id)
            if task.pending_handoff and task.pending_handoff.kind == "upload":
                task.pending_handoff = None
            safe_name = sanitize_filename(path.name, fallback="document")
            note = f"Uploaded {safe_name}"
            if path.exists() and path.is_file():
                with contextlib.suppress(Exception):
                    raw = path.read_bytes()
                    mime = sniff_mime(raw) or "application/octet-stream"
                    parsed = parse_uploaded_file(raw, mime, safe_name)
                    if parsed.text_preview:
                        note += f" | extracted text preview: {parsed.text_preview[:400]}"
            task.facts["uploaded_document"] = Fact(
                value=safe_name, status="confirmed", source="user", turn=task.budgets.turns
            )
            return await self._run_turn_safely(task, Event(task_id=task_id, kind="user_message", text=note))

    # --- LangGraph ReAct loop: intake -> (reason -> act -> observe)* -> finish ---

    async def _run_turn(self, task: TaskState, event: Event, lead: list[Reply] | None = None) -> TurnResult:
        # intake + finish + up to 3 supersteps (reason/act/observe) per iteration, with headroom.
        limit = 3 * self.deps.settings.agent_max_steps + 8
        out = await self._graph.ainvoke(
            {"task": task, "event": event, "replies": list(lead or [])},
            config={"recursion_limit": limit, "run_name": "bolseva_react_turn"},
        )
        return out["result"]

    async def _run_turn_safely(self, task: TaskState, event: Event) -> TurnResult:
        return await self._guard_turn(task, self._run_turn(task, event))

    async def _guard_turn(self, task: TaskState, turn: Awaitable[TurnResult]) -> TurnResult:
        """Never lose a turn: on any unexpected error, persist the task and tell the user."""
        try:
            return await turn
        except Exception as e:  # CancelledError is a BaseException and still propagates
            log.exception("turn failed on task %s", task.task_id)
            # Reload the last saved state: the in-flight copy may be half-updated.
            saved = await self.deps.store.get_task(task.task_id) or task
            saved.last_error = f"internal error: {type(e).__name__}"
            if saved.status not in (Status.DONE, Status.FAILED):
                saved.status = Status.WAITING_USER
            await self.deps.store.audit(saved.task_id, "turn_failed", {"error": type(e).__name__})
            lang = saved.lang.user_pref
            return await self._finish(saved, [_as_reply(say("turn_failed", "en"), say("turn_failed", "ta"), lang, template="turn_failed")])

    async def _continue(self, task: TaskState, note: str, lead: list[Reply] | None = None) -> TurnResult:
        """Keep working inside the current turn (after an approval) without faking a user message."""
        return await self._run_turn(task, Event(task_id=task.task_id, kind="continue", text=note), lead)

    async def _refresh_observation(self, task: TaskState) -> None:
        if self.deps.browser and self.deps.browser.has_session(task.task_id):
            try:
                obs = await _with_timeout(self.deps.browser.observe(task.task_id), self.deps.settings.agent_tool_timeout_s, "observe")
                if obs:
                    task.observation = obs
            except Exception as e:
                log.debug("live observe skipped: %s", e)

    async def _seed(self, task: TaskState, *, lang: str, safe_text: str, first_msg: str,
                    assist: str | None = None, replies: list[Reply] | None = None,
                    images: list[Image] | None = None) -> dict[str, Any]:
        """Per-turn scratch state for the ReAct loop (reason -> act -> observe)*."""
        mem_ctx = await gather(self.deps.memory, task)
        self.deps.events.publish(AgentEvent(type="progress", task_id=task.task_id, session_id=task.session_id, data={"stage": task.stage.value}))
        state: dict[str, Any] = {
            "lang": lang,
            "safe_text": safe_text,
            "first_msg": first_msg,
            "mem_ctx": mem_ctx,
            "step_messages": [],
            "assist": assist,
            "last_tool_sig": None,
            "tool_sigs": [],
            "step_idx": 0,
            "max_steps": self.deps.settings.agent_max_steps,
            "replies": replies or [],
            "route": "reason",
        }
        if images:
            state["images"] = images
            state["images_step"] = 0
        return state

    async def _intake(self, task: TaskState, event: Event) -> TurnResult | dict[str, Any]:
        """Returns a finished TurnResult for fast-paths, else the seed state for the ReAct loop."""
        if event.kind == "continue":
            # Internal continuation (e.g. after an approved action ran): not a user turn, so no
            # language detection, no transcript entry, no repeat tracking.
            await self._refresh_observation(task)
            return await self._seed(task, lang=task.lang.user_pref, safe_text="", first_msg=event.text or "Continue the task.")

        raw_text = (event.text or "").strip()
        task.turn_no += 1
        task.budgets.turns += 1

        # 1. Language lock (may answer a bare "switch to Tamil" directly)
        cmd, lang, done = await self._intake_language(task, raw_text)
        if done is not None:
            return done

        # 2. Privacy: vault identifiers, drop credentials, record the (protected) user turn
        prot = protect(raw_text, Context(
            sensitive_answer=bool(task.current_question and task.current_question.sensitive),
            credential_step=bool(task.pending_handoff and task.pending_handoff.kind in ("otp", "login")),
        ))
        safe_text = prot.text
        await self._vault_identifiers(task, prot)
        await self._record_user_turn(task, event, safe_text, cmd, lang)

        # 3. Deterministic fast-paths (silence, noise, commands, emergency, secrets)
        if (done := await self._intake_fast_paths(task, event, raw_text, cmd, lang, prot)) is not None:
            return done

        user_repeat_assist = self._track_user_repeat(task, event, raw_text, safe_text, cmd)
        await self._refresh_observation(task)

        screen_images: list[Image] = []
        screen_assist = ""
        if event.kind == "user_message" and _looks_like_screen_issue(safe_text):
            if self.deps.browser and self.deps.browser.has_session(task.task_id):
                if png := await self._screenshot(task, fmt="jpeg"):
                    screen_images = [Image(png, "image/jpeg")]
                    screen_assist = (
                        "The user reported a screen/page issue. Live PAGE was refreshed and a screenshot "
                        "of the current screen is attached: inspect both carefully and state what you see."
                    )
                else:
                    screen_assist = (
                        "The user reported a screen/page issue. Run `read` or `screenshot` to inspect "
                        "the live page before answering."
                    )
            else:
                screen_assist = "The user mentioned the screen, and no browser page is open yet; open or check the page before answering."
        if event.kind == "user_message" and _mentions_uploaded_doc(safe_text) and hasattr(self.deps.memory, "artifacts"):
            with contextlib.suppress(Exception):
                ups = await self.deps.memory.artifacts.list(task_id=task.task_id, source="user")
                if not ups and task.session_id:
                    ups = await self.deps.memory.artifacts.list(session_id=task.session_id, source="user")
                if ups:
                    latest = ups[-1]
                    if latest.get("mime") in ("application/pdf", "image/png", "image/jpeg", "image/webp") and (latest.get("size") or 0) <= 4 * 1024 * 1024:
                        row, raw = await self.deps.memory.artifacts.get(latest["artifact_id"])
                        screen_images.append(Image(raw, row["mime"]))
                        screen_assist = (screen_assist + f" Uploaded document `{row.get('file_name') or row.get('title')}` is attached for inspection.").strip()
        combined_assist = " ".join(part for part in (user_repeat_assist, screen_assist) if part) or None

        # 4. Pending handoff / approval / question
        done, resumed_reply = await self._intake_handoff(task, event, raw_text, cmd, lang)
        if done is not None:
            return done
        if task.pending_approval is not None:
            if clear_yes(raw_text):
                return await self._resolve_approval(task, True)
            if clear_no(raw_text):
                return await self._resolve_approval(task, False)
            return await self._finish(task, [_as_reply(say("approval_unclear", "en"), say("approval_unclear", "ta"), lang, kind="approval", choices=["Yes", "No"], template="approval_unclear")])
        if (done := await self._intake_question(task, raw_text, safe_text, cmd, lang)) is not None:
            return done

        return await self._seed(
            task, lang=lang, safe_text=safe_text,
            first_msg="Follow-up: check the current status" if event.kind == "timer" else safe_text,
            assist=combined_assist,
            replies=[resumed_reply] if resumed_reply else [],
            images=screen_images or None,
        )

    # --- intake handlers: each returns a finished TurnResult, or None to fall through ---

    async def _intake_language(self, task: TaskState, raw_text: str) -> tuple[str | None, str, TurnResult | None]:
        lang = task.lang.user_pref
        cmd = detect_command(raw_text)
        low_words = raw_text.lower().split()
        if "tanglish" in low_words and len(low_words) <= 6:
            task.lang.user_pref = "ta"
            task.lang.detected = "ta"
            task.lang.script = "latin"
            task.lang.mixed = True
            task.lang.locked = True
            await self.deps.memory.users.remember(task.user_id, "language", "ta", consented=True)
            if len(low_words) <= 4:
                return "switch_ta", "ta", await self._finish(
                    task,
                    [_as_reply("Okay, I will reply in Tanglish.", "Seri, ini Tanglish la pesalam.", "ta", template="lang_switched")],
                )
            return "switch_ta", "ta", None
        if cmd in ("tamil", "switch_ta", "english", "switch_en"):
            lang = "ta" if cmd in ("tamil", "switch_ta") else "en"
            task.lang.user_pref = lang  # type: ignore[assignment]
            task.lang.script = "tamil" if lang == "ta" else "latin"
            task.lang.mixed = False
            task.lang.locked = True
            await self.deps.memory.users.remember(task.user_id, "language", lang, consented=True)
            if len(raw_text.split()) <= 4:
                return cmd, lang, await self._finish(task, [_as_reply(say("lang_switched", "en"), say("lang_switched", "ta"), lang, template="lang_switched")])
            return cmd, lang, None
        li = detect_language(raw_text)
        task.lang.detected = li.lang
        task.lang.confidence = li.confidence
        words = [w for w in raw_text.split() if any(c.isalpha() for c in w)]
        if li.lang == "ta":
            task.lang.user_pref = "ta"
            task.lang.script = li.script
            task.lang.mixed = li.mixed
            lang = "ta"
        elif li.lang == "en" and len(words) >= 3 and li.confidence >= 0.85:
            task.lang.user_pref = "en"
            task.lang.script = li.script
            task.lang.mixed = li.mixed
            lang = "en"
        return cmd, lang, None

    async def _vault_identifiers(self, task: TaskState, prot: Any) -> None:
        for item in prot.of("identifier"):
            slot = (task.current_question.slot if task.current_question else None) or "id_number"
            ref = await self.deps.memory.vault.put(task.task_id, slot, item.value)
            task.facts[slot] = Fact(
                secret_ref=ref.ref, display=ref.masked, status="confirmed",
                source="user", turn=task.budgets.turns,
            )

    async def _record_user_turn(self, task: TaskState, event: Event, safe_text: str, cmd: str | None, lang: str) -> None:
        if not task.goal_en and safe_text and cmd not in ("stop", "repeat"):
            task.goal_original = safe_text[:200]
            if lang == "en":
                task.goal_en = safe_text[:200]
        task.recent_turns.append(Turn(
            turn=task.budgets.turns, role="user", text_en=safe_text, text_original=safe_text, lang=lang
        ))
        if safe_text and event.kind == "user_message":
            await self.deps.memory.conversation.add(
                role="user", text_en=safe_text, text_original=safe_text, lang=lang,
                session_id=task.session_id, task_id=task.task_id,
            )

    async def _intake_fast_paths(self, task: TaskState, event: Event, raw_text: str, cmd: str | None,
                                 lang: str, prot: Any) -> TurnResult | None:
        def tpl(key: str, **kw: Any) -> Reply:
            return _as_reply(say(key, "en", **kw), say(key, "ta", **kw), lang, template=key)

        if not raw_text and event.kind == "user_message":
            return await self._finish(task, [tpl("silence_prompt")])
        if event.kind == "silence":
            secs = (event.payload or {}).get("seconds", 0)
            active_in_progress = task.status not in (Status.DONE, Status.FAILED) and bool(task.service or task.goal_en) and task.budgets.turns > 1
            return await self._finish(task, [tpl("parked" if secs >= 15 and active_in_progress else "silence_prompt")])
        if event.payload.get("stt_confidence") is not None and event.payload["stt_confidence"] < 0.45:
            return await self._finish(task, [_as_reply(say("noisy", "en"), say("noisy", "ta"), lang, template="noisy", choices=["Yes", "No"])])
        if cmd == "tasks":
            open_t = await self.deps.memory.tasks.open(task.user_id)
            if not open_t:
                return await self._finish(task, [tpl("no_tasks")])
            items = ", ".join(t.goal[:40] for t in open_t[:4])
            return await self._finish(task, [tpl("open_tasks", n=len(open_t), items=items)])
        if cmd == "human":
            hl = task.procedure.helpline if task.procedure and task.procedure.helpline else None
            return await self._finish(task, [tpl("helpline", helpline=hl) if hl else tpl("helpline_unknown")])
        if is_emergency(raw_text):
            return await self._finish(task, [tpl("emergency")])
        if cmd == "stop":
            task.status = Status.WAITING_USER
            return await self._finish(task, [tpl("stopped")])
        if cmd == "repeat":
            last = next((t for t in reversed(task.recent_turns[:-1]) if t.role == "agent"), None)
            if last:
                return await self._finish(task, [_as_reply(last.text_en, last.text_original or last.text_en, lang)], allow_repeat=True)
            return await self._finish(task, [tpl("repeat_none")], allow_repeat=True)
        if prot.of("credential"):
            return await self._finish(task, [tpl("secret_dropped")])
        if prot.of("identifier") and not (task.current_question and task.current_question.kind == "number"):
            return await self._finish(task, [tpl("sensitive_spoken")])
        return None

    def _track_user_repeat(self, task: TaskState, event: Event, raw_text: str, safe_text: str, cmd: str | None) -> str | None:
        """Count identical user requests; on the 3rd, return a steering hint to act decisively."""
        if not (event.kind == "user_message" and safe_text and cmd is None and not clear_yes(raw_text) and not clear_no(raw_text)):
            return None
        unorm = _norm_key(safe_text)
        if len(unorm) < 4:
            return None
        if unorm == task.progress.last_user_norm:
            task.progress.repeat_user_count += 1
        else:
            task.progress.last_user_norm = unorm
            task.progress.repeat_user_count = 1
        if task.progress.repeat_user_count < 3:
            return None
        task.current_question = None
        task.last_error = None
        return (
            "USER REPEATED THE SAME REQUEST 3 TIMES. Act immediately with a real tool "
            "(search/navigate/read/click) or give concrete grounded guidance / live-screen help / helpline. "
            "Do NOT repeat your previous answer or ask the same question."
        )

    async def _intake_handoff(self, task: TaskState, event: Event, raw_text: str, cmd: str | None,
                              lang: str) -> tuple[TurnResult | None, Reply | None]:
        """User says they finished a handoff step: verify the page actually changed, then resume."""
        ho = task.pending_handoff
        if ho is None:
            return None, None
        if not (event.kind == "handoff_done" or cmd == "done" or raw_text.strip().lower() in ("done", "finished", "completed", "ok done", "முடிஞ்சது")):
            return None, None
        obs = task.observation
        if obs and obs.errors:
            msg_en = say("handoff_error", "en", error=obs.errors[0][:120])
            msg_ta = say("handoff_error", "ta", error=obs.errors[0][:120])
            return await self._finish(task, [_as_reply(msg_en, msg_ta, lang, kind="handoff", template="handoff_error")]), None
        if obs and ho.page_hash and obs.page_hash == ho.page_hash:
            return await self._finish(task, [_as_reply(say("handoff_not_done", "en"), say("handoff_not_done", "ta"), lang, kind="handoff", template="handoff_not_done")]), None
        task.pending_handoff = None
        if ho.kind == "takeover":
            task.pending_approval = None
        return None, _as_reply(say("handoff_resumed", "en"), say("handoff_resumed", "ta"), lang, template="handoff_resumed")

    async def _intake_question(self, task: TaskState, raw_text: str, safe_text: str, cmd: str | None,
                               lang: str) -> TurnResult | None:
        """Answer to the pending question (consent, reuse, verify_complete, readback, number, slot)."""
        q = task.current_question
        if q is None:
            return None
        if q.purpose == "verify_complete":
            task.current_question = None
            if clear_yes(raw_text):
                return await self._finish(task, [await self._finalize_completion(task, lang)])
            if clear_no(raw_text):
                task.status = Status.RUNNING
                target_stage = Stage.BROWSER_STEP if task.observation else Stage.UNDERSTAND_REQUEST
                if can_transition(task.stage, target_stage):
                    task.set_stage(target_stage)
        elif q.purpose == "consent" and q.pending_memory:
            pm = q.pending_memory
            task.current_question = None
            if clear_yes(raw_text):
                await self.deps.memory.users.remember(task.user_id, pm["key"], pm["value"], consented=True)
                return await self._finish(task, [_as_reply(say("remembered", "en"), say("remembered", "ta"), lang, template="remembered")])
        elif q.purpose == "reuse" and q.slot:
            task.current_question = None
            if clear_yes(raw_text):
                if q.pending_memory and "secret_ref" in q.pending_memory:
                    task.facts[q.slot] = Fact(secret_ref=q.pending_memory["secret_ref"], display=q.pending_memory["display"], status="confirmed", source="user", turn=task.budgets.turns)
                elif q.pending_memory and "value" in q.pending_memory:
                    task.facts[q.slot] = Fact(value=q.pending_memory["value"], status="confirmed", source="user", turn=task.budgets.turns)
            elif clear_no(raw_text):
                task.facts[q.slot] = Fact(status="needed", turn=task.budgets.turns)
                if q.pending_memory:
                    # Do not re-offer the refused fact again this turn
                    task.facts[q.slot].depends_on = ["refused_reuse"]
        elif q.purpose == "readback" and q.slot:
            if clear_yes(raw_text):
                if q.slot in task.facts:
                    task.facts[q.slot].status = "confirmed"
                task.current_question = None
            elif clear_no(raw_text):
                task.facts.pop(q.slot, None)
                task.current_question = Question(kind="number", slot=q.slot, digits_len=q.digits_len, sensitive=q.sensitive, text_en=q.text_en)
                return await self._finish(task, [_as_reply(say("number_mismatch", "en"), say("number_mismatch", "ta"), lang, kind="question", template="number_mismatch")])
        elif q.kind == "number":
            return await self._intake_number(task, q, raw_text, lang)
        elif q.slot and q.purpose == "slot" and not cmd:
            if q.kind == "yes_no":
                if clear_yes(raw_text):
                    task.facts[q.slot] = Fact(value="yes", status="confirmed", source="user", turn=task.budgets.turns)
                    task.current_question = None
                elif clear_no(raw_text):
                    task.facts[q.slot] = Fact(value="no", status="confirmed", source="user", turn=task.budgets.turns)
                    task.current_question = None
            elif q.kind == "choice" and q.choices:
                matched = next((c for c in q.choices if c.lower() in raw_text.lower()), None)
                if matched:
                    task.facts[q.slot] = Fact(value=matched, status="confirmed", source="user", turn=task.budgets.turns)
                    task.current_question = None
            elif q.kind == "free" and safe_text:
                if q.slot not in task.facts:
                    task.facts[q.slot] = Fact(value=safe_text, status="confirmed", source="user", turn=task.budgets.turns)
                task.current_question = None
        return None

    async def _intake_number(self, task: TaskState, q: Question, raw_text: str, lang: str) -> TurnResult | None:
        """Digits said in one go or in pieces: collect, length-check, vault if sensitive, read back."""
        is_lone_oh = raw_text.strip().lower() in ("oh", "o") and not q.partial_digits
        digits = "" if is_lone_oh else extract_digits(raw_text)
        if digits:
            combined = (q.partial_digits + digits) if q.partial_digits else digits
            need_n = q.digits_len
            if need_n == 10 and len(combined) == 12 and combined.startswith("91"):
                combined = combined[2:]
            if need_n and len(combined) < need_n:
                q.partial_digits = combined
                last_g = group_digits(combined[-4:])
                m_en = say("number_partial", "en", have=len(combined), last=last_g, need=need_n - len(combined))
                m_ta = say("number_partial", "ta", have=len(combined), last=last_g, need=need_n - len(combined))
                return await self._finish(task, [_as_reply(m_en, m_ta, lang, kind="question", template="number_partial")])
            if need_n and len(combined) > need_n:
                q.partial_digits = ""
                m_en = say("number_too_long", "en", heard=len(combined), n=need_n)
                m_ta = say("number_too_long", "ta", heard=len(combined), n=need_n)
                return await self._finish(task, [_as_reply(m_en, m_ta, lang, kind="question", template="number_too_long")])
            slot = q.slot or "number"
            is_sens = q.sensitive or bool(task.procedure and any(i.slot == slot and i.sensitive for i in task.procedure.required_info))
            should_vault = is_sens or len(combined) >= 9
            if should_vault:
                ref = await self.deps.memory.vault.put(task.task_id, slot, combined)
                task.facts[slot] = Fact(secret_ref=ref.ref, display=ref.masked, status="pending_readback", source="user", turn=task.budgets.turns)
            else:
                task.facts[slot] = Fact(value=combined, status="pending_readback", source="user", turn=task.budgets.turns)
            task.current_question = Question(kind="yes_no", purpose="readback", slot=slot, digits_len=q.digits_len, sensitive=is_sens, text_en="Is that right?")
            if is_sens:
                l4 = group_digits(combined[-4:])
                return await self._finish(task, [_as_reply(say("readback_masked", "en", last4=l4), say("readback_masked", "ta", last4=l4), lang, kind="question", choices=["Yes", "No"], template="readback_masked")])
            gd = group_digits(combined)
            return await self._finish(task, [_as_reply(say("readback_digits", "en", digits=gd), say("readback_digits", "ta", digits=gd), lang, kind="question", choices=["Yes", "No"], template="readback_digits")])
        if q.partial_digits and q.digits_len:
            last_g = group_digits(q.partial_digits[-4:])
            m_en = say("number_partial", "en", have=len(q.partial_digits), last=last_g, need=q.digits_len - len(q.partial_digits))
            m_ta = say("number_partial", "ta", have=len(q.partial_digits), last=last_g, need=q.digits_len - len(q.partial_digits))
            return await self._finish(task, [_as_reply(m_en, m_ta, lang, kind="question", template="number_partial")])
        if len(raw_text.split()) >= 3:
            task.current_question = None
        return None

    # --- LangGraph nodes ---

    @_node
    async def _node_intake(self, state: ReActState) -> dict[str, Any]:
        """INTAKE: language lock, privacy, deterministic fast-paths and pending Q/approval/handoff."""
        out = await self._intake(state["task"], state["event"])
        if isinstance(out, TurnResult):
            return {"result": out, "route": "end"}
        return out

    @_node
    async def _node_reason(self, state: ReActState) -> dict[str, Any]:
        """REASON: one native tool-step LLM decision plus the deterministic guards around it.

        Routes to ``act`` for tool actions, back to itself (``next``) when it needs another
        thought, to ``finish`` for terminal replies, or straight to END for task switches.
        """
        task = state["task"]
        event = state["event"]
        lang = state["lang"]
        safe_text = state["safe_text"]
        mem_ctx = state["mem_ctx"]
        step_idx = state["step_idx"]
        step_messages = state["step_messages"]
        max_steps = state["max_steps"]
        replies: list[Reply] = []

        def finish() -> dict[str, Any]:
            return {"replies": replies, "assist": None, "route": "finish"}

        def again(assist: str) -> dict[str, Any]:
            return {"replies": replies, "assist": assist, "step_idx": step_idx + 1, "route": "next"}

        if task.status == Status.DONE and event.kind == "user_message" and step_idx > 0:
            return finish()

        plan = await self._plan(
            task,
            state["first_msg"] if step_idx == 0 else (step_messages[-1].content if step_messages else "Inspect updated observation and take the next step."),
            mem_ctx=mem_ctx,
            assist=state.get("assist"),
            step_messages=step_messages if step_idx > 0 else None,
            images=state.get("images") if state.get("images_step") == step_idx else None,
        )
        if plan is None:
            if task.status not in (Status.DONE, Status.FAILED):
                task.status = Status.SCHEDULED
                await self.deps.store.schedule_job(task.task_id, self.deps.store.clock() + self.deps.settings.agent_retry_delay_s, "retry")
            replies.append(_as_reply(say("llm_down", "en"), say("llm_down", "ta"), lang, template="llm_down"))
            return finish()

        if plan.service and not task.service:
            task.service = plan.service
        if plan.goal_en and (not task.goal_en or task.goal_en == safe_text[:200]):
            task.goal_en = plan.goal_en[:200]
        if plan.next_stage and can_transition(task.stage, plan.next_stage) and plan.next_stage != task.stage:
            task.set_stage(plan.next_stage)

        for fu in plan.facts_extracted:
            if fu.sensitive:
                ref = await self.deps.memory.vault.put(task.task_id, fu.slot, fu.value)
                task.facts[fu.slot] = Fact(secret_ref=ref.ref, display=ref.masked, status="confirmed", source="user", turn=task.budgets.turns)
            else:
                task.facts[fu.slot] = Fact(value=fu.value, status="confirmed", source="user", turn=task.budgets.turns)

        if plan.action == "switch_task":
            if plan.value:
                rep = _as_reply(say("task_parked_new", "en"), say("task_parked_new", "ta"), lang, template="task_parked_new")
                res = await self._finish(task, [rep])
                res.switch = {"new_goal": plan.value}
                return {"result": res, "route": "end"}
            rep = _as_reply(say("task_switched", "en"), say("task_switched", "ta"), lang, template="task_switched")
            res = await self._finish(task, [rep])
            res.switch = {"task_id": plan.target}
            return {"result": res, "route": "end"}

        # If task is already completed, prevent mutating browser actions and stick to read-only answers
        if task.status == Status.DONE and not tool_for(plan.action).after_done:
            plan = PlanOut(action="answer", reply_en=plan.reply_en or say("completed_verified", "en"), reply_ta=plan.reply_ta or say("completed_verified", "ta"))

        if plan.action == "remember":
            key = plan.ask_slot or "fact"
            task.current_question = Question(
                kind="yes_no", purpose="consent", slot=key,
                pending_memory={"key": key, "value": plan.value},
                text_en=say("consent_remember", "en", key=key, value=plan.value),
            )
            task.status = Status.WAITING_USER
            replies.append(_as_reply(say("consent_remember", "en", key=key, value=plan.value), say("consent_remember", "ta", key=key, value=plan.value), lang, kind="question", choices=["Yes", "No"], template="consent_remember"))
            return finish()

        # Handle user repeating the exact same request 3 times if LLM still tries to ask/dodge
        if task.progress.repeat_user_count >= 3 and plan.action in ("ask", "answer"):
            last_rep = task.recent_agent_replies[-1] if task.recent_agent_replies else ""
            if plan.action == "ask" or _norm_key(plan.reply_en) == last_rep:
                hl = task.procedure.helpline if task.procedure and task.procedure.helpline else None
                task.progress.repeat_user_count = 0
                task.current_question = None
                task.status = Status.WAITING_USER
                if hl:
                    replies.append(_as_reply(say("repeat_user_helpline", "en", helpline=hl), say("repeat_user_helpline", "ta", helpline=hl), lang, template="repeat_user_helpline"))
                else:
                    replies.append(_as_reply(say("repeat_escalated", "en"), say("repeat_escalated", "ta"), lang, template="repeat_escalated"))
                return finish()

        # Control tools (no external effect) end the turn here; search/browser tools go to ACT.
        # switch_task and remember were handled above, so this is answer / ask / handoff / complete.
        if tool_for(plan.action).executor == "control":
            if plan.action == "ask":
                existing = task.facts.get(plan.ask_slot) if plan.ask_slot else None
                refused = bool(existing and "refused_reuse" in existing.depends_on)
                if not refused and (reuse := reusable(mem_ctx, plan.ask_slot, task)) is not None and (existing is None or existing.status != "confirmed"):
                    if isinstance(reuse, Fact):
                        val_shown = group_digits(reuse.display[-4:]) if reuse.secret_ref and reuse.display else (reuse.display or reuse.value or "")
                        pm = {"secret_ref": reuse.secret_ref, "display": reuse.display} if reuse.secret_ref else {"value": reuse.value or ""}
                        if plan.ask_slot:
                            task.facts[plan.ask_slot] = Fact(secret_ref=reuse.secret_ref, display=reuse.display, value=reuse.value, status="pending_readback", source="user", turn=task.budgets.turns)
                    else:
                        val_shown = str(reuse)
                        pm = {"value": val_shown}
                    task.current_question = Question(kind="yes_no", purpose="reuse", slot=plan.ask_slot, pending_memory=pm, text_en=say("reuse_fact", "en", value=val_shown))
                    task.status = Status.WAITING_USER
                    replies.append(_as_reply(say("reuse_fact", "en", value=val_shown), say("reuse_fact", "ta", value=val_shown), lang, kind="question", choices=["Yes", "No"], template="reuse_fact"))
                    return finish()

                q_key = (plan.ask_slot or _norm_key(plan.reply_en))[:80]
                q_cnt = task.progress.asked_counts.get(q_key, 0) + 1 if q_key else 1
                if q_key:
                    task.progress.asked_counts[q_key] = q_cnt
                    task.progress.last_question_key = q_key
                task.progress.repeat_question_count = q_cnt
                if q_cnt >= 3:
                    task.progress.asked_counts[q_key] = 0
                    task.progress.repeat_question_count = 0
                    task.current_question = None
                    task.stuck = StuckState(level=1, reason=f"repeated_{q_key}_3x")
                    task.status = Status.WAITING_USER
                    hl = task.procedure.helpline if task.procedure and task.procedure.helpline else None
                    if hl:
                        replies.append(_as_reply(say("repeat_user_helpline", "en", helpline=hl), say("repeat_user_helpline", "ta", helpline=hl), lang, template="repeat_user_helpline"))
                    else:
                        replies.append(_as_reply(say("repeat_escalated", "en"), say("repeat_escalated", "ta"), lang, template="repeat_escalated"))
                    return finish()

                task.current_question = Question(
                    kind="number" if plan.ask_digits else ("choice" if plan.ask_choices else "free"),
                    slot=plan.ask_slot,
                    digits_len=plan.ask_digits,
                    sensitive=plan.ask_secret,
                    choices=plan.ask_choices,
                    text_en=plan.reply_en,
                )
                task.status = Status.WAITING_USER
                replies.append(_as_reply(plan.reply_en, plan.reply_ta, lang, kind="question", choices=plan.ask_choices))
            elif plan.action == "handoff":
                ph = task.observation.page_hash if task.observation else ""
                task.pending_handoff = Handoff(kind=plan.handoff_kind, reason_en=plan.handoff_reason, page_hash=ph)
                task.control = "user"
                if self.deps.browser and self.deps.browser.has_session(task.task_id):
                    await self.deps.browser.set_control(task.task_id, "user")
                task.status = Status.WAITING_USER
                self.deps.events.publish(AgentEvent(type="handoff", task_id=task.task_id, session_id=task.session_id, data={"state": "requested", "kind": plan.handoff_kind}))
                replies.append(_as_reply(plan.reply_en, plan.reply_ta, lang, kind="handoff", template=f"handoff_{plan.handoff_kind}"))
            elif plan.action == "complete":
                # Completeness gate: send the planner back once per turn if the task is visibly
                # unfinished, instead of asking the user to confirm a half-done task.
                gaps = _completion_gaps(task)
                if gaps and not state.get("completeness_checked") and step_idx < max_steps - 1:
                    return {**again("COMPLETENESS: the task is not finished yet - " + "; ".join(gaps)
                                    + ". Finish these (or ask the user) before calling complete."),
                            "completeness_checked": True}
                if plan.value and not task.reference_id:
                    task.reference_id = plan.value
                ev_ref = completion_evidence(task.observation) if task.observation else None
                if ev_ref and not task.reference_id:
                    task.reference_id = ev_ref
                if task.submitted and ev_ref:
                    rep = await self._finalize_completion(task, lang, custom_en=plan.reply_en, custom_ta=plan.reply_ta)
                    replies.append(rep)
                elif task.submitted and not ev_ref:
                    if can_transition(task.stage, Stage.VERIFY_COMPLETION):
                        task.set_stage(Stage.VERIFY_COMPLETION)
                    task.last_error = "Submitted, waiting to confirm completion or reference number on the page."
                    if step_idx < max_steps - 1 and self.deps.browser and self.deps.browser.has_session(task.task_id):
                        res = await self._run_browser_action(task, "read", "", "")
                        self._record_step(task, "read", "", res, step_messages)
                        return again("Check the current page for confirmation or reference number before completing.")
                    task.current_question = Question(
                        kind="yes_no", purpose="verify_complete", slot="completion_confirmed",
                        text_en=say("verify_complete", "en"), choices=["Yes", "No"],
                    )
                    task.status = Status.WAITING_USER
                    replies.append(_as_reply(say("verify_complete", "en"), say("verify_complete", "ta"), lang, kind="question", choices=["Yes", "No"], template="verify_complete"))
                else:
                    if can_transition(task.stage, Stage.VERIFY_COMPLETION):
                        task.set_stage(Stage.VERIFY_COMPLETION)
                    task.current_question = Question(
                        kind="yes_no", purpose="verify_complete", slot="completion_confirmed",
                        text_en=say("verify_complete", "en"), choices=["Yes", "No"],
                    )
                    task.status = Status.WAITING_USER
                    replies.append(_as_reply(say("verify_complete", "en"), say("verify_complete", "ta"), lang, kind="question", choices=["Yes", "No"], template="verify_complete"))
            else:
                # Prevent verbatim repetition of the last spoken reply
                cand_norm = _norm_key(plan.reply_en)
                last_norm = task.recent_agent_replies[-1] if task.recent_agent_replies else ""
                if cand_norm and cand_norm == last_norm and step_idx < max_steps - 1 and task.status != Status.DONE:
                    return again("Do not repeat your last answer verbatim. Provide new verified details or run the needed tool.")
                task.status = Status.WAITING_USER if task.status != Status.DONE else Status.DONE
                replies.append(_as_reply(plan.reply_en, plan.reply_ta, lang))
            return finish()

        # Detect looping tool calls within the turn: the same call back-to-back, or any call
        # coming round a third time (A -> B -> A -> B -> A) on an unchanged page.
        page_hash = task.observation.page_hash if task.observation else ""
        sig = (plan.action, plan.target, "" if plan.value in task.facts else plan.value, page_hash)
        tool_sigs = state["tool_sigs"]
        if step_idx > 0 and (sig == state.get("last_tool_sig") or tool_sigs.count(sig) >= 2):
            task.last_error = f"Repeated tool call {plan.action} without page change"
            # The planned reply was written for a call we are not running: say what is true.
            replies.append(_as_reply(say("cannot_do", "en"), say("cannot_do", "ta"), lang, template="cannot_do"))
            return finish()
        return {"plan": plan, "last_tool_sig": sig, "tool_sigs": [*tool_sigs, sig], "assist": None, "route": "act"}

    @_node
    async def _node_act(self, state: ReActState) -> dict[str, Any]:
        """ACT: run the chosen tool behind the guard (domain policy, commit-action approval)."""
        task = state["task"]
        before = task.observation.model_copy(deep=True) if task.observation else None
        res, approval_reply = await self._execute_tool(task, state["plan"])
        if approval_reply is not None:
            return {"replies": [approval_reply], "route": "finish"}
        return {"tool_result": res, "obs_before": before, "route": "observe"}

    @_node
    async def _node_observe(self, state: ReActState) -> dict[str, Any]:
        """OBSERVE: record the tool result, advance the stage, detect handoffs, loop or stop."""
        task = state["task"]
        plan = state["plan"]
        res = state.get("tool_result")
        lang = state["lang"]
        step_idx = state["step_idx"]
        last_step = step_idx == state["max_steps"] - 1
        is_browser = tool_for(plan.action).executor == "browser"

        changes = _describe_changes(state.get("obs_before"), task.observation) if is_browser and res is not None and res.ok else ""
        self._record_step(task, plan.action, plan.target, res, state["step_messages"], changes=changes)

        # What the planner LOOKS at next step: the screenshot it asked for, or one taken for it
        # when text alone is failing (element keeps not being found, page has almost no text).
        images, visual_note = await self._visual_context(task, plan, res, state)
        seen = {"images": images, "images_step": step_idx + 1, "auto_shot": bool(state.get("auto_shot")),
                "visual_misses": state.get("visual_misses", 0) + int(bool(res is not None and not res.ok and res.error_kind == "locator"))}

        if res is not None and not res.ok:
            task.last_error = res.error or "tool step failed"
            err_low = (res.error or "").lower()
            if "disabled" in err_low:
                recovery_hint = (
                    "The target button/control is disabled. Check for missing required fields, unchecked consent boxes, "
                    "or re-enter inputs using `type` (real keystrokes) instead of `fill`, or inspect with `read`/`screenshot`."
                )
            elif res.error_kind in ("locator", "timeout"):
                recovery_hint = (
                    "Take ownership and try a simpler alternative: use `find`/`scroll`, `screenshot`, `run_js` "
                    "to inspect controls, or `search` for a direct/simpler official portal link."
                )
            else:
                recovery_hint = "Take ownership and try a simpler alternative approach before informing the user."
            # plan.reply_* was written before the tool ran; never let it claim a failed step worked.
            replies = [_as_reply(say("cannot_do", "en"), say("cannot_do", "ta"), lang, template="cannot_do")] if last_step else []
            return {
                **seen,
                "replies": replies,
                "assist": f"Previous {plan.action} failed ({res.error}). {recovery_hint}{visual_note}",
                "step_idx": step_idx + 1,
                "route": "next",
            }
        task.last_error = None

        # Automatic deterministic stage progression based on tool outcome
        stage = tool_for(plan.action).stage
        if stage is not None and can_transition(task.stage, stage):
            task.set_stage(stage)

        # Check if the resulting page requires user handoff (OTP, captcha, login, upload, payment).
        # Never short-circuit `screenshot` or `read`: the planner asked to inspect the page first.
        if task.observation and plan.action not in ("screenshot", "read"):
            ho_kind = next((f for f in HANDOFF_FLAGS if f in task.observation.flags), None)
            if ho_kind:
                task.pending_handoff = Handoff(
                    kind=ho_kind, reason_en=f"Page requires {ho_kind}", page_hash=task.observation.page_hash
                )
                task.control = "user"
                if self.deps.browser and self.deps.browser.has_session(task.task_id):
                    await self.deps.browser.set_control(task.task_id, "user")
                task.status = Status.WAITING_USER
                self.deps.events.publish(AgentEvent(type="handoff", task_id=task.task_id, session_id=task.session_id, data={"state": "requested", "kind": ho_kind}))
                return {
                    "replies": [_as_reply(say(f"handoff_{ho_kind}", "en"), say(f"handoff_{ho_kind}", "ta"), lang, kind="handoff", template=f"handoff_{ho_kind}")],
                    "route": "finish",
                }

        # Step cap reached: report the verified outcome, not the reply planned before the tool ran.
        replies = [_as_reply(say("step_done", "en"), say("step_done", "ta"), lang, template="step_done")] if last_step else []
        return {**seen, "replies": replies, "assist": visual_note.strip() or None, "step_idx": step_idx + 1, "route": "next"}

    async def _visual_context(self, task: TaskState, plan: PlanOut, res: ToolResult | None,
                              state: ReActState) -> tuple[list[Image], str]:
        """Images for the next planning step, and a note telling the planner why it has them."""
        if res is not None and res.ok and plan.action == "screenshot" and (png := res.data.get("png")):
            return [Image(png, res.data.get("mime", "image/png"))], " The screenshot you took is attached: look at it."
        if state.get("auto_shot"):  # at most one automatic screenshot per turn
            return [], ""
        reason = ""
        if res is not None and not res.ok and res.error_kind == "locator" and state.get("visual_misses", 0) >= 1:
            reason = "the element could not be found twice"
        elif (res is not None and res.ok and plan.action in ("navigate", "click", "reload", "back")
              and task.observation and task.observation.url
              and len(task.observation.text) < 80 and not task.observation.fields
              and not task.observation.links and not task.observation.buttons):
            reason = "the page has almost no readable text or controls"
        if not reason:
            return [], ""
        png = await self._screenshot(task, fmt="jpeg")
        if not png:
            return [], ""
        state["auto_shot"] = True  # local copy; persisted via the returned update below
        return [Image(png, "image/jpeg")], f" A screenshot of the screen is attached because {reason}: look at it."

    @_node
    async def _node_finish(self, state: ReActState) -> dict[str, Any]:
        """FINISH: scrub, log and persist the turn's replies (single exit for normal turns)."""
        replies = state.get("replies", [])
        if not replies:  # e.g. the step cap hit while REASON was re-thinking: never go silent
            key = "step_done" if state.get("step_idx", 0) > 0 else "fallback"
            replies = [_as_reply(say(key, "en"), say(key, "ta"), state.get("lang", state["task"].lang.user_pref), template=key)]
        return {"result": await self._finish(state["task"], replies)}

    async def _finalize_completion(self, task: TaskState, lang: str, *, custom_en: str = "", custom_ta: str = "") -> Reply:
        if task.stage != Stage.COMPLETED:
            if not can_transition(task.stage, Stage.COMPLETED):
                # The user confirmed completion; record it, but leave a trace of the odd path.
                log.warning("completing task %s from stage %s outside the transition table", task.task_id, task.stage)
                await self.deps.store.audit(task.task_id, "stage_override", {"from": task.stage.value, "to": Stage.COMPLETED.value})
            task.set_stage(Stage.COMPLETED)
        task.status = Status.DONE
        receipt = f"Service: {task.service or task.goal_en}\nReference: {task.reference_id or 'N/A'}\n"
        await self.deps.memory.artifacts.put(
            user_id=task.user_id, kind="receipt_text", data=receipt,
            mime="text/plain", title="Completion receipt",
            session_id=task.session_id, task_id=task.task_id,
        )
        if png := await self._screenshot(task):
            await self.deps.memory.artifacts.put(
                user_id=task.user_id, kind="receipt", data=png,
                mime="image/png", title="Completion screenshot",
                session_id=task.session_id, task_id=task.task_id,
            )
        if task.reference_id:
            await self.deps.store.schedule_job(task.task_id, self.deps.store.clock() + self.deps.settings.agent_follow_up_delay_s, "follow_up")
        if custom_en:
            return _as_reply(custom_en, custom_ta, lang, template="completed")
        if task.reference_id:
            return _as_reply(say("completed", "en", ref=task.reference_id), say("completed", "ta", ref=task.reference_id), lang, template="completed")
        return _as_reply(say("completed_verified", "en"), say("completed_verified", "ta"), lang, template="completed_verified")

    def _record_step(self, task: TaskState, action: str, target: str, res: ToolResult | None,
                     step_messages: list[Message], *, changes: str = "") -> None:
        secret_refs = [f.secret_ref for f in task.facts.values() if f.secret_ref]
        safe_target = "[blocked]" if (res is not None and res.error_kind == "blocked") else (target or "")
        for ref in secret_refs:
            safe_target = safe_target.replace(ref, "[secret]")
        data = res.data if res is not None and isinstance(res.data, dict) else {}
        if res is None:
            detail = "no result"
            ok = True
        elif res.ok:
            obs_url = task.observation.url if task.observation else ""
            if dls := data.get("downloads"):
                saved = [d.get("file_name") for d in dls if d.get("saved")]
                failed = [d.get("file_name") for d in dls if not d.get("saved")]
                detail = f"downloaded: {', '.join(saved)}" if saved else f"download failed: {', '.join(failed)}"
            elif action == "run_js":
                detail = f"returned {data.get('result', 'null')}"
            elif action == "find":
                detail = f"found and scrolled into view after {data.get('steps', 0)} scroll(s)"
            elif action == "dismiss":
                detail = f"closed: {', '.join(data.get('closed') or []) or 'nothing to close'}"
            elif action == "screenshot":
                detail = "screenshot taken; it is attached to this step"
            else:
                detail = data.get("url") or obs_url or "ok"
            ok = True
        else:
            detail = "navigation blocked" if res.error_kind == "blocked" else (res.error or "error")
            ok = False
        detail_str = str(detail)
        if res is not None and res.verification_notes:
            detail_str += " | notes: " + "; ".join(res.verification_notes[:4])
        for ref in secret_refs:
            detail_str = detail_str.replace(ref, "[secret]")
        limit = _STEP_DETAIL_CHARS.get(action, 300)
        entry = {"turn": task.budgets.turns, "action": action, "target": safe_target[:80], "ok": ok, "detail": detail_str[:140]}
        task.step_trace = (task.step_trace + [entry])[-12:]
        step_messages.append(Message(role="assistant", content=f"Called tool `{action}` on `{safe_target[:60]}`"))
        step_messages.append(Message(
            role="user",
            content=f"Tool `{action}` result: ok={ok}; detail={detail_str[:limit]}."
                    + (f"\nCHANGES: {changes}" if changes else "")
                    + " Inspect updated state and continue.",
        ))

    async def _audit_safe(self, task_id: str, kind: str, data: dict[str, Any]) -> None:
        """Best-effort audit record; observability must never break a turn."""
        with contextlib.suppress(Exception):
            await self.deps.store.audit(task_id, kind, data)

    @staticmethod
    def _redact_text(task: TaskState, text: str) -> str:
        out = text
        for f in task.facts.values():
            if f.secret_ref:
                out = out.replace(f.secret_ref, "[secret]")
        return out

    async def _plan(
        self,
        task: TaskState,
        user_msg: str,
        mem_ctx=None,
        *,
        assist: str | None = None,
        step_messages: list[Message] | None = None,
        images: list[Image] | None = None,
    ) -> PlanOut | None:
        mem_ctx = mem_ctx or await gather(self.deps.memory, task)
        cfg = self.deps.settings
        pkt = build_packet(task, cfg.agent_packet_tokens, budget_left(task, Limits()), assist=assist, memory=mem_ctx)
        pkt_text = pkt.text if hasattr(pkt, "text") else str(pkt)
        step_ctx = ("\n" + "\n".join(m.content for m in step_messages[-4:])) if step_messages else ""
        prompt = f"{pkt_text}{step_ctx}\nUser message: {user_msg}"
        task.budgets.llm_calls += 1
        msgs = [Message(role="system", content=_SYSTEM_PROMPT),
                Message(role="user", content=prompt, images=tuple(images or ()))]
        kw = dict(
            prefer=cfg.agent_plan_model,
            max_output_tokens=cfg.agent_plan_max_tokens,
            temperature=cfg.agent_plan_temperature,
            use_cache=False,
        )
        t0 = time.perf_counter()
        prompt_preview = self._redact_text(task, prompt)[-2400:]
        try:
            if hasattr(self.deps.llm, "generate_tool_step"):
                call = self.deps.llm.generate_tool_step(msgs, AGENT_TOOLS, PlanOut, **kw)
            else:
                call = self.deps.llm.generate_json(msgs, PlanOut, **kw)
            plan = await _with_timeout(call, cfg.agent_llm_timeout_s, "planning LLM call")
            latency_ms = round((time.perf_counter() - t0) * 1000)
            decision = None
            if plan is not None:
                val_preview = "[secret]" if (plan.value in task.facts and task.facts[plan.value].secret_ref) else self._redact_text(task, plan.value)[:120]
                decision = {
                    "action": plan.action,
                    "target": self._redact_text(task, plan.target)[:160],
                    "value": val_preview,
                    "reply_en": plan.reply_en[:240],
                    "reply_ta": plan.reply_ta[:240],
                    "next_stage": plan.next_stage.value if plan.next_stage else None,
                    "goal_en": plan.goal_en[:160] if plan.goal_en else None,
                    "service": plan.service,
                    "ask_slot": plan.ask_slot,
                    "handoff_kind": plan.handoff_kind,
                }
            trace_payload = {
                "turn": task.budgets.turns,
                "model": cfg.agent_plan_model,
                "latency_ms": latency_ms,
                "images_count": len(images or ()),
                "ok": plan is not None,
                "prompt_preview": prompt_preview,
                "decision": decision,
            }
            await self._audit_safe(task.task_id, "llm_plan", trace_payload)
            self.deps.events.publish(AgentEvent(
                type="llm_plan", task_id=task.task_id, session_id=task.session_id,
                data={k: v for k, v in trace_payload.items() if k != "prompt_preview"},
            ))
            return plan
        except (LLMError, TimeoutError) as e:
            latency_ms = round((time.perf_counter() - t0) * 1000)
            await self._audit_safe(task.task_id, "llm_plan", {
                "turn": task.budgets.turns,
                "model": cfg.agent_plan_model,
                "latency_ms": latency_ms,
                "images_count": len(images or ()),
                "ok": False,
                "prompt_preview": prompt_preview,
                "error": str(e)[:200],
            })
            log.warning("LLM plan failed: %s", e)
            return None

    async def _screenshot(self, task: TaskState, fmt: str = "png") -> bytes | None:
        """Best-effort masked screenshot (receipts, approval review, planner vision); never fails a turn."""
        if not self.deps.browser or not hasattr(self.deps.browser, "screenshot"):
            return None
        if not self.deps.browser.has_session(task.task_id):
            return None
        try:
            return await _with_timeout(self.deps.browser.screenshot(task.task_id, fmt=fmt), self.deps.settings.agent_tool_timeout_s, "screenshot")
        except Exception as e:
            log.debug("screenshot skipped: %s", e)
            return None

    async def _execute_tool(self, task: TaskState, plan: PlanOut) -> tuple[ToolResult | None, Reply | None]:
        lang = task.lang.user_pref
        action = plan.action
        tool = tool_for(action)

        if tool.executor == "search":
            task.budgets.research_calls += 1
            svc_name = plan.target or task.service or task.goal_en or "government service"
            region = task.facts.get("state", Fact()).value
            t0 = time.perf_counter()
            self.deps.events.publish(AgentEvent(
                type="tool_start", task_id=task.task_id, session_id=task.session_id,
                data={"tool": "search", "target": svc_name[:160], "turn": task.budgets.turns},
            ))

            async def _finish_search(ok: bool, detail: str = "", error: str | None = None, sources: list[str] | None = None) -> None:
                latency_ms = round((time.perf_counter() - t0) * 1000)
                await self._audit_safe(task.task_id, "tool_call", {
                    "tool": "search", "target": svc_name[:160], "ok": ok,
                    "detail": detail[:200], "error": error[:200] if error else None,
                    "latency_ms": latency_ms, "sources": sources or [], "turn": task.budgets.turns,
                })
                self.deps.events.publish(AgentEvent(
                    type="tool_end", task_id=task.task_id, session_id=task.session_id,
                    data={"tool": "search", "target": svc_name[:160], "ok": ok, "error": error[:160] if error else None, "latency_ms": latency_ms},
                ))

            cached = await self.deps.memory.knowledge.get(svc_name, region)
            if cached is not None:
                task.procedure = cached
                await _finish_search(True, detail=f"cached: {cached.official_url}", sources=[cached.official_url] if cached.official_url else [])
                return ToolResult(ok=True, data={"cached": True, "url": cached.official_url}), None
            try:
                ctx_str = " ; ".join(t.text_en for t in task.recent_turns[-4:] if t.role == "user")
                bundle = await _with_timeout(
                    self.deps.search.research(ResearchRequest(service=svc_name, region=region, context=ctx_str)),
                    self.deps.settings.agent_search_timeout_s, "research",
                )
                task.sources = [
                    Source(url=h.url, title=h.title, snippet=h.content[:300], official=h.official, score=h.rank_score)
                    for h in bundle.hits[:5]
                ]
                for p in bundle.pages[:3]:
                    await self.deps.memory.artifacts.put(
                        user_id=task.user_id, kind="research_page", data=p.text,
                        mime="text/plain", title=p.url[:120],
                        session_id=task.session_id, task_id=task.task_id,
                    )
                try:
                    dig = await _with_timeout(self.deps.llm.generate_json(
                        [
                            Message(role="system", content="Extract structured official Procedure from these citations."),
                            Message(role="user", content=json.dumps({
                                "service": svc_name, "region": region,
                                "citations": [c.model_dump(mode="json") for c in bundle.citations],
                            })),
                        ],
                        DigestOut,
                        prefer=self.deps.settings.agent_digest_model,
                    ), self.deps.settings.agent_llm_timeout_s, "digest LLM call")
                    dig.procedure.citations = bundle.citations
                    proc = verify_procedure(dig.procedure)
                    task.procedure = proc
                    self.deps.events.publish(AgentEvent(type="research", task_id=task.task_id, session_id=task.session_id, data={"service": proc.service, "verified": proc.verified}))
                    await self.deps.memory.knowledge.put(proc)
                    await self.deps.memory.artifacts.put(
                        user_id=task.user_id, kind="procedure", data=proc.model_dump_json(indent=2),
                        mime="application/json", title=f"{proc.service} procedure",
                        session_id=task.session_id, task_id=task.task_id,
                    )
                except (LLMError, TimeoutError) as le:
                    log.debug("digest skipped: %s", le)
                    task.procedure = Procedure(service=svc_name, region=region or "india", citations=bundle.citations, verified=False)
                srcs = [s.url for s in task.sources[:5]]
                await _finish_search(True, detail=f"{len(srcs)} sources", sources=srcs)
                return ToolResult(ok=True, data={"sources": [s.url for s in task.sources[:3]]}), None
            except ToolError as e:
                await _finish_search(False, error=str(e))
                return ToolResult(ok=False, status="error", error=str(e), error_kind=e.kind), None
            except TimeoutError as e:
                await _finish_search(False, error=str(e))
                return ToolResult(ok=False, status="error", error=str(e), error_kind="timeout"), None
            except Exception as e:  # network / parsing failures in search must not kill the turn
                log.warning("research failed for %r: %s", svc_name, e)
                await _finish_search(False, error=f"research failed: {type(e).__name__}")
                return ToolResult(ok=False, status="error", error=f"research failed: {type(e).__name__}", error_kind="other"), None

        if tool.executor != "browser":
            return ToolResult(ok=False, status="error", error=f"{action} is not an executable tool", error_kind="bad_args"), None
        if not self.deps.browser:
            return ToolResult(ok=False, status="error", error="browser unavailable", error_kind="unavailable"), None

        approval_ttl = timedelta(seconds=self.deps.settings.agent_approval_ttl_s)
        # Domain policy check (navigate)
        if tool.guard == "domain":
            url = plan.target.strip()
            dev_hosts = {h.lower() for h in self.deps.settings.dev_hosts()}
            outcome, why = navigation_policy(url, approved=task.approved_domains, dev_hosts=dev_hosts)
            if outcome == "deny":
                msg = f"navigation blocked: {why}"
                task.last_error = msg
                await self.deps.store.audit(task.task_id, "guard", {"outcome": "deny", "reason": msg})
                return ToolResult(ok=False, status="error", error=msg, error_kind="blocked"), None
            if outcome == "approve":
                host = host_of(url) or url
                details_str = f"Open external website {host}"
                prop = {"action": "navigate", "url": url, "host": host}
                task.pending_approval = Approval(
                    kind="domain", host=host, action_hash=action_hash(prop), proposal=prop,
                    summary_en=f"Open external website {host}",
                    expires_at=utcnow() + approval_ttl,
                )
                task.status = Status.WAITING_USER
                self.deps.events.publish(AgentEvent(type="approval", task_id=task.task_id, session_id=task.session_id, data={"approval_id": task.pending_approval.approval_id, "summary": details_str}))
                return None, _as_reply(
                    say("approval_domain", "en", host=host),
                    say("approval_domain", "ta", host=host),
                    lang, kind="approval", choices=["Yes", "No"], template="approval_domain",
                )

        # Risk guard before anything that may submit (click / press)
        elif tool.guard == "commit":
            label = plan.target
            if task.observation:
                prefix = f"[{plan.target}]"
                for el in task.observation.elements:
                    if el.startswith(prefix):
                        label = el
                        break
            is_nav_link = bool(task.observation and label in task.observation.links and label not in task.observation.buttons)
            if (not is_nav_link and is_commit_label(label)) or (action == "press" and (plan.target or "").lower() == "enter" and task.observation and task.observation.fields and any(is_commit_label(b) for b in task.observation.buttons)):
                ph = task.observation.page_hash if task.observation else ""
                shot_id = None
                if png := await self._screenshot(task):
                    ref = await self.deps.memory.artifacts.put(
                        user_id=task.user_id, kind="review_screenshot", data=png, mime="image/png",
                        title=f"Review before {label}"[:120], session_id=task.session_id, task_id=task.task_id,
                    )
                    shot_id = ref.artifact_id
                fields_summary = ", ".join(f"{f.label}: {f.value}" for f in (task.observation.fields if task.observation else []) if f.value)
                details_str = f"{label} ({fields_summary})" if fields_summary else label
                prop = {"action": action, "target": plan.target, "label": label}
                task.pending_approval = Approval(
                    kind="action", screenshot_id=shot_id, action_hash=action_hash(prop), proposal=prop,
                    summary_en=f"Submit / confirm: {label}",
                    details=details_str,
                    page_hash=ph,
                    expires_at=utcnow() + approval_ttl,
                )
                task.status = Status.WAITING_USER
                self.deps.events.publish(AgentEvent(type="approval", task_id=task.task_id, session_id=task.session_id, data={"approval_id": task.pending_approval.approval_id, "summary": details_str}))
                return None, _as_reply(
                    say("approval_request", "en", details=details_str),
                    say("approval_request", "ta", details=details_str),
                    lang, kind="approval", choices=["Yes", "No"], template="approval_request",
                )

        return await self._run_browser_action(task, action, plan.target, plan.value), None

    async def _run_browser_action(self, task: TaskState, action: str, target: str, value: str,
                                  *, approved: bool = False) -> ToolResult:
        """Map one planner action to one typed browser call and run it (bounded, audited).

        ``approved``: the user said yes to this exact action, so a native "Are you sure?" dialog
        it raises may be accepted. Without it, commit-like dialogs are declined and reported.
        """
        if not self.deps.browser:
            return ToolResult(ok=False, status="error", error="browser unavailable", error_kind="unavailable")
        task.budgets.browser_actions += 1
        secret_val: str | None = None
        if action in ("fill", "type", "select") and value in task.facts:
            f = task.facts[value]
            if f.secret_ref:
                value = f.secret_ref
            elif f.value is not None:
                value = f.value
        if action in ("fill", "type") and value.startswith("secret://"):
            try:
                secret_val = await self.deps.memory.vault.resolve(value)
            except KeyError:
                return ToolResult(ok=False, status="error", error="secret missing from vault", error_kind="other")

        def _target(t: str) -> Target:
            t = t.strip()
            if t.startswith("e") and t[1:].isdigit():
                return Target(kind="ref", value=t)
            if action in ("click", "hover"):
                if task.observation and t in task.observation.buttons:
                    return Target(kind="role", role="button", value=t)
                if task.observation and t in task.observation.links:
                    return Target(kind="role", role="link", value=t)
                return Target(kind="text", value=t)
            return Target(kind="label", value=t)

        try:
            call = self._browser_call(action, target, value, _target, approved=approved)
        except ValueError as e:  # pydantic validation: empty target, unknown key...
            return ToolResult(ok=False, status="error", error=f"bad arguments for {action}: {str(e).splitlines()[0][:160]}", error_kind="bad_args")
        if call is None:
            return ToolResult(ok=False, status="error", error=f"unknown action {action}", error_kind="bad_args")

        fill_val = secret_val if secret_val is not None else (value if action in ("fill", "type") else None)
        safe_tgt = self._redact_text(task, target)[:160]
        self.deps.events.publish(AgentEvent(
            type="tool_start", task_id=task.task_id, session_id=task.session_id,
            data={"tool": call.tool, "action": action, "target": safe_tgt, "turn": task.budgets.turns},
        ))
        t0 = time.perf_counter()
        try:
            res = await _with_timeout(
                self.deps.browser.execute(task.task_id, call, fill_val),
                self.deps.settings.agent_tool_timeout_s, f"browser {action}",
            )
        except (BrowserError, ToolError) as e:
            kind = getattr(e, "kind", "other")
            self.deps.events.publish(AgentEvent(
                type="tool_end", task_id=task.task_id, session_id=task.session_id,
                data={"tool": call.tool, "action": action, "target": safe_tgt, "ok": False, "error": str(e)[:160], "latency_ms": round((time.perf_counter() - t0) * 1000)},
            ))
            return ToolResult(ok=False, status="error", error=str(e), error_kind=kind)
        except TimeoutError as e:
            self.deps.events.publish(AgentEvent(
                type="tool_end", task_id=task.task_id, session_id=task.session_id,
                data={"tool": call.tool, "action": action, "target": safe_tgt, "ok": False, "error": str(e)[:160], "latency_ms": round((time.perf_counter() - t0) * 1000)},
            ))
            return ToolResult(ok=False, status="error", error=str(e), error_kind="timeout")

        if res.observation is not None:
            task.observation = res.observation
            self.deps.events.publish(AgentEvent(type="browser", task_id=task.task_id, session_id=task.session_id, data={"url": res.observation.url, "title": res.observation.title}))
            if res.observation.fields:
                self.deps.events.publish(AgentEvent(type="form_card", task_id=task.task_id, session_id=task.session_id, data={"fields": [f.model_dump() for f in res.observation.fields]}))
        if action == "screenshot" and (png := res.data.get("png")):
            ref = await self.deps.memory.artifacts.put(
                user_id=task.user_id, kind="screenshot", data=png, mime=res.data.get("mime", "image/png"),
                title=f"Screenshot: {(task.observation.title if task.observation else '')[:100]}",
                session_id=task.session_id, task_id=task.task_id,
            )
            res.data["artifact_id"] = ref.artifact_id
            self.deps.events.publish(AgentEvent(type="screenshot", task_id=task.task_id, session_id=task.session_id, data={"artifact_id": ref.artifact_id}))
        for dl in (res.data.get("downloads") or ()):
            if dl.get("saved") and dl.get("path"):
                dl_path = Path(dl["path"])
                if dl_path.exists():
                    with contextlib.suppress(Exception):
                        raw = dl_path.read_bytes()
                        ref = await self.deps.memory.artifacts.put(
                            user_id=task.user_id, kind="download", data=raw,
                            mime=dl.get("mime") or "application/octet-stream",
                            title=dl["file_name"],
                            session_id=task.session_id, task_id=task.task_id,
                            meta={"file_name": dl["file_name"], "url": dl.get("url", ""), "local_path": str(dl_path)},
                        )
                        dl["artifact_id"] = ref.artifact_id
                        self.deps.events.publish(AgentEvent(
                            type="download", task_id=task.task_id, session_id=task.session_id,
                            data={"artifact_id": ref.artifact_id, "file_name": dl["file_name"], "mime": ref.mime, "size": dl["size"]},
                        ))
        cp = {"tool": call.tool, "target": target[:200], "outcome": "progressed" if res.ok else "error"}
        if res.verification_notes:
            cp["notes"] = res.verification_notes[:5]
        task.checkpoint = cp
        self.deps.events.publish(AgentEvent(type="checkpoint", task_id=task.task_id, session_id=task.session_id, data=cp))
        self.deps.events.publish(AgentEvent(
            type="tool_end", task_id=task.task_id, session_id=task.session_id,
            data={"tool": call.tool, "action": action, "target": safe_tgt, "ok": res.ok, "error": res.error[:160] if res.error else None, "url": res.observation.url if res.observation else None, "latency_ms": round((time.perf_counter() - t0) * 1000)},
        ))
        await self.deps.store.audit(task.task_id, "checkpoint", cp)
        return res

    @staticmethod
    def _browser_call(action: str, target: str, value: str, tgt: Callable[[str], Target], *, approved: bool):
        """The typed BrowserCall for a planner action, or None if the action is not a browser one."""
        secret_fact = value if value.startswith("secret://") else None
        match action:
            case "navigate":
                return Navigate(url=target)
            case "read":
                return Read()
            case "back":
                return Back()
            case "reload":
                return Reload()
            case "dismiss":
                return Dismiss()
            case "scroll":
                d = target.lower().strip() if target else "down"
                return Scroll(direction=d if d in ("down", "up", "top", "bottom", "auto") else "down")  # type: ignore[arg-type]
            case "find":
                return Find(text=target or value)
            case "wait":
                return WaitForState(visible_text=target or None, timeout_ms=10000)
            case "screenshot":
                return Screenshot(reason="visual_verification", full_page=(value or target).strip().lower() == "full")
            case "run_js":
                return Evaluate(script=target or value)
            case "click":
                return Touch(target=tgt(target), action="click", confirm_dialogs=approved)
            case "hover":
                return Touch(target=tgt(target), action="hover")
            case "check" | "uncheck":
                return Touch(target=tgt(target), action=action)
            case "select":
                return Touch(target=tgt(target), action="select", option=value)
            case "fill":
                return Write(target=tgt(target), fact=secret_fact)
            case "type":
                return Write(target=tgt(target), fact=secret_fact, mode="type")
            case "clear":
                return Write(target=tgt(target), mode="clear")
            case "press":
                return Press(key=target or value or "Enter", confirm_dialogs=approved)
        return None

    async def _resolve_approval(self, task: TaskState, approved: bool) -> TurnResult:
        pa = task.pending_approval
        task.pending_approval = None
        lang = task.lang.user_pref
        if not approved:
            await self.deps.store.audit(task.task_id, "approval", {"approval_id": pa.approval_id, "outcome": "rejected"})
            return await self._finish(task, [_as_reply(say("approval_rejected", "en"), say("approval_rejected", "ta"), lang, template="approval_rejected")])
        prop = pa.proposal or {}
        stale = await self._approval_stale(task, pa)
        await self.deps.store.audit(task.task_id, "approval", {"approval_id": pa.approval_id, "outcome": stale or "approved"})
        if stale:
            # Never run a "yes" against something other than what the user reviewed: re-plan on
            # the current page, which asks again if the action is still wanted.
            expired = _as_reply(say("approval_expired", "en"), say("approval_expired", "ta"), lang, template="approval_expired")
            return await self._continue(task, f"The earlier approval was not used ({stale}). Inspect the current page and decide again.", [expired])
        if prop.get("action") == "navigate":
            host = prop.get("host") or pa.host
            if host and host not in task.approved_domains:
                task.approved_domains.append(host)
            if hasattr(self.deps.browser, "set_policy"):
                self.deps.browser.set_policy(task.task_id, task.approved_domains)
            res = await self._run_browser_action(task, "navigate", prop["url"], "")
        else:
            res = await self._run_browser_action(task, prop.get("action", "click"), prop.get("target", ""), "", approved=True)
            if res.ok:
                task.submitted = True
        if not res.ok:
            return await self._finish(task, [_as_reply(say("cannot_do", "en"), say("cannot_do", "ta"), lang, template="cannot_do")])
        return await self._continue(task, f"The user approved and I ran {prop.get('action', 'the action')}. Inspect the updated page and continue.")

    async def _approval_stale(self, task: TaskState, pa: Approval) -> str | None:
        """Why an approval must not be executed now, or None if it is still valid."""
        if pa.expires_at < utcnow():
            return "expired"
        if action_hash(pa.proposal or {}) != pa.action_hash:
            return "proposal changed"
        if pa.kind == "action" and pa.page_hash:
            await self._refresh_observation(task)
            if not task.observation or task.observation.page_hash != pa.page_hash:
                return "page changed"
        return None

    async def _finish(self, task: TaskState, replies: list[Reply], *, allow_repeat: bool = False) -> TurnResult:
        secret_refs = [f.secret_ref for f in task.facts.values() if f.secret_ref]
        secret_vals = await self.deps.memory.vault.values(secret_refs) if secret_refs else []
        cleaned: list[Reply] = []
        seen_in_turn: set[str] = set()
        for r in replies:
            t_disp = scrub(r.text, secret_vals) if secret_vals else r.text
            t_en = scrub(r.text_en, secret_vals) if secret_vals else r.text_en
            if r.template not in ("readback_digits", "number_partial"):
                t_disp = sanitize_tts_text(t_disp) or t_disp
                t_en = sanitize_tts_text(t_en) or t_en
            norm = _norm_key(t_disp)
            if not allow_repeat and norm and norm in seen_in_turn:
                continue
            if norm:
                seen_in_turn.add(norm)
            cr = Reply(text=t_disp, text_en=t_en, lang=r.lang, kind=r.kind, choices=r.choices, template=r.template)
            cleaned.append(cr)
            logged_en = "[readback]" if cr.template == "readback_digits" else cr.text_en
            logged_disp = "[readback]" if cr.template == "readback_digits" else cr.text
            if norm and cr.template not in ("readback_digits", "number_partial", "silence_prompt"):
                task.recent_agent_replies = (task.recent_agent_replies + [_norm_key(logged_en)])[-6:]
            task.recent_turns.append(Turn(
                turn=task.budgets.turns, role="agent", text_en=logged_en, text_original=logged_disp, lang=cr.lang
            ))
            await self.deps.memory.conversation.add(
                role="agent", text_en=logged_en, text_original=logged_disp, lang=cr.lang,
                session_id=task.session_id, task_id=task.task_id, kind=cr.kind,
            )
            self.deps.events.publish(AgentEvent(
                type="reply", task_id=task.task_id, session_id=task.session_id,
                data=cr.model_dump(),
            ))
        trim_turns(task, getattr(self.deps.settings, "turn_window", 8))
        task.summary = summarize(task)
        self.deps.events.publish(AgentEvent(type="status", task_id=task.task_id, session_id=task.session_id, data={"status": task.status.value, "stage": task.stage.value}))
        await self.deps.store.save_task(task, processed_event_id=_TURN_EVENT_ID.get())
        return TurnResult(task=task, replies=cleaned)


if __name__ == "__main__":
    import sys

    print(export_graph_png(sys.argv[1] if len(sys.argv) > 1 else GRAPH_PNG_PATH))
