"""End-to-end over real WebRTC against the running stack (docker compose up -d).

- test_agent_joins_and_publishes_audio: one call; the agent joins, publishes audio, and speaks.
- test_rooms_are_reliable: repeated and concurrent calls; every room gets an agent and audio.
- test_full_voice_workflow (in test_conversation_e2e.py): spoken request -> backend -> spoken reply.
Skipped automatically when the LiveKit server is not reachable.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass

import aiohttp
import numpy as np
import pytest
from livekit import api, rtc

URL = os.environ.get("LIVEKIT_TEST_URL", "ws://127.0.0.1:7880")
KEY = os.environ.get("LIVEKIT_API_KEY", "devkey")
SECRET = os.environ.get("LIVEKIT_API_SECRET", "")
HAS_SARVAM = not os.environ.get("SARVAM_API_KEY", "your-").startswith("your-")


async def server_up() -> bool:
    try:
        async with aiohttp.ClientSession() as s, s.get(URL.replace("ws", "http", 1),
                                                       timeout=aiohttp.ClientTimeout(total=2)) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


AGENT_NAME = "bolseva-voice"  # voice/config.yaml livekit.agent_name


def token(room: str, identity: str, metadata: str = "") -> str:
    """A caller token that also dispatches the voice agent into the room (as the backend does)."""
    return (api.AccessToken(KEY, SECRET).with_identity(identity)
            .with_grants(api.VideoGrants(room_join=True, room=room))
            .with_room_config(api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=AGENT_NAME,
                                                                                  metadata=metadata)]))
            .to_jwt())


@dataclass
class CallResult:
    room: str
    connect_s: float
    agent_join_s: float | None = None
    agent_audio_s: float | None = None
    first_voice_s: float | None = None


class Caller:
    """A scripted WebRTC participant: publishes a mic track, records the agent's audio."""

    def __init__(self, room_name: str, identity: str, sample_rate: int = 16000):
        self.room_name, self.identity, self.sample_rate = room_name, identity, sample_rate
        self.room = rtc.Room()
        self.source = rtc.AudioSource(sample_rate, 1)
        self.agent_joined = asyncio.Event()
        self.agent_audio = asyncio.Event()
        self.first_voice = asyncio.Event()
        self.t0 = 0.0
        self.times: dict[str, float] = {}
        self.chunks: list[tuple[float, np.ndarray]] = []  # (arrival time, int16 mono @ sample_rate)
        self._tasks: list[asyncio.Task] = []
        self._pending: np.ndarray | None = None
        self._pos = 0
        self._done = asyncio.Event()

        @self.room.on("participant_connected")
        def _joined(p: rtc.RemoteParticipant):
            if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT and not self.agent_joined.is_set():
                self.times["agent_join"] = time.perf_counter() - self.t0
                self.agent_joined.set()

        @self.room.on("track_subscribed")
        def _track(track: rtc.Track, pub, p: rtc.RemoteParticipant):
            if track.kind == rtc.TrackKind.KIND_AUDIO and p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
                self.times["agent_audio"] = time.perf_counter() - self.t0
                self.agent_audio.set()
                self._tasks.append(asyncio.ensure_future(self._record(track)))

    async def _record(self, track: rtc.Track) -> None:
        async for ev in rtc.AudioStream(track, sample_rate=self.sample_rate, num_channels=1):
            data = np.frombuffer(ev.frame.data, dtype=np.int16).copy()
            now = time.perf_counter() - self.t0
            self.chunks.append((now, data))
            if np.abs(data).mean() > 150 and not self.first_voice.is_set():
                self.times["first_voice"] = now
                self.first_voice.set()

    async def connect(self, url: str | None = None, jwt: str | None = None) -> float:
        """Join with our own dispatching token, or with a ticket from the backend (url + jwt)."""
        self.t0 = time.perf_counter()
        await self.room.connect(url or URL, jwt or token(self.room_name, self.identity))
        # The backend creates the room with the agent dispatched, so the agent is often already
        # there before we join; participant_connected only fires for later arrivals.
        for p in self.room.remote_participants.values():
            if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT and not self.agent_joined.is_set():
                self.times["agent_join"] = time.perf_counter() - self.t0
                self.agent_joined.set()
        await self.room.local_participant.publish_track(
            rtc.LocalAudioTrack.create_audio_track("mic", self.source),
            rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
        self._tasks.append(asyncio.ensure_future(self._mic()))
        return time.perf_counter() - self.t0

    async def _mic(self) -> None:
        """One continuous mic stream, like a real microphone: queued speech, otherwise silence."""
        step = self.sample_rate // 100  # 10 ms frames
        silence = np.zeros(step, dtype=np.int16)
        while True:
            if self._pending is not None and self._pos < len(self._pending):
                chunk = self._pending[self._pos:self._pos + step]
                self._pos += step
                if len(chunk) < step:
                    chunk = np.pad(chunk, (0, step - len(chunk)))
                if self._pos >= len(self._pending):
                    self._done.set()
            else:
                chunk = silence
            await self.source.capture_frame(rtc.AudioFrame(chunk.tobytes(), self.sample_rate, 1, step))

    async def speak(self, pcm: np.ndarray, tail_silence_s: float = 1.5) -> None:
        """Say `pcm` (int16 mono) in real time, followed by silence so VAD ends the turn."""
        self._done = asyncio.Event()
        self._pending = np.concatenate([pcm, np.zeros(int(self.sample_rate * tail_silence_s), dtype=np.int16)])
        self._pos = 0
        await self._done.wait()

    def audio_between(self, start: float, end: float) -> np.ndarray:
        parts = [d for t, d in self.chunks if start <= t <= end]
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)

    def voiced_after(self, start: float, quiet_s: float = 1.2) -> tuple[float, float] | None:
        """First stretch of agent speech after `start` that ends with `quiet_s` of silence."""
        on = None
        last_loud = None
        for t, d in self.chunks:
            if t < start:
                continue
            loud = np.abs(d).mean() > 150
            if loud:
                on = on if on is not None else t
                last_loud = t
            elif on is not None and last_loud is not None and t - last_loud >= quiet_s:
                return on, last_loud
        return None

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        await self.room.disconnect()


async def one_call(expect_voice: bool) -> CallResult:
    c = Caller(f"e2e-{uuid.uuid4().hex[:8]}", f"e2e-caller-{uuid.uuid4().hex[:6]}")
    res = CallResult(room=c.room_name, connect_s=await c.connect())
    try:
        await asyncio.wait_for(c.agent_joined.wait(), 20)
        await asyncio.wait_for(c.agent_audio.wait(), 20)
        if expect_voice:
            await asyncio.wait_for(c.first_voice.wait(), 25)
    finally:
        res.agent_join_s = c.times.get("agent_join")
        res.agent_audio_s = c.times.get("agent_audio")
        res.first_voice_s = c.times.get("first_voice")
        await c.close()
    return res


def _report(results: list[CallResult]) -> None:
    for r in results:
        print(f"  {r.room}: connect={r.connect_s:.2f}s agent_join={r.agent_join_s or -1:.2f}s "
              f"agent_audio={r.agent_audio_s or -1:.2f}s first_voice={r.first_voice_s or -1:.2f}s")


async def test_agent_joins_and_publishes_audio():
    if not SECRET or not await server_up():
        pytest.skip("LiveKit server not running (docker compose up -d)")
    r = await one_call(expect_voice=HAS_SARVAM)
    _report([r])
    assert r.agent_join_s is not None and r.agent_audio_s is not None


async def test_rooms_are_reliable():
    if not SECRET or not await server_up():
        pytest.skip("LiveKit server not running (docker compose up -d)")
    sequential = [await one_call(expect_voice=HAS_SARVAM) for _ in range(5)]
    concurrent = await asyncio.gather(*(one_call(expect_voice=HAS_SARVAM) for _ in range(3)))
    print("\nsequential:")
    _report(sequential)
    print("concurrent:")
    _report(list(concurrent))
    for r in [*sequential, *concurrent]:
        assert r.agent_join_s is not None and r.agent_audio_s is not None, r
        if HAS_SARVAM:
            assert r.first_voice_s is not None, r
