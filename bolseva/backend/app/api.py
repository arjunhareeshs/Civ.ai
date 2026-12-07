"""Voice rooms (LiveKit) + HTTP/WebSocket API for BolSeva."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from livekit import api as lk_api
from pydantic import BaseModel

from .agent.loop import TaskBusy
from .agent.session import App, TaskWorker
from .agent.state import AgentEvent
from .live_view import LiveHub

log = logging.getLogger("bolseva.api")

STATIC = Path(__file__).parent / "static"
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
AGENT_NAME = "bolseva-voice"


@dataclass(frozen=True)
class VoiceTicket:
    url: str
    token: str
    room: str
    identity: str


class VoiceRooms:
    def __init__(self, *, server_url: str, public_url: str, api_key: str, api_secret: str,
                 agent_name: str = AGENT_NAME, token_ttl_s: int = 3600):
        self._http_url = server_url.replace("ws://", "http://", 1).replace("wss://", "https://", 1)
        self.public_url = public_url
        self._key, self._secret = api_key, api_secret
        self.agent_name = agent_name
        self.token_ttl_s = token_ttl_s

    async def open(self, *, session_id: str, user_id: str, lang: str, greeting: list[str]) -> VoiceTicket:
        room = f"bolseva-{session_id}"
        meta = json.dumps({"session_id": session_id, "user_id": user_id, "lang": lang, "greeting": greeting},
                          ensure_ascii=False)
        async with lk_api.LiveKitAPI(self._http_url, self._key, self._secret) as lk:
            existing = await lk.room.list_rooms(lk_api.ListRoomsRequest(names=[room]))
            if existing.rooms:
                dispatches = await lk.agent_dispatch.list_dispatch(room_name=room)
                if not any(d.agent_name == self.agent_name for d in dispatches):
                    await lk.agent_dispatch.create_dispatch(lk_api.CreateAgentDispatchRequest(
                        agent_name=self.agent_name, room=room, metadata=meta))
            else:
                await lk.room.create_room(lk_api.CreateRoomRequest(
                    name=room, empty_timeout=120, departure_timeout=20, max_participants=4, metadata=meta,
                    agents=[lk_api.RoomAgentDispatch(agent_name=self.agent_name, metadata=meta)]))
        identity = f"user-{user_id}"
        token = (lk_api.AccessToken(self._key, self._secret)
                 .with_identity(identity).with_name(user_id).with_ttl(timedelta(seconds=self.token_ttl_s))
                 .with_grants(lk_api.VideoGrants(room_join=True, room=room, can_publish=True, can_subscribe=True,
                                                 can_publish_data=True,
                                                 can_publish_sources=["microphone"])))
        log.info("voice room %s ready for user %s", room, user_id)
        return VoiceTicket(self.public_url, token.to_jwt(), room, identity)

    async def close(self, room: str) -> None:
        async with lk_api.LiveKitAPI(self._http_url, self._key, self._secret) as lk:
            try:
                await lk.room.delete_room(lk_api.DeleteRoomRequest(room=room))
            except lk_api.TwirpError as e:
                if e.code != "not_found":
                    raise


class StartIn(BaseModel):
    user_id: str
    lang: str | None = None
    channel: str = "app"
    resume: bool = True


class MessageIn(BaseModel):
    text: str
    stt_confidence: float | None = None


class ApprovalIn(BaseModel):
    approval_id: str
    approved: bool


class ControlIn(BaseModel):
    who: str


class VoiceIn(BaseModel):
    user_id: str
    lang: str | None = None
    session_id: str | None = None


class LangIn(BaseModel):
    lang: str


MISSING = {
    "ai": "AI key not set: add GEMINI_API_KEY (or SARVAM_API_KEY) to .env and restart.",
    "search": "Search key not set: add TAVILY_API_KEY to .env for live research of official sources.",
    "voice": "Voice key not set: add SARVAM_API_KEY to .env and restart to talk to BolSeva.",
}


def show_open_page(task, browser) -> bool:
    if not task or not task.observation or not task.observation.url:
        return False
    if task.current_question and task.current_question.purpose == "resume":
        return False
    return browser.has_session(task.task_id)


def sniff_mime(data: bytes) -> str | None:
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _replies(rs) -> list[dict]:
    return [r.model_dump() for r in rs]


def create_api(app_obj: App, *, run_worker: bool = True, owns_app: bool = False) -> FastAPI:
    live = LiveHub(app_obj.browser_manager)
    worker = TaskWorker(app_obj.runtime, poll_s=1.0, sessions=app_obj.sessions,
                        session_idle_s=app_obj.session_idle_s)
    stop = asyncio.Event()

    @contextlib.asynccontextmanager
    async def lifespan(_):
        bg = asyncio.create_task(worker.run_forever(stop)) if run_worker else None
        try:
            yield
        finally:
            stop.set()
            if bg:
                await bg
            await live.shutdown()
            if owns_app:
                await app_obj.close()

    api = FastAPI(title="BolSeva", lifespan=lifespan)
    api.state.app = app_obj
    api.state.live = live
    sessions, store, memory = app_obj.sessions, app_obj.deps.store, app_obj.deps.memory
    features = app_obj.features or {"ai": True, "search": True, "voice": True}

    if (FRONTEND_DIST / "assets").exists():
        api.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="assets")

    @api.get("/")
    async def index():
        if (FRONTEND_DIST / "index.html").exists():
            return FileResponse(FRONTEND_DIST / "index.html")
        return FileResponse(STATIC / "live.html")

    @api.get("/api/health")
    async def health():
        db_ok = await store.ping()
        body = {"status": "ok" if db_ok else "degraded", "db": "ok" if db_ok else "down",
                "database": store.dialect, "schema": store.database.schema_version,
                "features": features, "missing": [MISSING[k] for k, ok in features.items() if not ok]}
        return body if db_ok else JSONResponse(body, status_code=503)

    @api.get("/api/sessions/{sid}")
    async def session_overview(sid: str):
        conv = await memory.sessions.overview(sid)
        if conv is None:
            raise HTTPException(404, "no such session")
        conv.pop("artifacts_dir", None)
        return {**conv, "artifacts": await memory.artifacts.list(session_id=sid)}

    @api.get("/api/users/{uid}")
    async def user(uid: str):
        u = await store.get_user(uid)
        if u is None:
            raise HTTPException(404, "no such user")
        return u

    @api.post("/api/sessions/{sid}/uploads")
    async def upload(sid: str, file: UploadFile = File(...)):
        data = await file.read(app_obj.upload_max_bytes + 1)
        if len(data) > app_obj.upload_max_bytes:
            raise HTTPException(413, f"file is larger than {app_obj.upload_max_bytes // (1024 * 1024)} MB")
        if not data:
            raise HTTPException(400, "empty file")
        mime = sniff_mime(data)
        if mime is None:
            raise HTTPException(415, "only photos (JPEG, PNG, WebP) and PDF files are accepted")
        try:
            r = await sessions.add_upload(sid, data=data, file_name=file.filename or "document", mime=mime)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        except TaskBusy as e:
            raise HTTPException(409, "the agent is still working on this task") from e
        a = r.artifact
        out = {"artifact_id": a.artifact_id, "file_name": a.title, "mime": a.mime, "size": a.size,
               "task_id": r.task_id, "attached_to_page": r.turn is not None, "replies": []}
        if r.turn is not None:
            out.update(status=r.turn.task.status.value, replies=_replies(r.turn.extra + r.turn.replies))
        return out

    @api.get("/api/users/{uid}/uploads")
    async def uploads(uid: str):
        return await memory.artifacts.list(user_id=uid, source="user")

    @api.delete("/api/uploads/{aid}")
    async def delete_upload(aid: str, user_id: str):
        row = await store.get_artifact(aid)
        if row is None or row.get("source") != "user" or row["user_id"] != user_id:
            raise HTTPException(404, "no such upload")
        await memory.artifacts.delete(aid)
        return {"deleted": aid}

    @api.post("/api/voice/sessions")
    async def voice_session(body: VoiceIn):
        if app_obj.voice is None or not features["voice"]:
            raise HTTPException(503, MISSING["voice"])
        s = await memory.sessions.get(body.session_id) if body.session_id else None
        greeting: list[str] = []
        replies: list[dict] = []
        if s is None or not s.open:
            st = await sessions.start(body.user_id, "voice", body.lang)
            s, replies = st.session, _replies(st.replies)
            greeting = [r.text for r in st.replies]
        elif s.user_id != body.user_id:
            raise HTTPException(403, "that conversation belongs to another user")
        else:
            msgs = await memory.conversation.for_session(s.session_id, limit=20)
            if not any(m["role"] == "user" for m in msgs):
                greeting = [m["text_original"] or m["text_en"] for m in msgs if m["role"] == "agent"][-1:]
        try:
            ticket = await app_obj.voice.open(session_id=s.session_id, user_id=s.user_id, lang=s.lang,
                                              greeting=greeting)
        except Exception as e:
            raise HTTPException(503, f"voice server unavailable: {type(e).__name__}") from e
        await memory.sessions.set_voice_room(s.session_id, ticket.room)
        return {"session_id": s.session_id, "url": ticket.url, "token": ticket.token, "room": ticket.room,
                "identity": ticket.identity, "replies": replies}

    @api.post("/api/voice/sessions/{sid}/end")
    async def voice_end(sid: str):
        s = await memory.sessions.get(sid)
        if s is None:
            raise HTTPException(404, "no such session")
        if s.voice_room and app_obj.voice is not None:
            with contextlib.suppress(Exception):
                await app_obj.voice.close(s.voice_room)
        await memory.sessions.set_voice_room(sid, None)
        return {"session_id": sid, "voice": "closed"}

    @api.get("/api/users/{uid}/sessions")
    async def user_sessions(uid: str, limit: int = 50):
        rows = await memory.sessions.history(uid, min(max(limit, 1), 200))
        for r in rows:
            r.pop("artifacts_dir", None)
        return rows

    @api.post("/api/sessions")
    async def start(body: StartIn):
        s = await sessions.start(body.user_id, body.channel, body.lang, resume=body.resume)
        return {"session_id": s.session.session_id, "resume_task_id": s.resume_task_id,
                "replies": _replies(s.replies)}

    @api.post("/api/sessions/{sid}/messages")
    async def message(sid: str, body: MessageIn):
        if not features["ai"]:
            raise HTTPException(503, MISSING["ai"])
        payload = {"stt_confidence": body.stt_confidence} if body.stt_confidence is not None else {}
        try:
            r = await sessions.say(sid, body.text, **payload)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        except TaskBusy as e:
            raise HTTPException(409, "the agent is still working on this task") from e
        t = r.task
        b_snap = (
            {"task_id": t.task_id, "url": t.observation.url, "title": t.observation.title}
            if show_open_page(t, app_obj.deps.browser) else None
        )
        return {"task_id": t.task_id, "status": t.status.value, "stage": t.stage.value,
                "control": t.control, "reference_id": t.reference_id,
                "pending_approval": t.pending_approval.model_dump(mode="json") if t.pending_approval else None,
                "handoff": t.pending_handoff.kind if t.pending_handoff else None,
                "browser": b_snap,
                "replies": _replies(r.extra + r.replies)}

    @api.post("/api/sessions/{sid}/messages/stream")
    async def message_stream(sid: str, body: MessageIn):
        if not features["ai"]:
            raise HTTPException(503, MISSING["ai"])
        sess = await memory.sessions.get(sid)
        if sess is None or not sess.open:
            raise HTTPException(404, f"no open session {sid}")
        payload = {"stt_confidence": body.stt_confidence} if body.stt_confidence is not None else {}

        async def _ndjson():
            with app_obj.deps.bus.subscribe(f"session:{sid}") as q:
                run = asyncio.create_task(sessions.say(sid, body.text, **payload))
                sent_texts: set[str] = set()
                try:
                    while not run.done():
                        get_ev = asyncio.create_task(q.get())
                        done, _ = await asyncio.wait({run, get_ev}, return_when=asyncio.FIRST_COMPLETED)
                        if get_ev in done:
                            ev = get_ev.result()
                            if ev.type == "reply" and (ev.data or {}).get("text"):
                                sent_texts.add(ev.data["text"])
                                yield json.dumps({"type": "reply", "reply": ev.data}, ensure_ascii=False) + "\n"
                            elif ev.type in ("progress", "browser", "checkpoint", "handoff", "approval"):
                                yield json.dumps({"type": ev.type, "data": ev.data}, ensure_ascii=False) + "\n"
                        else:
                            get_ev.cancel()
                    while not q.empty():
                        ev = q.get_nowait()
                        if ev.type == "reply" and (ev.data or {}).get("text") and ev.data["text"] not in sent_texts:
                            sent_texts.add(ev.data["text"])
                            yield json.dumps({"type": "reply", "reply": ev.data}, ensure_ascii=False) + "\n"
                    r = await run
                    t = r.task
                    b_snap = (
                        {"task_id": t.task_id, "url": t.observation.url, "title": t.observation.title}
                        if show_open_page(t, app_obj.deps.browser) else None
                    )
                    done_payload = {
                        "type": "done",
                        "task_id": t.task_id,
                        "status": t.status.value,
                        "stage": t.stage.value,
                        "control": t.control,
                        "reference_id": t.reference_id,
                        "pending_approval": t.pending_approval.model_dump(mode="json") if t.pending_approval else None,
                        "handoff": t.pending_handoff.kind if t.pending_handoff else None,
                        "browser": b_snap,
                        "replies": _replies(r.extra + r.replies),
                    }
                    yield json.dumps(done_payload, ensure_ascii=False) + "\n"
                except TaskBusy:
                    yield json.dumps({"type": "error", "status": 409, "error": "the agent is still working on this task"}) + "\n"
                except KeyError as e:
                    yield json.dumps({"type": "error", "status": 404, "error": str(e)}) + "\n"
                except Exception as e:  # noqa: BLE001
                    yield json.dumps({"type": "error", "status": 500, "error": str(e)}) + "\n"

        return StreamingResponse(_ndjson(), media_type="application/x-ndjson")

    @api.get("/api/sessions/{sid}/messages")
    async def transcript(sid: str):
        return await memory.conversation.for_session(sid)

    @api.post("/api/sessions/{sid}/end")
    async def end(sid: str):
        return {"summary": await sessions.end(sid)}

    @api.post("/api/sessions/{sid}/language")
    async def set_language(sid: str, body: LangIn):
        try:
            lang = await sessions.set_language(sid, body.lang)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        return {"session_id": sid, "lang": lang}

    @api.get("/api/users/{uid}/tasks")
    async def tasks(uid: str):
        return [t.__dict__ for t in await memory.tasks.all(uid)]

    @api.get("/api/tasks/{tid}")
    async def task(tid: str):
        t = await store.get_task(tid)
        if t is None:
            raise HTTPException(404, "no such task")
        return {"task_id": t.task_id, "status": t.status.value, "stage": t.stage.value, "goal": t.goal_en,
                "service": t.service, "reference_id": t.reference_id, "control": t.control,
                "procedure": t.procedure.model_dump(mode="json") if t.procedure else None,
                "form": [f.model_dump() for f in t.observation.fields] if t.observation else [],
                "artifacts": await memory.artifacts.list(task_id=tid)}

    @api.post("/api/tasks/{tid}/approval")
    async def approval(tid: str, body: ApprovalIn):
        try:
            r = await sessions.approve(tid, body.approval_id, body.approved)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        except TaskBusy as e:
            raise HTTPException(409, "the agent is still working on this task") from e
        return {"status": r.task.status.value, "replies": _replies(r.replies)}

    @api.post("/api/tasks/{tid}/control")
    async def control(tid: str, body: ControlIn):
        try:
            if body.who == "user":
                await sessions.take_control(tid)
                return {"control": "user", "replies": []}
            if body.who == "agent":
                r = await sessions.return_control(tid)
                return {"control": r.task.control, "status": r.task.status.value, "replies": _replies(r.replies)}
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        except TaskBusy as e:
            raise HTTPException(409, "the agent is still working on this task") from e
        raise HTTPException(400, "who must be user or agent")

    @api.get("/api/artifacts/{aid}")
    async def artifact(aid: str):
        try:
            row, data = await memory.artifacts.get(aid)
        except KeyError as e:
            raise HTTPException(404, "no such artifact") from e
        headers = {"Cache-Control": "private, no-store"}
        if row.get("file_name"):
            safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in row["file_name"])[:100]
            headers["Content-Disposition"] = f'inline; filename="{safe}"'
        return Response(content=data, media_type=row["mime"], headers=headers)

    @api.websocket("/ws/sessions/{sid}")
    async def session_events(ws: WebSocket, sid: str):
        await ws.accept()
        s = await memory.sessions.get(sid)
        t = await store.get_task(s.active_task_id) if s and s.active_task_id else None
        if show_open_page(t, app_obj.deps.browser):
            snap = AgentEvent(type="browser", task_id=t.task_id, session_id=sid,
                              data={"url": t.observation.url, "title": t.observation.title, "flags": t.observation.flags})
            await ws.send_json(snap.model_dump())
            if t.pending_handoff:
                await ws.send_json(AgentEvent(type="handoff", task_id=t.task_id, session_id=sid,
                                              data={"state": "requested", "kind": t.pending_handoff.kind}).model_dump())
        with app_obj.deps.bus.subscribe(f"session:{sid}") as q:
            try:
                while True:
                    ev = await q.get()
                    await ws.send_json(ev.model_dump())
            except WebSocketDisconnect:
                return

    @api.websocket("/ws/tasks/{tid}/live")
    async def live_view(ws: WebSocket, tid: str):
        await ws.accept()
        if not live.available:
            await ws.send_json({"error": "live view needs the real browser"})
            await ws.close()
            return
        if not app_obj.deps.browser.has_session(tid):
            await ws.send_json({"error": "This page is no longer open. Ask BolSeva to open the website again."})
            await ws.close()
            return
        view = await live.view(tid)
        await ws.send_json({"type": "control", "control": view.control})
        await view.refresh_frame()

        async def pump_frames():
            async with view.subscribe() as q:
                while True:
                    await ws.send_bytes(await q.get())

        sender = asyncio.create_task(pump_frames())
        try:
            while True:
                ev = await ws.receive_json()
                try:
                    await ws.send_json(await view.user_input(ev) or {"ack": ev.get("type")})
                except (PermissionError, ValueError, KeyError) as e:
                    await ws.send_json({"error": str(e), "control": view.control})
        except WebSocketDisconnect:
            pass
        finally:
            sender.cancel()

    # Optional removable top-layer trace plugin (delete observability/ & this block to disable).
    try:
        from .observability.trace_layer import mount_trace_layer

        mount_trace_layer(api, store=store, bus=app_obj.deps.bus)
    except ImportError:
        pass

    return api
