"""Bridge between the voice agent and the BolSeva backend (backend/app/api/server.py).

The backend owns the real workflow: research of official sources, cited procedures, the
browser harness, approvals, privacy and session memory. The voice layer only:
  - joins the web app's BolSeva session (dispatch metadata from POST /api/voice/sessions), or
    opens / closes its own session for a bare call (console, phone),
  - forwards each final user transcript (say) and speaks the replies,
  - follows the session's live event feed, so it can narrate browser progress DURING a turn and
    speak replies that happen outside a turn (an approval tapped on screen, an upload),
  - exposes the same backend as LLM tools when brain = sarvam.

Endpoints used (all JSON):
  POST /api/sessions                  {user_id, lang, channel}   -> {session_id, replies}
  POST /api/sessions/{sid}/messages   {text, stt_confidence?}    -> {task_id, status, stage, replies, ...}
  POST /api/sessions/{sid}/end                                    -> {summary}
  GET  /api/users/{uid}/tasks                                     -> [task lines]
  WS   /ws/sessions/{sid}                                          -> agent events (progress, browser, reply...)
  POST /api/tasks/{tid}/approval      {approval_id, approved}
  POST /api/tasks/{tid}/control       {who: user|agent}
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from livekit.agents import function_tool

log = logging.getLogger("bolseva.voice.workflow")

# BolSeva speaks "en"/"ta"; LiveKit/Sarvam use BCP-47 codes.
TO_VOICE = {"en": "en-IN", "ta": "ta-IN"}
TO_BACKEND = {v: k for k, v in TO_VOICE.items()}


class BackendError(Exception):
    """The backend could not be reached or rejected the request."""


class BackendBusy(BackendError):
    """The previous turn of this task is still running (HTTP 409)."""


@dataclass(frozen=True)
class Reply:
    text: str  # what to speak
    lang: str  # BCP-47, e.g. ta-IN
    kind: str = "say"
    choices: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> "Reply":
        return cls(text=d.get("text", ""), lang=TO_VOICE.get(d.get("lang", "en"), "en-IN"),
                   kind=d.get("kind", "say"), choices=tuple(d.get("choices") or ()))


@dataclass(frozen=True)
class Turn:
    replies: list[Reply]
    task_id: str | None = None
    status: str | None = None
    stage: str | None = None
    handoff: str | None = None  # otp / captcha / login ... -> the user acts on screen
    pending_approval: dict[str, Any] | None = None
    reference_id: str | None = None

    @property
    def lang(self) -> str | None:
        return self.replies[-1].lang if self.replies else None


@dataclass
class VoiceState:
    """Per-call state shared by the agent, the hooks and the tools."""

    user_id: str
    lang: str  # current reply language (BCP-47)
    session_id: str | None = None
    task_id: str | None = None
    turns: int = 0
    language_locked: bool = False  # user explicitly asked for a language
    owns_session: bool = True  # False when joined to the web app's session: the app ends it, not the call
    waiting_on_screen: bool = False  # True while user is acting on a handoff/approval on screen
    history: list[str] = field(default_factory=list)


class BolsevaClient:
    def __init__(self, base_url: str, timeout_s: float = 90.0, session: aiohttp.ClientSession | None = None):
        self._base = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout_s, connect=5)
        self._session = session
        self._own = session is None

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
            self._own = True
        return self._session

    async def close(self) -> None:
        if self._own and self._session is not None and not self._session.closed:
            await self._session.close()

    async def _req(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        http = await self._http()
        try:
            async with http.request(method, f"{self._base}{path}", json=body) as r:
                if r.status == 409:
                    raise BackendBusy(await r.text())
                if r.status >= 400:
                    raise BackendError(f"{method} {path} -> {r.status}: {(await r.text())[:200]}")
                return await r.json()
        except BackendError:
            raise
        except (aiohttp.ClientError, TimeoutError) as e:
            raise BackendError(f"{method} {path} failed: {type(e).__name__}") from e

    def events_url(self, session_id: str) -> str:
        base = self._base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        return f"{base}/ws/sessions/{session_id}"

    async def health(self) -> bool:
        try:
            http = await self._http()
            async with http.get(f"{self._base}/api/health", timeout=aiohttp.ClientTimeout(total=3)) as r:
                return r.status == 200
        except (aiohttp.ClientError, TimeoutError):
            return False

    async def start_session(self, user_id: str, lang: str, channel: str = "voice") -> tuple[str, list[Reply]]:
        d = await self._req("POST", "/api/sessions",
                            {"user_id": user_id, "lang": TO_BACKEND.get(lang, "en"), "channel": channel})
        return d["session_id"], [Reply.from_api(x) for x in d.get("replies", [])]

    async def say(self, session_id: str, text: str, stt_confidence: float | None = None) -> Turn:
        body: dict[str, Any] = {"text": text}
        if stt_confidence is not None:
            body["stt_confidence"] = stt_confidence
        d = await self._req("POST", f"/api/sessions/{session_id}/messages", body)
        return Turn(replies=[Reply.from_api(x) for x in d.get("replies", [])], task_id=d.get("task_id"),
                    status=d.get("status"), stage=d.get("stage"), handoff=d.get("handoff"),
                    pending_approval=d.get("pending_approval"), reference_id=d.get("reference_id"))

    async def say_stream(self, session_id: str, text: str,
                         stt_confidence: float | None = None) -> AsyncIterator[tuple[str, Any]]:
        """Stream interim replies from /messages/stream, falling back to REST /messages when 404/405."""
        body: dict[str, Any] = {"text": text}
        if stt_confidence is not None:
            body["stt_confidence"] = stt_confidence
        http = await self._http()
        try:
            async with http.post(f"{self._base}/api/sessions/{session_id}/messages/stream", json=body) as r:
                if r.status in (404, 405):
                    yield ("turn", await self.say(session_id, text, stt_confidence))
                    return
                if r.status == 409:
                    raise BackendBusy(await r.text())
                if r.status >= 400:
                    raise BackendError(f"POST /api/sessions/{session_id}/messages/stream -> {r.status}")
                while line := await r.content.readline():
                    raw = line.decode("utf-8", "ignore").strip()
                    if not raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    etype = ev.get("type")
                    if etype == "reply" and isinstance(ev.get("reply"), dict):
                        yield ("reply", Reply.from_api(ev["reply"]))
                    elif etype == "error":
                        if ev.get("status") == 409:
                            raise BackendBusy(ev.get("error", "busy"))
                        raise BackendError(ev.get("error", "backend error"))
                    elif etype == "done":
                        yield ("turn", Turn(
                            replies=[Reply.from_api(x) for x in ev.get("replies", [])],
                            task_id=ev.get("task_id"),
                            status=ev.get("status"),
                            stage=ev.get("stage"),
                            handoff=ev.get("handoff"),
                            pending_approval=ev.get("pending_approval"),
                            reference_id=ev.get("reference_id"),
                        ))
                        return
        except BackendError:
            raise
        except (aiohttp.ClientError, TimeoutError) as e:
            raise BackendError(f"POST /api/sessions/{session_id}/messages/stream failed: {type(e).__name__}") from e

    async def post_trace(self, session_id: str, kind: str, text: str, **extra: Any) -> None:
        """Fire-and-forget voice STT/TTS trace to optional backend /api/trace/voice."""
        try:
            http = await self._http()
            payload = {"session_id": session_id, "kind": kind, "text": text, **extra}
            async with http.post(f"{self._base}/api/trace/voice", json=payload,
                                 timeout=aiohttp.ClientTimeout(total=1.0)):
                pass
        except Exception:  # noqa: BLE001 - optional endpoint
            pass

    async def end_session(self, session_id: str) -> str:
        return (await self._req("POST", f"/api/sessions/{session_id}/end")).get("summary", "")

    async def list_tasks(self, user_id: str) -> list[dict[str, Any]]:
        return await self._req("GET", f"/api/users/{user_id}/tasks")

    async def approve(self, task_id: str, approval_id: str, approved: bool) -> list[Reply]:
        d = await self._req("POST", f"/api/tasks/{task_id}/approval",
                            {"approval_id": approval_id, "approved": approved})
        return [Reply.from_api(x) for x in d.get("replies", [])]

    async def set_control(self, task_id: str, who: str) -> list[Reply]:
        d = await self._req("POST", f"/api/tasks/{task_id}/control", {"who": who})
        return [Reply.from_api(x) for x in d.get("replies", [])]


# --------------------------------------------------------------------------- lifecycle hooks


class WorkflowHooks:
    """Called by the voice agent at each point of the call. All backend I/O goes through here."""

    def __init__(self, client: BolsevaClient, state: VoiceState):
        self.client = client
        self.state = state

    def attach(self, session_id: str, user_id: str, lang: str) -> None:
        """Join an existing session (the web app's). The app owns its lifetime."""
        self.state.session_id, self.state.user_id = session_id, user_id
        self.state.lang = TO_VOICE.get(lang, lang if lang in TO_BACKEND else self.state.lang)
        self.state.owns_session = False
        log.info("joined bolseva session %s for user %s", session_id, user_id)

    async def on_session_start(self) -> list[Reply]:
        """Open (or resume) the user's BolSeva session. Returns what to say first."""
        self.state.session_id, replies = await self.client.start_session(self.state.user_id, self.state.lang)
        log.info("bolseva session %s for user %s", self.state.session_id, self.state.user_id)
        return replies

    async def on_user_turn(self, text: str, stt_confidence: float | None = None) -> Turn:
        """Forward one final transcript; the backend decides, the voice layer speaks."""
        if self.state.session_id is None:
            await self.on_session_start()
        turn = await self.client.say(self.state.session_id, text, stt_confidence)
        self._apply_turn(turn)
        return turn

    async def on_user_turn_stream(self, text: str,
                                  stt_confidence: float | None = None) -> AsyncIterator[tuple[str, Any]]:
        """Stream incremental replies for low-latency TTS, yielding ('reply', Reply) then ('turn', Turn)."""
        if self.state.session_id is None:
            await self.on_session_start()
        async for kind, item in self.client.say_stream(self.state.session_id, text, stt_confidence):
            if kind == "turn":
                self._apply_turn(item)
            yield (kind, item)

    def _apply_turn(self, turn: Turn) -> None:
        self.state.turns += 1
        self.state.task_id = turn.task_id or self.state.task_id
        self.state.waiting_on_screen = bool(turn.handoff or turn.pending_approval)
        if turn.lang and not self.state.language_locked:
            self.state.lang = turn.lang

    async def on_language_change(self, lang: str, explicit: bool) -> None:
        self.state.lang = lang
        self.state.language_locked = self.state.language_locked or explicit

    async def on_session_end(self) -> str:
        if self.state.session_id is None or not self.state.owns_session:
            await self.client.close()
            return ""
        try:
            return await self.client.end_session(self.state.session_id)
        except BackendError as e:
            log.warning("could not close bolseva session: %s", e)
            return ""
        finally:
            await self.client.close()


# --------------------------------------------------------------------------- live event feed


class EventFeed:
    """Follows /ws/sessions/{sid} for the whole call (reconnecting) and routes each event:

    - during a turn: progress-worthy events become short spoken lines (`progress` queue);
    - outside a turn: `reply` events are handed to `on_reply` (approval tapped on screen, upload
      finished a browser step, a background follow-up), except replies just spoken by the turn.
    """

    def __init__(self, client: BolsevaClient, session_id: str, *, phrase: Callable[[str], str],
                 on_reply: Callable[[str], None], repeat_window_s: float = 15.0,
                 clock: Callable[[], float] | None = None,
                 on_screen_state: Callable[[bool], None] | None = None):
        self.client, self.session_id = client, session_id
        self.phrase, self.on_reply = phrase, on_reply
        self.repeat_window_s = repeat_window_s
        self.clock = clock or (lambda: asyncio.get_running_loop().time())
        self.on_screen_state = on_screen_state
        self.progress: asyncio.Queue[str] | None = None
        self._said: set[str] = set()  # progress lines already queued this turn
        self._recent: dict[str, float] = {}  # reply text -> when it was spoken by a turn
        self._task: asyncio.Task | None = None
        self.connected = asyncio.Event()

    # -- turn bracketing ----------------------------------------------------------------------

    def begin_turn(self) -> asyncio.Queue[str]:
        self.progress = asyncio.Queue()
        self._said = set()
        return self.progress

    def end_turn(self, spoken_replies: list[str]) -> None:
        self.progress = None
        now = self.clock()
        self._recent = {t: at for t, at in self._recent.items() if now - at < self.repeat_window_s}
        for t in spoken_replies:
            norm = " ".join(t.lower().split())
            if norm:
                self._recent[norm] = now

    # -- event routing ------------------------------------------------------------------------

    def handle(self, ev: dict[str, Any]) -> None:
        kind, data = ev.get("type"), ev.get("data") or {}
        if self.on_screen_state is not None:
            if kind == "handoff" or (kind == "approval" and data.get("state") == "requested"):
                self.on_screen_state(True)
            elif kind in ("checkpoint", "status") and data.get("status") in ("done", "running"):
                self.on_screen_state(False)
        if self.progress is not None:
            key = None
            if kind == "progress" and data.get("step") == "researching":
                key = "progress_research"
            elif kind == "browser" and data.get("url"):
                key = "progress_site"
            elif kind == "progress" and data.get("step") == "browser" and data.get("tool") in ("write", "touch"):
                key = "progress_form"
            if key and key not in self._said:
                self._said.add(key)
                self.progress.put_nowait(self.phrase(key))
            return
        if kind == "reply" and (text := (data.get("text") or "").strip()):
            norm = " ".join(text.lower().split())
            at = self._recent.get(norm)
            if at is not None and self.clock() - at < self.repeat_window_s:
                return
            self._recent[norm] = self.clock()
            self.on_reply(text)

    # -- connection -----------------------------------------------------------------------------

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _run(self) -> None:
        backoff = 0.5
        while True:
            try:
                http = await self.client._http()
                async with http.ws_connect(self.client.events_url(self.session_id), heartbeat=20) as ws:
                    self.connected.set()
                    backoff = 0.5
                    async for msg in ws:
                        if msg.type.name == "TEXT":
                            with contextlib.suppress(ValueError):
                                self.handle(json.loads(msg.data))
                        elif msg.type.name in ("CLOSED", "ERROR"):
                            break
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - the feed is best effort; turns still work without it
                log.debug("event feed dropped: %s", e)
            self.connected.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 8.0)


# --------------------------------------------------------------------------- LLM tools (brain = sarvam)


def build_tools(hooks: WorkflowHooks) -> list:
    """Function tools that let Sarvam's LLM hand real work to the BolSeva backend."""

    @function_tool
    async def help_with_service(request: str) -> str:
        """Hand any real government-service task to BolSeva: applying for a scheme, complaints,
        certificates, bookings, payments, document updates, or what documents are needed.

        Args:
            request: What the user wants, in their own words.
        """
        try:
            turn = await hooks.on_user_turn(request)
        except BackendBusy:
            return "The previous request is still being processed. Ask the user to wait a moment."
        except BackendError:
            return "The BolSeva service is unreachable. Apologise and ask the user to try later."
        return " ".join(r.text for r in turn.replies) or "No answer yet."

    @function_tool
    async def list_my_tasks() -> str:
        """List the user's saved tasks and their status (Mere Kaam)."""
        try:
            tasks = await hooks.client.list_tasks(hooks.state.user_id)
        except BackendError:
            return "Task list is unavailable right now."
        if not tasks:
            return "The user has no saved tasks."
        return "; ".join(f"{t.get('goal', '')[:60]} - {t.get('status')}"
                         + (f" (reference {t['reference_id']})" if t.get("reference_id") else "") for t in tasks[:5])

    @function_tool
    async def check_task_status(reference: str) -> str:
        """Check the latest status of an existing request by its reference number or description.

        Args:
            reference: The reference number or a short description of the request.
        """
        try:
            turn = await hooks.on_user_turn(f"What is the status of {reference}?")
        except BackendError:
            return "Status check is unavailable right now."
        return " ".join(r.text for r in turn.replies)

    @function_tool
    async def approve_action(task_id: str, approval_id: str, approved: bool) -> str:
        """Approve or reject a pending confirmation on the live browser portal (e.g. final form submission).

        Args:
            task_id: The ID of the active task.
            approval_id: The ID of the pending approval.
            approved: True to approve and proceed with submission, False to cancel.
        """
        try:
            replies = await hooks.client.approve(task_id, approval_id, approved)
            return " ".join(r.text for r in replies) or ("Action approved and submitted." if approved else "Action cancelled.")
        except BackendError as e:
            return f"Failed to submit approval: {e}"

    return [help_with_service, list_my_tasks, check_task_status, approve_action]
