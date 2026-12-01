"""HTTP + WebSocket API for the app and the live view.

    GET  /api/health                                                    -> {status, db, schema}
    POST /api/sessions                      {user_id, lang?, channel?}  -> greeting / resume
    GET  /api/sessions/{sid}                                            -> conversation: status, counts, artifacts
    POST /api/sessions/{sid}/messages       {text, stt_confidence?}     -> replies
    GET  /api/sessions/{sid}/messages                                   -> transcript
    POST /api/sessions/{sid}/end                                        -> summary (folder archived)
    POST /api/sessions/{sid}/uploads        multipart file (image / PDF)  -> stored; fills an upload step
    POST /api/voice/sessions                {user_id, lang?, session_id?} -> LiveKit room + join token
    POST /api/voice/sessions/{sid}/end                                  -> close the voice room
    GET  /api/users/{uid}                                               -> user record
    GET  /api/users/{uid}/sessions                                      -> conversation history
    GET  /api/users/{uid}/uploads                                       -> the user's uploaded files
    DELETE /api/uploads/{aid}               ?user_id=                   -> remove an upload
    GET  /api/users/{uid}/tasks                                         -> Mere Kaam
    GET  /api/tasks/{tid}                                               -> status, procedure, artifacts
    POST /api/tasks/{tid}/approval          {approval_id, approved}
    POST /api/tasks/{tid}/control           {who: user|agent}           -> take / return the browser
    GET  /api/artifacts/{aid}                                           -> file (decrypted)
    WS   /ws/sessions/{sid}                 agent events (replies, progress, form card, approvals...)
    WS   /ws/tasks/{tid}/live               JPEG frames out; user input in (only while user has control)
    GET  /                                  minimal live page

No authentication yet (Phase 6): bind to 127.0.0.1 only.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..agent.factory import App
from ..agent.events import AgentEvent
from ..agent.runtime import TaskBusy
from ..tools.browser.live import LiveHub
from ..workers.task_worker import TaskWorker

STATIC = Path(__file__).parent / "static"
FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"


class StartIn(BaseModel):
    user_id: str
    lang: str | None = None
    channel: str = "app"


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
    session_id: str | None = None  # join this conversation (the web app's current session)


MISSING = {
    "ai": "AI key not set: add GEMINI_API_KEY (or SARVAM_API_KEY) to .env and restart.",
    "search": "Search key not set: add TAVILY_API_KEY to .env for live research of official sources.",
    "voice": "Voice key not set: add SARVAM_API_KEY to .env and restart to talk to BolSeva.",
}


def sniff_mime(data: bytes) -> str | None:
    """Accept only what the agent can use: photos/scans and PDFs, decided by content, not name."""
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
    """`owns_app`: close the app (browser, database connection) when the server shuts down."""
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
        conv.pop("artifacts_dir", None)  # filesystem layout stays server-side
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
            if not any(m["role"] == "user" for m in msgs):  # greeted on screen, never spoken yet
                greeting = [m["text_original"] or m["text_en"] for m in msgs if m["role"] == "agent"][-1:]
        try:
            ticket = await app_obj.voice.open(session_id=s.session_id, user_id=s.user_id, lang=s.lang,
                                              greeting=greeting)
        except Exception as e:  # noqa: BLE001 - LiveKit down or misconfigured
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
        s = await sessions.start(body.user_id, body.channel, body.lang)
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
        return {"task_id": t.task_id, "status": t.status.value, "stage": t.stage.value,
                "control": t.control, "reference_id": t.reference_id,
                "pending_approval": t.pending_approval.model_dump(mode="json") if t.pending_approval else None,
                "handoff": t.pending_handoff.kind if t.pending_handoff else None,
                "replies": _replies(r.extra + r.replies)}

    @api.get("/api/sessions/{sid}/messages")
    async def transcript(sid: str):
        return await memory.conversation.for_session(sid)

    @api.post("/api/sessions/{sid}/end")
    async def end(sid: str):
        return {"summary": await sessions.end(sid)}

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
        r = await sessions.approve(tid, body.approval_id, body.approved)
        return {"status": r.task.status.value, "replies": _replies(r.replies)}

    @api.post("/api/tasks/{tid}/control")
    async def control(tid: str, body: ControlIn):
        if body.who == "user":
            await sessions.take_control(tid)
            return {"control": "user", "replies": []}
        if body.who == "agent":
            r = await sessions.return_control(tid)
            return {"control": r.task.control, "status": r.task.status.value, "replies": _replies(r.replies)}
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
        # Snapshot first: after a reload or a resumed task the app must still show the open page.
        s = await memory.sessions.get(sid)
        t = await store.get_task(s.active_task_id) if s and s.active_task_id else None
        if t and t.observation and t.observation.url:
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
        view = await live.view(tid)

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

    return api
