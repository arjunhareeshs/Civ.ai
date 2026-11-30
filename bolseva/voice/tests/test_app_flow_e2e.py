"""The web app's full flow, end to end, exactly as the frontend drives it (real services):

  POST /api/sessions                      the app opens a conversation (greeting on screen)
  POST /api/voice/sessions {session_id}   backend creates the LiveKit room, dispatches the agent
  caller joins with the returned token    (Sarvam-synthesised speech as the "microphone")
  agent speaks the greeting -> caller speaks a request -> backend (Gemini + research)
     -> agent narrates progress and speaks the answer (Sarvam STT check on what we heard)
  the voice turn lands in the SAME conversation (messages API), a Tamil turn is answered in Tamil
  POST /api/sessions/{sid}/uploads        a PDF goes into the user's folder, linked to the session
  POST /api/voice/sessions/{sid}/end      the room is closed

Needs: LiveKit, the voice agent (python agent.py dev), the backend, a real SARVAM_API_KEY.
Run:   python -m pytest tests/test_app_flow_e2e.py -s
"""

from __future__ import annotations

import asyncio
import time
import uuid

import aiohttp
import pytest

from test_conversation_e2e import BACKEND, agent_reply, backend_up, synth, transcribe
from test_webrtc_e2e import HAS_SARVAM, SECRET, Caller, server_up

B = BACKEND.rstrip("/")
PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"


@pytest.mark.skipif(not HAS_SARVAM, reason="needs a real SARVAM_API_KEY")
async def test_web_app_flow_voice_joins_the_conversation():
    if not SECRET or not await server_up() or not await backend_up():
        pytest.skip("needs LiveKit, the voice agent and the BolSeva backend running")
    user = f"web-e2e-{uuid.uuid4().hex[:6]}"
    async with aiohttp.ClientSession() as http:
        # 1. The app opens the conversation.
        async with http.post(B + "/api/sessions", json={"user_id": user, "lang": "en", "channel": "app"}) as r:
            start = await r.json()
        sid = start["session_id"]
        # 2. Mic button: the backend creates the room and dispatches the agent into it.
        t0 = time.perf_counter()
        async with http.post(B + "/api/voice/sessions", json={"user_id": user, "lang": "en", "session_id": sid}) as r:
            assert r.status == 200, await r.text()
            ticket = await r.json()
        ticket_s = time.perf_counter() - t0
        assert ticket["session_id"] == sid and ticket["room"] == f"bolseva-{sid}"

        request_en = await synth(http, "I want to apply for old age pension in Tamil Nadu. How do I do it?", "en-IN")
        request_ta = await synth(http, "தமிழ்ல பேசுங்க. எனக்கு என்ன டாக்குமெண்ட்ஸ் வேணும்?", "ta-IN")

        c = Caller(ticket["room"], ticket["identity"])
        connect_s = await c.connect(ticket["url"], ticket["token"])
        try:
            await asyncio.wait_for(c.agent_joined.wait(), 20)
            greet = await agent_reply(c, 0.0, timeout_s=30, settle_s=2.5)
            greet_text, _ = await transcribe(http, greet)
            print(f"\n[ticket] {ticket_s:.2f}s  [connect] {connect_s:.2f}s  [agent joined] {c.times['agent_join']:.2f}s"
                  f"  [first audio] {c.times.get('first_voice', -1):.2f}s")
            print(f"[greeting heard] {greet_text}")
            assert greet_text.strip()

            # 3. A spoken request: narration while the backend works, then the answer.
            await c.speak(request_en, tail_silence_s=1.5)
            spoken_end = time.perf_counter() - c.t0
            reply = await agent_reply(c, spoken_end - 0.5, timeout_s=120, settle_s=15)
            first = c.voiced_after(spoken_end - 0.5)
            text, lang = await transcribe(http, reply)
            print(f"[turn 1] first agent audio +{(first[0] - spoken_end) if first else -1:.2f}s; heard ({lang}): {text}")
            assert len(text.split()) > 6

            # 4. The voice turn is part of the web app's conversation (one session, one transcript).
            async with http.get(B + f"/api/sessions/{sid}/messages") as r:
                msgs = await r.json()
            users = [m["text_en"] for m in msgs if m["role"] == "user"]
            print(f"[conversation {sid[:8]}] user turns: {users}")
            assert any("pension" in u.lower() for u in users)

            # 5. Tamil.
            await c.speak(request_ta, tail_silence_s=1.5)
            spoken_end = time.perf_counter() - c.t0
            reply = await agent_reply(c, spoken_end - 0.5, timeout_s=120)
            text, lang = await transcribe(http, reply)
            print(f"[turn 2] heard ({lang}): {text}")
            assert lang.startswith("ta"), (lang, text)

            # 6. Upload from the paper-clip button: stored in the user's folder, linked to this session.
            form = aiohttp.FormData()
            form.add_field("file", PDF, filename="income-proof.pdf", content_type="application/pdf")
            async with http.post(B + f"/api/sessions/{sid}/uploads", data=form) as r:
                assert r.status == 200, await r.text()
                up = await r.json()
            async with http.get(B + f"/api/users/{user}/uploads") as r:
                listed = await r.json()
            assert [u["artifact_id"] for u in listed] == [up["artifact_id"]] and listed[0]["session_id"] == sid
            print(f"[upload] {up['file_name']} -> {up['artifact_id'][:8]} (task {str(up['task_id'])[:8]})")
        finally:
            await c.close()
        async with http.post(B + f"/api/voice/sessions/{sid}/end") as r:
            assert (await r.json())["voice"] == "closed"
