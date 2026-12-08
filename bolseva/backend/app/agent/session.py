"""SessionRuntime, TaskWorker, and App wiring."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..browser import BrowserSessionManager, PlaywrightBrowserService
from ..config import Settings
from ..files import parse_uploaded_file
from ..llm import LLMClient, ResponseCache, build_llm
from ..memory_store import OPEN, ArtifactRef, MemoryHub, Session
from ..privacy import load_or_create_key
from ..search import CreditGuard, SearchService, TavilyProvider
from ..store import open_store
from .guard import say
from .loop import AgentDeps, AgentRuntime, TurnResult
from .state import AgentEvent, Event, EventBus, Handoff, OutMessage, Question, Reply, Stage, Status

log = logging.getLogger("bolseva.session")


@dataclass
class SessionStart:
    session: Session
    replies: list[Reply]
    resume_task_id: str | None = None


@dataclass
class UploadResult:
    artifact: ArtifactRef
    task_id: str | None
    turn: TurnResult | None
    parsed: dict[str, Any] = field(default_factory=dict)


class SessionRuntime:
    def __init__(self, runtime: AgentRuntime):
        self.rt = runtime
        self.deps = runtime.deps
        self.mem = runtime.deps.memory

    async def start(self, user_id: str, channel: str = "app", lang: str | None = None,
                    resume: bool = True) -> SessionStart:
        users = await self.mem.users.all(user_id)
        lang = lang or users.get("language") or "en"
        session = await self.mem.sessions.start(user_id, channel, lang)
        open_tasks = await self.mem.tasks.open(user_id) if resume else []
        for t in open_tasks:
            task = await self.deps.store.get_task(t.task_id)
            if task is None:
                continue
            has_progress = bool(
                task.service
                or task.facts
                or task.observation is not None
                or task.stage != Stage.UNDERSTAND_REQUEST
                or task.budgets.browser_actions > 0
            )
            if not has_progress:
                continue
            await self.mem.sessions.set_active(session.session_id, t.task_id)
            task.session_id = session.session_id
            task.current_question = Question(kind="yes_no", purpose="resume", text_en="Shall we continue?")
            await self.deps.store.save_task(task)
            goal = _topic_label(task, t, lang)
            text = say("resume", lang, goal=goal[:80])
            reply = Reply(text=text, text_en=say("resume", "en", goal=_topic_label(task, t, "en")[:80]),
                          lang=lang, kind="question", template="resume", choices=["Yes", "No"])
            await self.mem.conversation.add(role="agent", text_en=reply.text_en, text_original=text, lang=lang,
                                            session_id=session.session_id, task_id=t.task_id, kind="question")
            return SessionStart(await self.mem.sessions.get(session.session_id), [reply], t.task_id)
        reply = Reply(text=say("greeting", lang), text_en=say("greeting", "en"), lang=lang, kind="say",
                      template="greeting")
        await self.mem.conversation.add(role="agent", text_en=reply.text_en, text_original=reply.text, lang=lang,
                                        session_id=session.session_id, task_id=None)
        return SessionStart(session, [reply])

    async def say(self, session_id: str, text: str, **payload) -> TurnResult:
        session = await self.mem.sessions.get(session_id)
        if session is None or not session.open:
            raise KeyError(f"no open session {session_id}")
        tid = session.active_task_id
        if tid:
            task = await self.deps.store.get_task(tid)
            if task is None or (task.status in (Status.DONE, Status.FAILED) and not _about_task(text, task)):
                tid = None
        if tid is None:
            task = await self.rt.create_task(session.user_id, session_id=session_id, lang=session.lang)
            tid = task.task_id
            await self.mem.sessions.set_active(session_id, tid)
        r = await self.rt.handle(Event(task_id=tid, kind="user_message", text=text, payload=payload), session_id)
        return await self._follow_switch(session, r, text, payload)

    async def _follow_switch(self, session: Session, r: TurnResult, text: str, payload: dict,
                             depth: int = 0) -> TurnResult:
        if not r.switch or depth > 1:
            return r
        if r.switch.get("new_goal"):
            new = await self.rt.create_task(session.user_id, session_id=session.session_id,
                                            lang=r.task.lang.user_pref)
            target = new.task_id
        else:
            target = r.switch.get("task_id")
            if not target or await self.deps.store.get_task(target) is None:
                return r
        await self.mem.sessions.set_active(session.session_id, target)
        r2 = await self.rt.handle(Event(task_id=target, kind="user_message", text=text, payload=payload),
                                  session.session_id)
        r2 = await self._follow_switch(session, r2, text, payload, depth + 1)
        r2.extra = r.replies + r2.extra
        return r2

    async def approve(self, task_id: str, approval_id: str, approved: bool) -> TurnResult:
        return await self.rt.approve(task_id, approval_id, approved)

    async def approve_task(self, task_id: str, approval_id: str, approved: bool) -> TurnResult:
        return await self.rt.approve(task_id, approval_id, approved)

    async def take_control(self, task_id: str) -> None:
        await self.deps.browser.set_control(task_id, "user")
        task = await self.deps.store.get_task(task_id)
        if task:
            task.control = "user"
            if task.pending_handoff is None:
                ph = task.observation.page_hash if task.observation else ""
                task.pending_handoff = Handoff(kind="takeover", reason_en="User took control", page_hash=ph)
            task.status = Status.WAITING_USER
            await self.deps.store.save_task(task)
            self.deps.bus.publish(AgentEvent(type="handoff", task_id=task_id, session_id=task.session_id,
                                             data={"state": "taken", "kind": "takeover"}))

    async def return_control(self, task_id: str) -> TurnResult:
        await self.deps.browser.set_control(task_id, "agent")
        task = await self.deps.store.get_task(task_id)
        if task:
            task.control = "agent"
            if task.pending_handoff is None:
                task.pending_handoff = Handoff(kind="takeover", page_hash="")
            await self.deps.store.save_task(task)
        return await self.rt.return_control(task_id)

    async def end(self, session_id: str) -> str:
        session = await self.mem.sessions.get(session_id)
        if session is None:
            return ""
        if not session.open:
            return session.summary
        summary = await self.mem.conversation.summarize_session(session_id)
        await self.mem.sessions.end(session_id, summary)
        await self.mem.artifacts.complete_session(
            session_id, transcript=await self.mem.conversation.for_session(session_id, limit=100_000))
        tasks = await self.deps.store.list_tasks(session.user_id)
        in_use = {f.secret_ref for t in tasks if t.status not in (Status.DONE, Status.FAILED)
                  for f in t.facts.values() if f.secret_ref}
        for t in tasks:
            refs = {f.secret_ref for f in t.facts.values() if f.secret_ref}
            if t.session_id == session_id and t.status == Status.DONE and not refs & in_use:
                await self.mem.vault.purge(t.task_id)
        for t in await self.mem.tasks.open(session.user_id):
            jobs = await self.deps.store.jobs(t.task_id)
            if t.status in {s.value for s in OPEN} and not any(
                    j.status == "pending" and j.reason in ("reminder", "follow_up", "retry", "wake", "continue")
                    for j in jobs):
                await self.deps.store.schedule_job(t.task_id, time.time() + getattr(self.deps.settings, "reminder_delay_s", 1800.0),
                                                   "reminder")
        return summary

    async def add_upload(self, session_id: str, *, data: bytes, file_name: str, mime: str) -> UploadResult:
        session = await self.mem.sessions.get(session_id)
        if session is None or not session.open:
            raise KeyError(f"no open session {session_id}")
        tid = session.active_task_id
        parsed = parse_uploaded_file(data, mime, file_name)
        parsed_meta = {
            "ok": parsed.ok,
            "page_count": parsed.page_count,
            "scanned": parsed.scanned,
            "text_preview": parsed.text_preview,
            "error": parsed.error,
        }
        ref = await self.mem.artifacts.put_upload(
            user_id=session.user_id, data=data, file_name=parsed.file_name, mime=mime,
            session_id=session_id, task_id=tid,
            meta={"parsed": parsed_meta, **({"extracted_text": parsed.text[:4000]} if parsed.text else {})},
        )
        await self.mem.conversation.add(role="user", text_en=f"[uploaded a file: {ref.title}]", text_original=None,
                                        lang=session.lang, session_id=session_id, task_id=tid, kind="upload",
                                        meta={"artifact_id": ref.artifact_id, "mime": mime, "size": ref.size, "parsed": parsed_meta})
        self.deps.bus.publish(AgentEvent(type="upload", task_id=tid, session_id=session_id, data={
            "artifact_id": ref.artifact_id, "file_name": ref.title, "mime": mime, "size": ref.size, "parsed": parsed_meta}))
        turn = None
        task = await self.deps.store.get_task(tid) if tid else None
        if task and task.pending_handoff and task.pending_handoff.kind == "upload" \
                and self.deps.browser.has_session(tid) \
                and await self.deps.browser.attach_file(tid, ref.title, mime, data):
            await self.deps.store.audit(tid, "upload_attached", {"artifact_id": ref.artifact_id, "mime": mime})
            turn = await self.rt.handle(Event(task_id=tid, kind="handoff_done",
                                              payload={"attached_upload": ref.artifact_id}))
        return UploadResult(ref, tid, turn, parsed_meta)

    async def close_idle(self, idle_s: float) -> list[str]:
        closed = []
        for sid in await self.mem.sessions.idle(idle_s):
            await self.end(sid)
            closed.append(sid)
        return closed

    async def set_language(self, session_id: str, lang: str) -> str:
        if lang not in ("en", "ta"):
            raise ValueError("lang must be 'en' or 'ta'")
        session = await self.mem.sessions.get(session_id)
        if session is None or not session.open:
            raise KeyError(f"no open session {session_id}")
        await self.mem.sessions.set_lang(session_id, lang)
        await self.deps.store.save_profile(session.user_id, {"lang": lang, "lang_locked": True})
        await self.mem.users.remember(session.user_id, "language", lang, consented=True)
        if session.active_task_id and (task := await self.deps.store.get_task(session.active_task_id)):
            task.lang.user_pref = lang
            task.lang.locked = True
            await self.deps.store.save_task(task)
        return lang


def _about_task(text: str, task) -> bool:
    t = text.lower()
    return bool(task.reference_id and task.reference_id.lower() in t)


def _topic_label(task, t, lang: str) -> str:
    """Short human-readable topic name for resuming a conversation, never raw user monologue."""
    proc_svc = task.procedure.service if getattr(task, "procedure", None) and task.procedure.service else ""
    raw = (task.service or proc_svc or "").strip()
    if raw:
        return raw.replace("_", " ").strip()[:60]
    cand = (t.goal_original if lang == "ta" else t.goal) or t.goal or ""
    if task.goal_en and task.goal_en != task.goal_original:
        cand = task.goal_en
    words = [w for w in cand.strip().split() if w]
    if not words:
        return "your previous request" if lang == "en" else "உங்கள் முந்தைய கோரிக்கை"
    return " ".join(words[:6])[:60]


class TaskWorker:
    def __init__(self, runtime: AgentRuntime, *, poll_s: float = 2.0, sessions: SessionRuntime | None = None,
                 session_idle_s: float = 1800.0):
        self.rt = runtime
        self.store = runtime.deps.store
        self.poll_s = poll_s
        self.sessions = sessions
        self.session_idle_s = session_idle_s
        self.lease_owner = f"worker-{uuid.uuid4().hex[:12]}"  # unique: leases must exclude other workers
        self.lease_s = 60.0

    async def run_once(self) -> int:
        if self.sessions is not None and self.session_idle_s > 0:
            await self.sessions.close_idle(self.session_idle_s)
        ran = 0
        for job in await self.store.claim_due_jobs(self.lease_s, limit=5):
            if not await self.store.acquire_lease(job.task_id, self.lease_owner, self.lease_s):
                continue
            try:
                await self.rt.handle(Event(task_id=job.task_id, kind="timer", payload={"reason": job.reason}),
                                     lease_owner=self.lease_owner)
                await self.store.finish_job(job.id, status="done")
                ran += 1
            except Exception as e:
                log.warning("job %s failed: %s", job.id, e)
                await self.store.finish_job(job.id, status="failed", error=str(e))
            finally:
                await self.store.release_lease(job.task_id, self.lease_owner)
        return ran

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.run_once()
            except Exception:
                log.exception("worker tick failed")
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.poll_s)


@dataclass
class App:
    runtime: AgentRuntime
    sessions: SessionRuntime
    deps: AgentDeps
    browser_manager: BrowserSessionManager | None = None
    session_idle_s: float = 1800.0
    voice: Any = None
    upload_max_bytes: int = 10 * 1024 * 1024
    features: dict[str, bool] = field(default_factory=dict)

    async def close(self) -> None:
        if self.browser_manager is not None:
            await self.browser_manager.close_all()
        await self.deps.store.close()


def build_search(settings: Settings) -> SearchService:
    """Build the live search stack, or an explicitly unavailable one without a Tavily key.

    SearchService owns the provider contract, monthly credit guard, and response cache.  Keeping
    the no-key case as ``None`` lets the agent return its normal actionable configuration error
    instead of silently switching to fixture data.
    """
    key = settings.tavily_key()
    provider = TavilyProvider(key) if key else None
    guard = CreditGuard(settings.data_dir / "search_credits.json", settings.tavily_monthly_credits)
    cache = ResponseCache(settings.llm_state_dir / "search_cache.sqlite", settings.search_cache_ttl_s)
    return SearchService(provider=provider, guard=guard, cache=cache)


async def build_app(settings: Settings, *, store=None, llm: LLMClient | None = None,
                    search: SearchService | None = None, browser=None,
                    clock: Callable[[], float] = time.time) -> App:
    store = store or await open_store(settings.database_url, settings.agent_db_path, clock=clock)
    llm = llm or build_llm(settings)
    search = search or build_search(settings)
    key = load_or_create_key(settings.vault_key.get_secret_value() if settings.vault_key else None, settings.vault_key_file)
    memory = MemoryHub.build(store, key, settings.artifacts_dir)

    manager: BrowserSessionManager | None = None
    if browser is None:
        dev_hosts = [h.strip() for h in (getattr(settings, "agent_dev_hosts", "") or "").split(",") if h.strip()]
        # Force headless=True so no OS taskbar Chromium window opens; browser renders inside the web app.
        manager = BrowserSessionManager(
            headless=True,
            slow_mo_ms=settings.browser_slow_mo_ms,
            dev_hosts=dev_hosts,
            downloads_dir=settings.downloads_dir,
        )
        browser = PlaywrightBrowserService(manager)

    bus = EventBus()
    deps = AgentDeps(store=store, memory=memory, llm=llm, search=search, browser=browser,
                     events=bus, settings=settings)
    rt = AgentRuntime(deps)
    voice = None
    if settings.livekit_ready():
        from ..api import VoiceRooms

        voice = VoiceRooms(server_url=settings.livekit_url, public_url=settings.livekit_public_url,
                           api_key=settings.livekit_api_key,
                           api_secret=settings.livekit_api_secret.get_secret_value())
    return App(rt, SessionRuntime(rt), deps, manager, session_idle_s=settings.session_idle_timeout_s,
               voice=voice, upload_max_bytes=settings.upload_max_mb * 1024 * 1024, features=settings.features())


__all__ = ["App", "OutMessage", "SessionRuntime", "SessionStart", "TaskWorker", "UploadResult", "build_app", "build_search"]
