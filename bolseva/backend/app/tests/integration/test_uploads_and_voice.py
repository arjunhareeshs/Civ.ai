"""Uploads (user folder, database link, upload step in the browser) and voice-room tickets, over HTTP."""

from __future__ import annotations

import httpx

from app.agent.factory import App
from app.agent.state import Handoff, Status
from app.api.server import create_api
from app.api.voice_rooms import VoiceTicket

from ..agent.fakes import make_env

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64 + b"bill-photo"
PDF = b"%PDF-1.7\n" + b"certificate-of-income" * 4


class FakeVoiceRooms:
    def __init__(self):
        self.opened: list[dict] = []
        self.closed: list[str] = []

    async def open(self, *, session_id, user_id, lang, greeting):
        self.opened.append({"session_id": session_id, "user_id": user_id, "lang": lang, "greeting": greeting})
        return VoiceTicket("ws://lk.test", f"jwt-{session_id}", f"bolseva-{session_id}", f"user-{user_id}")

    async def close(self, room):
        self.closed.append(room)


async def test_uploads_are_stored_in_the_user_folder_linked_and_fill_an_upload_step(tmp_path):
    env = await make_env(tmp_path)
    app = App(env.runtime, env.sessions, env.deps, None, voice=FakeVoiceRooms(), upload_max_bytes=4096)
    api = create_api(app, run_worker=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as c:
        sid = (await c.post("/api/sessions", json={"user_id": "u1"})).json()["session_id"]
        r = (await c.post(f"/api/sessions/{sid}/messages", json={"text": "I need an income certificate appointment"}))
        tid = r.json()["task_id"]

        # Rejected: wrong type (decided by content, not by name), too big, empty.
        bad = await c.post(f"/api/sessions/{sid}/uploads", files={"file": ("bill.pdf", b"MZ\x90 not a pdf", "application/pdf")})
        assert bad.status_code == 415
        big = await c.post(f"/api/sessions/{sid}/uploads", files={"file": ("big.png", PNG + b"x" * 5000, "image/png")})
        assert big.status_code == 413

        # Stored: encrypted, in uploads/ of the user's folder, linked to user + session + task.
        up = (await c.post(f"/api/sessions/{sid}/uploads",
                           files={"file": ("aadhaar 2345 6789 0124.png", PNG, "image/png")})).json()
        assert up["mime"] == "image/png" and up["task_id"] == tid and not up["attached_to_page"]
        assert "2345 6789 0124" not in up["file_name"]  # an ID number in a file name is masked
        on_disk = tmp_path / "artifacts" / "u1" / "uploads" / up["artifact_id"]
        assert on_disk.exists() and b"bill-photo" not in on_disk.read_bytes()
        listed = (await c.get("/api/users/u1/uploads")).json()
        assert [(u["artifact_id"], u["source"], u["session_id"], u["task_id"]) for u in listed] == \
            [(up["artifact_id"], "user", sid, tid)]
        got = await c.get(f"/api/artifacts/{up['artifact_id']}")
        assert got.content == PNG and got.headers["content-type"] == "image/png"
        transcript = (await c.get(f"/api/sessions/{sid}/messages")).json()
        assert any(m["kind"] == "upload" and m["meta"]["artifact_id"] == up["artifact_id"] for m in transcript)
        assert (await c.get("/api/users/u1")).json()["user_id"] == "u1"

        # The task waits at an upload step in the browser: the next upload fills it and the agent continues.
        task = await env.store.get_task(tid)
        task.pending_handoff = Handoff(kind="upload", page_hash="before")
        task.status = Status.WAITING_USER
        task.control = "user"
        await env.store.save_task(task)
        env.browser.tab(tid)
        attached: list[tuple] = []

        async def attach(task_id, name, mime, data):
            attached.append((task_id, mime, data))
            return True

        env.browser.attach_file = attach
        done = (await c.post(f"/api/sessions/{sid}/uploads", files={"file": ("certificate.pdf", PDF, "application/pdf")})).json()
        assert done["attached_to_page"] and attached == [(tid, "application/pdf", PDF)]
        assert any(rep["template"] == "handoff_resumed" for rep in done["replies"])
        assert (await env.store.get_task(tid)).pending_handoff is None

        # Removing an upload deletes the file and the row; only its owner can.
        assert (await c.delete(f"/api/uploads/{up['artifact_id']}", params={"user_id": "someone-else"})).status_code == 404
        assert (await c.delete(f"/api/uploads/{up['artifact_id']}", params={"user_id": "u1"})).status_code == 200
        assert not on_disk.exists() and len((await c.get("/api/users/u1/uploads")).json()) == 1
    await env.close()


async def test_voice_session_joins_the_current_conversation(tmp_path):
    env = await make_env(tmp_path)
    voice = FakeVoiceRooms()
    api = create_api(App(env.runtime, env.sessions, env.deps, None, voice=voice), run_worker=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as c:
        sid = (await c.post("/api/sessions", json={"user_id": "u1", "lang": "ta"})).json()["session_id"]
        t = (await c.post("/api/voice/sessions", json={"user_id": "u1", "session_id": sid})).json()
        assert t["session_id"] == sid and t["room"] == f"bolseva-{sid}" and t["token"] and t["url"]
        # Greeted on screen but never spoken: the agent says it when the call opens (in Tamil).
        assert voice.opened[-1]["greeting"] and voice.opened[-1]["lang"] == "ta"
        assert (await c.get(f"/api/sessions/{sid}")).status_code == 200
        assert (await env.store.get_session(sid))["voice_room"] == f"bolseva-{sid}"
        # Someone else cannot join this conversation.
        assert (await c.post("/api/voice/sessions", json={"user_id": "u2", "session_id": sid})).status_code == 403
        # No session given: a new voice conversation starts with its own greeting.
        fresh = (await c.post("/api/voice/sessions", json={"user_id": "u3", "lang": "en"})).json()
        assert fresh["session_id"] != sid and fresh["replies"]
        assert (await c.post(f"/api/voice/sessions/{sid}/end")).json()["voice"] == "closed"
        assert voice.closed == [f"bolseva-{sid}"] and (await env.store.get_session(sid))["voice_room"] is None
    await env.close()
