"""SessionRuntime: the complete user session around the task runtime.

  start   -> greet, or offer to resume the user's latest open task
  say     -> route the utterance to the active task (or a new one); follow task switches
  approve / take_control / return_control -> UI actions for live mode
  end     -> save a session summary; make sure open tasks have a reminder
"""

from __future__ import annotations

from dataclasses import dataclass

from ..memory.artifacts import ArtifactRef
from ..memory.session_memory import Session
from ..memory.task_memory import OPEN
from .runtime import AgentRuntime, TurnResult
from .state import Event, OutMessage, Question, Reply, Status
from .templates import render


@dataclass
class SessionStart:
    session: Session
    replies: list[Reply]
    resume_task_id: str | None = None


@dataclass
class UploadResult:
    artifact: ArtifactRef
    task_id: str | None
    turn: TurnResult | None  # set when the upload completed an upload step in the browser


class SessionRuntime:
    def __init__(self, runtime: AgentRuntime):
        self.rt = runtime
        self.deps = runtime.deps
        self.mem = runtime.deps.memory

    async def start(self, user_id: str, channel: str = "app", lang: str | None = None) -> SessionStart:
        users = await self.mem.users.all(user_id)
        lang = lang or users.get("language") or "en"
        session = await self.mem.sessions.start(user_id, channel, lang)
        open_tasks = await self.mem.tasks.open(user_id)
        if open_tasks:
            t = open_tasks[0]
            await self.mem.sessions.set_active(session.session_id, t.task_id)
            task = await self.deps.store.get_task(t.task_id)
            task.session_id = session.session_id
            task.current_question = Question(kind="yes_no", purpose="resume", text_en="Shall we continue?")
            await self.deps.store.save_task(task)
            goal = t.goal_original if lang == "ta" else t.goal
            text = render("resume", lang, goal=goal[:80])
            reply = Reply(text=text, text_en=render("resume", "en", goal=t.goal[:80]), lang=lang, kind="question",
                          template="resume", choices=["Yes", "No"])
            await self.mem.conversation.add(role="agent", text_en=reply.text_en, text_original=text, lang=lang,
                                            session_id=session.session_id, task_id=t.task_id, kind="question")
            return SessionStart(await self.mem.sessions.get(session.session_id), [reply], t.task_id)
        reply = Reply(text=render("greeting", lang), text_en=render("greeting", "en"), lang=lang, kind="say",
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
        r2.extra = r.replies + r2.extra  # what the previous task said ("I've saved the earlier task")
        return r2

    async def approve(self, task_id: str, approval_id: str, approved: bool) -> TurnResult:
        return await self.rt.handle(Event(task_id=task_id, kind="approval",
                                          payload={"approved": approved, "approval_id": approval_id}))

    async def take_control(self, task_id: str) -> None:
        """User grabs the browser in live mode (e.g. to type an OTP)."""
        await self.deps.browser.set_control(task_id, "user")
        task = await self.deps.store.get_task(task_id)
        if task:
            task.control = "user"
            await self.deps.store.save_task(task)
            self.deps.emit("handoff", task, state="taken", kind="takeover")

    async def return_control(self, task_id: str) -> TurnResult:
        """User hands the browser back; the agent checks the page changed and continues."""
        task = await self.deps.store.get_task(task_id)
        if task and task.pending_handoff is None:  # a voluntary takeover, not a requested handoff
            from .state import Handoff

            obs = await self.deps.browser.observe(task_id) if self.deps.browser.has_session(task_id) else None
            task.pending_handoff = Handoff(kind="takeover", page_hash="")
            task.observation = obs or task.observation
            await self.deps.store.save_task(task)
        return await self.rt.handle(Event(task_id=task_id, kind="handoff_done"))

    async def end(self, session_id: str) -> str:
        """Complete the sitting: save a summary, archive its artifact folder (with the transcript),
        purge secrets of finished tasks, and make sure every open task has a reminder so nothing
        is silently dropped. Calling it again is a no-op."""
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
                await self.deps.store.schedule_job(t.task_id, self.deps.clock() + self.deps.config.reminder_delay_s,
                                                   "reminder")
        return summary

    async def add_upload(self, session_id: str, *, data: bytes, file_name: str, mime: str) -> UploadResult:
        """The user attached a file (bill photo, certificate PDF) in this conversation.

        Stored encrypted in the user's folder and linked to the user, session and active task. If
        the task is waiting at an upload step (upload handoff), the file is put into the page's
        file input and the agent continues; otherwise it stays available for when it is needed."""
        session = await self.mem.sessions.get(session_id)
        if session is None or not session.open:
            raise KeyError(f"no open session {session_id}")
        tid = session.active_task_id
        ref = await self.mem.artifacts.put_upload(user_id=session.user_id, data=data, file_name=file_name, mime=mime,
                                                  session_id=session_id, task_id=tid)
        await self.mem.conversation.add(role="user", text_en=f"[uploaded a file: {ref.title}]", text_original=None,
                                        lang=session.lang, session_id=session_id, task_id=tid, kind="upload",
                                        meta={"artifact_id": ref.artifact_id, "mime": mime, "size": ref.size})
        from .events import AgentEvent

        self.deps.bus.publish(AgentEvent(type="upload", task_id=tid, session_id=session_id, data={
            "artifact_id": ref.artifact_id, "file_name": ref.title, "mime": mime, "size": ref.size}))
        turn = None
        task = await self.deps.store.get_task(tid) if tid else None
        if task and task.pending_handoff and task.pending_handoff.kind == "upload" \
                and self.deps.browser.has_session(tid) \
                and await self.deps.browser.attach_file(tid, ref.title, mime, data):
            await self.deps.store.audit(tid, "upload_attached", {"artifact_id": ref.artifact_id, "mime": mime})
            turn = await self.rt.handle(Event(task_id=tid, kind="handoff_done",
                                              payload={"attached_upload": ref.artifact_id}))
        return UploadResult(ref, tid, turn)

    async def close_idle(self, idle_s: float) -> list[str]:
        """Complete sittings that just stopped (tab closed, call dropped) after `idle_s` quiet."""
        closed = []
        for sid in await self.mem.sessions.idle(idle_s):
            await self.end(sid)
            closed.append(sid)
        return closed


def _about_task(text: str, task) -> bool:
    """A finished task stays active only for follow-up questions about it (e.g. its reference)."""
    t = text.lower()
    return bool(task.reference_id and task.reference_id.lower() in t)


__all__ = ["OutMessage", "SessionRuntime", "SessionStart"]
