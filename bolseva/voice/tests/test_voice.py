"""Voice agent tests.

    cd voice && .venv/Scripts/python -m pytest -q          (Windows)
    cd voice && .venv/bin/python -m pytest -q              (Linux/macOS)

Offline tests need no keys. Tests marked `live` call the real Sarvam API and run only when
SARVAM_API_KEY is set to a real key.
"""

from __future__ import annotations

import asyncio
import copy
import os
import sys
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import agent as voice_agent  # noqa: E402
from livekit.agents import FlushSentinel, ModelSettings, llm  # noqa: E402
from workflow import (  # noqa: E402
    BackendBusy, BackendError, BolsevaClient, EventFeed, VoiceState, WorkflowHooks, build_tools,
)

REAL_KEY = os.environ.get("SARVAM_API_KEY", "")
HAS_KEY = bool(REAL_KEY) and not REAL_KEY.startswith("your-")
live = pytest.mark.skipif(not HAS_KEY, reason="set SARVAM_API_KEY in .env to run live Sarvam tests")


@pytest.fixture(autouse=True)
def _sarvam_key(monkeypatch):
    if not HAS_KEY:  # plugins read the key at construction; offline tests never call the API
        monkeypatch.setenv("SARVAM_API_KEY", "offline-test-key")


# --------------------------------------------------------------------------- config


def test_config_and_prompts_are_consistent():
    voice_agent.validate(voice_agent.CONFIG, voice_agent.PROMPTS)
    bad = copy.deepcopy(voice_agent.CONFIG)
    del bad["tts"]["speakers"]["ta-IN"]
    with pytest.raises(ValueError, match="no voice for ta-IN"):
        voice_agent.validate(bad, voice_agent.PROMPTS)
    bad_prompts = copy.deepcopy(voice_agent.PROMPTS)
    del bad_prompts["ack"]["ta-IN"]
    with pytest.raises(ValueError, match="'ack' is missing for ta-IN"):
        voice_agent.validate(voice_agent.CONFIG, bad_prompts)


def test_spoken_prompts_have_no_markdown_or_emoji():
    for key, per_lang in voice_agent.PROMPTS.items():
        if key == "system":
            continue
        for text in per_lang.values():
            assert not any(c in text for c in "*#`_[]") and all(ord(c) < 0x1F000 for c in text), (key, text)


@pytest.mark.parametrize("text,lang", [
    ("வணக்கம், எப்படி இருக்கீங்க?", "ta-IN"),
    ("Hello, how can I help?", "en-IN"),
    ("உங்க bill எவ்வளவு?", "ta-IN"),  # Tamil sentence with an English loanword
    ("123 456", "en-IN"),             # no letters: keep the current language
])
def test_script_language(text, lang):
    assert voice_agent.script_language(text, "en-IN") == lang


@pytest.mark.parametrize("text,lang", [
    ("Tamil la pesu", "ta-IN"), ("please speak English", "en-IN"), ("தமிழ்ல பேசு", "ta-IN"), ("my bill is high", None),
    ("Pension in Tamil Nadu.", None),  # a place name, not a language switch (found in a live call)
    ("I want to apply for old age pension in Tamil Nadu, please speak in Tamil", None),  # too long for a command
    ("speak in tamil please", "ta-IN"),
])
def test_requested_language(text, lang):
    assert voice_agent.requested_language(text) == lang


def test_turn_handling_never_preempts_side_effecting_backend_turns():
    bolseva = voice_agent.turn_handling(voice_agent.CONFIG, "bolseva")
    sarvam = voice_agent.turn_handling(voice_agent.CONFIG, "sarvam")
    assert bolseva["preemptive_generation"]["enabled"] is False
    assert sarvam["preemptive_generation"]["enabled"] is True and sarvam["preemptive_generation"]["preemptive_tts"]
    assert bolseva["interruption"]["enabled"] is True  # barge-in on
    assert bolseva["endpointing"]["max_delay"] >= 1.0   # responsive yet patient


def test_voice_bank_switches_language_and_speaker():
    bank = voice_agent.VoiceBank(voice_agent.CONFIG)
    primary, _ = bank.engines[0]
    speakers = voice_agent.CONFIG["tts"]["speakers"]
    assert bank.lang == "en-IN" and primary._opts.speaker == speakers["en-IN"]
    bank.use("ta-IN")
    assert bank.lang == "ta-IN" and primary._opts.target_language_code == "ta-IN"
    assert primary._opts.speaker == speakers["ta-IN"]
    fallback = voice_agent.CONFIG["tts"]["fallback"]["speakers"]["ta-IN"]
    assert bank.engines[1][0]._opts.speaker == fallback  # fallback voice switched too


def test_models_build_with_fallbacks():
    stt = voice_agent.build_stt(voice_agent.CONFIG, vad=None)
    assert type(stt).__name__ == "FallbackAdapter"
    assert type(voice_agent.build_llm(voice_agent.CONFIG)).__name__ == "FallbackAdapter"


# --------------------------------------------------------------------------- fake BolSeva backend


class FakeBackend:
    """Implements the backend routes the voice layer uses (shapes match backend/app/api/server.py)."""

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.messages: list[str] = []
        self.ended: list[str] = []
        self.busy = False
        self.down = False

    def app(self) -> web.Application:
        a = web.Application()
        a.router.add_get("/api/health", lambda r: web.json_response({"status": "ok", "db": "ok"}))
        a.router.add_post("/api/sessions", self.start)
        a.router.add_post("/api/sessions/{sid}/messages", self.message)
        a.router.add_post("/api/sessions/{sid}/end", self.end)
        a.router.add_get("/api/users/{uid}/tasks", self.tasks)
        a.router.add_get("/ws/sessions/{sid}", self.events)
        return a

    async def events(self, req):
        """The session event feed: one progress event, then a reply made outside any voice turn."""
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.send_json({"type": "progress", "data": {"step": "researching"}})
        await ws.send_json({"type": "reply", "data": {"text": "Approved. Submitting now.", "lang": "en"}})
        await asyncio.sleep(5)
        return ws

    async def start(self, req):
        body = await req.json()
        greet = "வணக்கம்! நான் போல்சேவா." if body["lang"] == "ta" else "Hello! I'm BolSeva."
        return web.json_response({"session_id": "s1", "replies": [
            {"text": greet, "lang": body["lang"], "kind": "say", "choices": []}]})

    async def message(self, req):
        if self.down:
            return web.Response(status=500, text="boom")
        if self.busy:
            return web.Response(status=409, text="busy")
        text = (await req.json())["text"]
        self.messages.append(text)
        await asyncio.sleep(self.delay)
        ta = any("஀" <= c <= "௿" for c in text)
        replies = ([{"text": "சரி, பார்க்கிறேன்.", "lang": "ta"}, {"text": "உங்க பெயர் சொல்லுங்க.", "lang": "ta"}]
                   if ta else [{"text": "Sure, let me check.", "lang": "en"}, {"text": "What is your name?", "lang": "en"}])
        return web.json_response({"task_id": "t1", "status": "waiting_user", "stage": "collect_information",
                                  "handoff": None, "pending_approval": None, "reference_id": None,
                                  "replies": [{**r, "kind": "question", "choices": []} for r in replies]})

    async def end(self, req):
        self.ended.append(req.match_info["sid"])
        return web.json_response({"summary": "asked about pension"})

    async def tasks(self, req):
        return web.json_response([{"goal": "old age pension", "status": "waiting_user", "reference_id": None}])


@pytest.fixture
async def backend():
    fb = FakeBackend()
    runner = web.AppRunner(fb.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    fb.url = f"http://127.0.0.1:{port}"
    yield fb
    await runner.cleanup()


async def test_client_and_hooks_full_call(backend):
    client = BolsevaClient(backend.url, timeout_s=5)
    hooks = WorkflowHooks(client, VoiceState(user_id="u1", lang="ta-IN"))
    assert await client.health()
    greeting = await hooks.on_session_start()
    assert greeting[0].lang == "ta-IN" and hooks.state.session_id == "s1"
    turn = await hooks.on_user_turn("எனக்கு முதியோர் ஓய்வூதியம் வேணும்")
    assert [r.lang for r in turn.replies] == ["ta-IN", "ta-IN"] and turn.task_id == "t1"
    assert hooks.state.task_id == "t1" and hooks.state.turns == 1
    backend.busy = True
    with pytest.raises(BackendBusy):
        await hooks.on_user_turn("hello")
    backend.busy, backend.down = False, True
    with pytest.raises(BackendError):
        await hooks.on_user_turn("hello")
    assert await hooks.on_session_end() == "asked about pension" and backend.ended == ["s1"]


async def test_unreachable_backend_raises_backend_error():
    client = BolsevaClient("http://127.0.0.1:9", timeout_s=2)
    with pytest.raises(BackendError):
        await client.start_session("u1", "en-IN")
    assert not await client.health()
    await client.close()


async def test_tools_delegate_to_backend(backend):
    hooks = WorkflowHooks(BolsevaClient(backend.url, timeout_s=5), VoiceState(user_id="u1", lang="en-IN"))
    tools = {t.info.name: t for t in build_tools(hooks)}
    assert set(tools) >= {"help_with_service", "list_my_tasks", "check_task_status", "approve_action"}
    assert "browser_control" not in tools
    assert await tools["help_with_service"]("I need old age pension") == "Sure, let me check. What is your name?"
    assert "old age pension - waiting_user" in await tools["list_my_tasks"]()
    await hooks.client.close()


async def test_say_stream_and_waiting_on_screen_state(backend):
    """Streaming turns yield incremental replies without waiting, and waiting_on_screen tracks handoffs."""
    import json
    from types import SimpleNamespace

    async def stream_handler(req):
        async def _resp():
            resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
            await resp.prepare(req)
            await resp.write((json.dumps({"type": "reply", "reply": {"text": "First **step** [e1].", "lang": "ta"}}) + "\n").encode())
            await resp.write((json.dumps({
                "type": "done", "task_id": "t9", "status": "waiting_user", "stage": "guided_browser_step",
                "handoff": "otp", "pending_approval": None, "reference_id": None,
                "replies": [{"text": "First **step** [e1].", "lang": "ta"}],
            }) + "\n").encode())
            return resp
        return await _resp()

    app = backend.app()
    app.router.add_post("/api/sessions/{sid}/messages/stream", stream_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    a = _agent(url, "ta-IN")
    a.hooks.state.session_id = "s9"
    try:
        await a.on_user_turn_completed(_ctx("otp"), SimpleNamespace(text_content="otp"))
        assert a.hooks.state.lang == "ta-IN"  # short Latin utterance never flips active Tamil
        out = await _run_node(a, "otp")
        assert a.hooks.state.lang == "ta-IN"
        assert a.hooks.state.waiting_on_screen is True
        assert out[0] == "First step." and isinstance(out[1], FlushSentinel)
    finally:
        await a.hooks.client.close()
        await runner.cleanup()


# --------------------------------------------------------------------------- llm_node bridge


def _agent(backend_url: str, lang: str = "en-IN"):
    hooks = WorkflowHooks(BolsevaClient(backend_url, timeout_s=5), VoiceState(user_id="u1", lang=lang))
    return voice_agent.BolsevaVoiceAgent(hooks=hooks, voices=voice_agent.VoiceBank(voice_agent.CONFIG),
                                         tracker=voice_agent.LatencyTracker(), brain="bolseva")


def _ctx(text: str) -> llm.ChatContext:
    c = llm.ChatContext.empty()
    c.add_message(role="assistant", content="Hello! I'm BolSeva.")
    c.add_message(role="user", content=text)
    return c


async def _run_node(agent, text: str) -> list:
    return [x async for x in agent.llm_node(_ctx(text), [], ModelSettings())]


async def test_llm_node_streams_each_reply_as_its_own_utterance(backend):
    out = await _run_node(_agent(backend.url), "I need old age pension")
    assert out == ["Sure, let me check.", out[1], "What is your name?", out[3]]
    assert isinstance(out[1], FlushSentinel) and isinstance(out[3], FlushSentinel)
    assert backend.messages == ["I need old age pension"]


async def test_llm_node_speaks_a_filler_while_the_backend_works(backend, monkeypatch):
    backend.delay = 0.5
    monkeypatch.setitem(voice_agent.CONFIG["brain"], "filler", True)
    monkeypatch.setitem(voice_agent.CONFIG["brain"], "ack_after_s", 0.1)
    out = await _run_node(_agent(backend.url), "I need old age pension")
    assert out[0] == voice_agent.PROMPTS["ack"]["en-IN"] and isinstance(out[1], FlushSentinel)
    assert "What is your name?" in out


async def test_llm_node_degrades_gracefully(backend):
    backend.busy = True
    assert await _run_node(_agent(backend.url, "ta-IN"), "hello") == [voice_agent.PROMPTS["still_working"]["ta-IN"]]
    backend.busy, backend.down = False, True
    assert await _run_node(_agent(backend.url), "hello") == [voice_agent.PROMPTS["backend_down"]["en-IN"]]


async def test_llm_node_narrates_browser_progress_while_the_backend_works(backend, monkeypatch):
    """Speech and browser work in parallel: progress from the event feed is spoken mid-turn."""
    backend.delay = 0.8
    monkeypatch.setitem(voice_agent.CONFIG["brain"], "narrate", True)
    monkeypatch.setitem(voice_agent.CONFIG["brain"], "narrate_min_gap_s", 0.2)
    a = _agent(backend.url)
    a.feed = EventFeed(a.hooks.client, "s1", phrase=a.phrase, on_reply=lambda t: None)
    loop = asyncio.get_running_loop()
    loop.call_later(0.1, a.feed.handle, {"type": "progress", "data": {"step": "researching"}})
    loop.call_later(0.4, a.feed.handle, {"type": "browser", "data": {"url": "https://tnesevai.tn.gov.in"}})
    loop.call_later(0.5, a.feed.handle, {"type": "browser", "data": {"url": "https://tnesevai.tn.gov.in/x"}})
    out = [x for x in await _run_node(a, "I need old age pension") if isinstance(x, str)]
    p = voice_agent.PROMPTS
    assert out == [p["progress_research"]["en-IN"], p["progress_site"]["en-IN"],  # no filler, no repeats
                   "Sure, let me check.", "What is your name?"]
    assert not a.turn_active and a.feed.progress is None
    await a.hooks.client.close()


async def test_by_default_nothing_is_said_before_the_answer(backend):
    """No 'One moment, let me check' filler and no narration unless switched on: only the real replies."""
    backend.delay = 0.8
    out = [x for x in await _run_node(_agent(backend.url), "I need old age pension") if isinstance(x, str)]
    assert out == ["Sure, let me check.", "What is your name?"]


def test_stt_confidence_is_passed_only_for_spoken_text():
    a = _agent("http://x")
    a.heard = [("I need old age", 0.92), ("pension", 0.55)]
    assert a._confidence_for("I need old age pension") == 0.55  # the weakest part of the turn
    assert a.heard == []
    a.heard = [("something else", 0.9)]
    assert a._confidence_for("typed in the app") is None  # typed text has no STT score
    a.heard = [("hello", 0.0)]
    assert a._confidence_for("hello") is None  # engines that report no score


async def test_event_feed_speaks_replies_from_outside_a_turn_once():
    spoken: list[str] = []
    now = [100.0]
    feed = EventFeed(BolsevaClient("http://x"), "s1", phrase=lambda k: k, on_reply=spoken.append,
                     repeat_window_s=15, clock=lambda: now[0])
    feed.begin_turn()
    feed.handle({"type": "reply", "data": {"text": "What is your name?"}})  # the turn speaks this itself
    feed.end_turn(["What is your name?"])
    feed.handle({"type": "reply", "data": {"text": "What is your name?"}})  # late copy of the turn's reply
    feed.handle({"type": "reply", "data": {"text": "Approved. Submitting now."}})  # tapped on screen
    feed.handle({"type": "progress", "data": {"step": "researching"}})  # no turn: nothing to narrate
    assert spoken == ["Approved. Submitting now."]
    now[0] += 20
    feed.handle({"type": "reply", "data": {"text": "What is your name?"}})  # asked again later: spoken
    assert spoken[-1] == "What is your name?"


async def test_event_feed_follows_the_backend_websocket(backend):
    spoken: list[str] = []
    client = BolsevaClient(backend.url, timeout_s=5)
    feed = EventFeed(client, "s1", phrase=lambda k: k, on_reply=spoken.append)
    feed.start()
    try:
        await asyncio.wait_for(feed.connected.wait(), 5)
        for _ in range(50):
            if spoken:
                break
            await asyncio.sleep(0.05)
        assert spoken == ["Approved. Submitting now."]
    finally:
        await feed.stop()
        await client.close()


async def test_joined_session_is_left_open_for_the_web_app(backend):
    from types import SimpleNamespace

    ctx = SimpleNamespace(room=SimpleNamespace(metadata=""), job=SimpleNamespace(metadata='{"session_id": "s9", "user_id": "web-1", "lang": "ta", '
                                                       '"greeting": ["வணக்கம்"]}'))
    meta = voice_agent._dispatch(ctx)
    assert meta["session_id"] == "s9" and meta["greeting"] == ["வணக்கம்"]
    no_room = SimpleNamespace(metadata="")
    assert voice_agent._dispatch(SimpleNamespace(room=no_room, job=SimpleNamespace(metadata=""))) == {}
    assert voice_agent._dispatch(SimpleNamespace(room=no_room, job=SimpleNamespace(metadata="{bad"))) == {}
    hooks = WorkflowHooks(BolsevaClient(backend.url, timeout_s=5), VoiceState(user_id="?", lang="en-IN"))
    hooks.attach(meta["session_id"], meta["user_id"], meta["lang"])
    assert (hooks.state.session_id, hooks.state.user_id, hooks.state.lang) == ("s9", "web-1", "ta-IN")
    turn = await hooks.on_user_turn("எனக்கு ஓய்வூதியம் வேணும்")
    assert turn.replies and backend.messages == ["எனக்கு ஓய்வூதியம் வேணும்"]
    assert await hooks.on_session_end() == "" and backend.ended == []  # the app ends it, not the call


async def test_tts_node_picks_the_voice_from_the_text(backend, monkeypatch):
    seen = []

    async def fake_default_tts(agent, text, settings):
        async for t in text:
            seen.append((agent.voices.lang, t))
            yield t

    monkeypatch.setattr(voice_agent.Agent.default, "tts_node", fake_default_tts)
    a = _agent(backend.url)

    async def chunks(*parts):
        for p in parts:
            yield p

    [x async for x in a.tts_node(chunks("உங்க ", "பெயர்?"), ModelSettings())]
    [x async for x in a.tts_node(chunks("What is ", "your name?"), ModelSettings())]
    assert seen[0][0] == "ta-IN" and seen[-1][0] == "en-IN"


# --------------------------------------------------------------------------- live Sarvam (optional)


async def _synth(tts, text: str):
    from livekit import rtc

    frames = [a.frame async for a in tts.synthesize(text)]
    return rtc.combine_audio_frames(frames)


@live
@pytest.mark.parametrize("lang,text,expect", [
    ("ta-IN", "வணக்கம், உங்களுக்கு என்ன உதவி வேணும்?", "உதவி"),
    ("en-IN", "Hello, how can I help you today?", "help"),
])
async def test_live_tts_then_stt_round_trip(lang, text, expect):
    from livekit.plugins import sarvam

    async with aiohttp.ClientSession() as http:
        tts = sarvam.TTS(model="bulbul:v3", target_language_code=lang,
                         speaker=voice_agent.CONFIG["tts"]["speakers"][lang], speech_sample_rate=16000,
                         http_session=http)
        audio = await _synth(tts, text)
        assert audio.duration > 0.5
        stt = sarvam.STT(language="unknown", model="saaras:v4", http_session=http)
        ev = await stt.recognize(audio)
        heard = ev.alternatives[0].text
        assert expect.lower() in heard.lower(), heard
        assert (ev.alternatives[0].language or "").startswith(lang.split("-")[0])


@live
async def test_live_llm_replies_short_in_tamil():
    from livekit.plugins import sarvam

    model = sarvam.LLM(model=voice_agent.CONFIG["llm"]["model"], max_tokens=120)
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content=voice_agent.PROMPTS["system"]["instructions"])
    ctx.add_message(role="user", content="வணக்கம், நீங்க யாரு?")
    text = ""
    async with model.chat(chat_ctx=ctx) as stream:
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                text += chunk.delta.content
    assert voice_agent.script_language(text, "en-IN") == "ta-IN", text
    assert "*" not in text and len(text.split()) < 60


def test_latency_tracker_reads_per_turn_metrics():
    from types import SimpleNamespace

    t = voice_agent.LatencyTracker()
    t.on_item(SimpleNamespace(item=SimpleNamespace(role="user", metrics={"transcription_delay": 0.21,
                                                                          "end_of_turn_delay": 0.4})))
    t.on_item(SimpleNamespace(item=SimpleNamespace(role="assistant", metrics={"llm_node_ttft": 0.6,
                                                                               "tts_node_ttfb": 0.25,
                                                                               "e2e_latency": 1.3})))
    t.on_item(SimpleNamespace(item=SimpleNamespace(role="assistant", metrics=None)))
    assert t.e2e == [1.3] and "p50=1.30s" in t.summary()


def test_bolseva_brain_still_gets_an_llm_slot():
    """Regression (live call): without an LLM on the session, LiveKit skips the reply step and the
    overridden llm_node (which talks to the backend) is never called."""
    import inspect

    src = inspect.getsource(voice_agent.entrypoint)
    assert "llm=build_llm(CONFIG)" in src
