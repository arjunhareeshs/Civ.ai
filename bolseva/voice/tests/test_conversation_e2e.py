"""Full workflow, by voice, over real WebRTC (uses Sarvam + the backend's Gemini/Tavily credits):

  caller speaks (Sarvam TTS audio) -> LiveKit -> agent (VAD, Sarvam STT) -> BolSeva backend
  (research, procedure, questions) -> agent (Sarvam TTS) -> LiveKit -> caller -> Sarvam STT check

Needs: LiveKit server, a voice agent worker, the backend at BOLSEVA_API_URL, a real SARVAM_API_KEY.
Run explicitly:  python -m pytest tests/test_conversation_e2e.py -s
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import aiohttp
import numpy as np
import pytest
from livekit import rtc
from livekit.plugins import sarvam

from test_webrtc_e2e import HAS_SARVAM, SECRET, Caller, server_up

BACKEND = os.environ.get("BOLSEVA_API_URL", "http://127.0.0.1:8000")
RATE = 16000


async def backend_up() -> bool:
    try:
        async with aiohttp.ClientSession() as s, s.get(f"{BACKEND.rstrip('/')}/api/health",
                                                       timeout=aiohttp.ClientTimeout(total=3)) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


async def synth(http, text: str, lang: str) -> np.ndarray:
    tts = sarvam.TTS(model="bulbul:v3", target_language_code=lang, speaker="kavitha" if lang == "ta-IN" else "priya",
                     speech_sample_rate=RATE, http_session=http)
    frames = [a.frame async for a in tts.synthesize(text)]
    f = rtc.combine_audio_frames(frames)
    return np.frombuffer(f.data, dtype=np.int16).copy()


async def transcribe(http, pcm: np.ndarray) -> tuple[str, str]:
    pcm = pcm[: RATE * 28]  # REST STT accepts up to ~30 s
    frame = rtc.AudioFrame(pcm.tobytes(), RATE, 1, len(pcm))
    ev = await sarvam.STT(language="unknown", model="saaras:v4", http_session=http).recognize(frame)
    alt = ev.alternatives[0]
    return alt.text, str(alt.language or "")


async def agent_reply(c: Caller, since: float, timeout_s: float = 90, settle_s: float = 6) -> np.ndarray:
    """Everything the agent says after `since`, until it has been quiet for `settle_s`."""
    deadline = time.perf_counter() - c.t0 + timeout_s
    heard_at = None
    while time.perf_counter() - c.t0 < deadline:
        await asyncio.sleep(0.5)
        loud = [t for t, d in c.chunks if t >= since and np.abs(d).mean() > 150]
        if loud:
            heard_at = loud[-1]
            if time.perf_counter() - c.t0 - heard_at >= settle_s:
                break
    assert heard_at is not None, "the agent never answered"
    return c.audio_between(since, heard_at + 0.3)


@pytest.mark.skipif(not HAS_SARVAM, reason="needs a real SARVAM_API_KEY")
async def test_full_voice_workflow():
    if not SECRET or not await server_up() or not await backend_up():
        pytest.skip("needs LiveKit, a voice worker and the BolSeva backend running")
    identity = f"voice-e2e-{uuid.uuid4().hex[:6]}"
    c = Caller(f"call-{uuid.uuid4().hex[:8]}", identity, sample_rate=RATE)
    async with aiohttp.ClientSession() as http:
        request_en = await synth(http, "I want to apply for old age pension in Tamil Nadu. How do I do it?", "en-IN")
        request_ta = await synth(http, "தமிழ்ல பேசுங்க. எனக்கு என்ன டாக்குமெண்ட்ஸ் வேணும்?", "ta-IN")
        await c.connect()
        try:
            await asyncio.wait_for(c.agent_joined.wait(), 20)

            # 1. Greeting from the backend session.
            greet = await agent_reply(c, 0.0, timeout_s=30, settle_s=2.5)
            greet_text, greet_lang = await transcribe(http, greet)
            print(f"\n[greeting] ({greet_lang}) {greet_text}")
            assert greet_text.strip()

            # 2. Spoken English request -> research -> spoken answer.
            t_req = time.perf_counter() - c.t0
            await c.speak(request_en, tail_silence_s=1.5)
            spoken_end = time.perf_counter() - c.t0
            # The first reply may be the filler ("One moment...") while research runs; wait for the answer.
            reply = await agent_reply(c, spoken_end - 0.5, timeout_s=120, settle_s=15)
            first = c.voiced_after(spoken_end - 0.5)
            text, lang = await transcribe(http, reply)
            print(f"[turn 1] request {spoken_end - t_req:.1f}s; first agent audio +{(first[0] - spoken_end) if first else -1:.2f}s "
                  f"after end of speech; reply ({lang}): {text}")
            assert text.strip() and len(text.split()) > 6, "only the filler was heard, not the answer"

            async with http.get(f"{os_backend()}/api/users/{identity}/tasks") as r:
                tasks = await r.json()
            print(f"[backend] tasks for {identity}: {[(t['goal'][:50], t['status'], t['service']) for t in tasks]}")
            assert tasks and "pension" in (tasks[0]["goal"] + str(tasks[0]["service"])).lower()

            # 3. Tamil turn: the user asks to switch; the answer must come back in Tamil.
            await c.speak(request_ta, tail_silence_s=1.5)
            spoken_end = time.perf_counter() - c.t0
            reply = await agent_reply(c, spoken_end - 0.5)
            text, lang = await transcribe(http, reply)
            print(f"[turn 2] reply ({lang}): {text}")
            assert lang.startswith("ta"), (lang, text)
        finally:
            await c.close()


def os_backend() -> str:
    return BACKEND.rstrip("/")
