"""BolSeva real-time voice agent: LiveKit WebRTC + Silero VAD + Sarvam STT / LLM / TTS.

    python agent.py download-files   # fetch model files (done at Docker build time)
    python agent.py console          # talk to it from this machine's mic/speaker
    python agent.py dev              # join a LiveKit server (LIVEKIT_URL) with hot reload
    python agent.py start            # production worker

Pipeline per turn:  mic -> WebRTC -> Silero VAD (speech start/end) -> Sarvam STT (auto language)
                      -> brain (BolSeva backend: Gemini agent + browser) -> streamed text
                      -> Sarvam TTS (voice chosen per reply language) -> WebRTC -> speaker
While the backend works, the agent narrates progress from the session's event feed (research,
site opened, form filling), so speech and browser actions run in parallel; the web app shows the
browser live at the same time. Barge-in: user speech interrupts TTS immediately.

Dispatch: the backend creates a room per web-app session and dispatches this agent by name with
{session_id, user_id, lang, greeting} as job metadata (POST /api/voice/sessions).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from collections.abc import AsyncIterable
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from livekit import agents, rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    FlushSentinel,
    JobContext,
    JobProcess,
    ModelSettings,
    llm,
    room_io,
)
from livekit.agents import stt as lk_stt
from livekit.agents import tts as lk_tts
from livekit.agents.worker import ServerEnvOption
from livekit.plugins import sarvam, silero

from workflow import (BackendBusy, BackendError, BolsevaClient, EventFeed, VoiceState, WorkflowHooks,
                      build_tools)

HERE = Path(__file__).resolve().parent
load_dotenv(HERE.parent.parent / ".env")  # repo root (next to docker-compose.yml)
load_dotenv(HERE.parent / ".env")
load_dotenv(HERE / ".env")

log = logging.getLogger("bolseva.voice")


# --------------------------------------------------------------------------- configuration


def load_yaml(name: str) -> dict[str, Any]:
    with open(HERE / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def validate(config: dict[str, Any], prompts: dict[str, Any]) -> None:
    """Fail at startup, not mid-call: every language needs a voice and every spoken prompt."""
    langs = config["languages"]["supported"]
    if config["languages"]["default"] not in langs:
        raise ValueError("languages.default must be one of languages.supported")
    if config["brain"]["mode"] not in ("bolseva", "sarvam"):
        raise ValueError("brain.mode must be bolseva or sarvam")
    for lang in langs:
        if lang not in config["tts"]["speakers"]:
            raise ValueError(f"tts.speakers has no voice for {lang}")
        if config["tts"]["fallback"]["enabled"] and lang not in config["tts"]["fallback"]["speakers"]:
            raise ValueError(f"tts.fallback.speakers has no voice for {lang}")
        for key in ("greeting", "voice_ready", "ack", "progress_research", "progress_site", "progress_form",
                    "still_working", "listening", "error", "backend_down", "goodbye"):
            if not prompts.get(key, {}).get(lang):
                raise ValueError(f"prompts.yaml: '{key}' is missing for {lang}")


CONFIG = load_yaml("config.yaml")
PROMPTS = load_yaml("prompts.yaml")
validate(CONFIG, PROMPTS)


# --------------------------------------------------------------------------- language


_TAMIL = re.compile(r"[஀-௿]")
_LATIN = re.compile(r"[A-Za-z]")


def script_language(text: str, fallback: str) -> str:
    """Language of text to synthesise, by script: Tamil script -> ta-IN, Latin -> en-IN."""
    ta, la = len(_TAMIL.findall(text)), len(_LATIN.findall(text))
    if ta == 0 and la == 0:
        return fallback
    return "ta-IN" if ta >= la else "en-IN"


def requested_language(text: str) -> str | None:
    """'Tamil la pesu' / 'speak English' -> the language the user asked for (short commands only)."""
    t = " ".join(re.findall(r"[\w஀-௿]+", text.lower()))
    if not t or len(t.split()) > CONFIG["languages"]["switch_max_words"]:
        return None
    for lang, phrases in CONFIG["languages"]["switch_phrases"].items():
        if any(re.search(rf"(?<!\w){re.escape(p.lower())}(?!\w)", t) for p in phrases):
            return lang
    return None


# --------------------------------------------------------------------------- latency metrics


class LatencyTracker:
    """Per-turn latency from the framework's own MetricsReport on each chat message.

    user turn:      transcription_delay (end of speech -> final transcript), end_of_turn_delay
    agent reply:    llm_node_ttft (brain: Sarvam LLM or BolSeva backend), tts_node_ttfb,
                    e2e_latency (user stopped speaking -> agent audio started) = voice-to-voice
    """

    def __init__(self) -> None:
        self.e2e: list[float] = []
        self.brain_ttfr: list[float] = []  # BolSeva brain: time until the backend's first reply
        self.usage: Any = None

    def on_item(self, ev: agents.ConversationItemAddedEvent) -> None:
        item = ev.item
        m = getattr(item, "metrics", None)
        if not m:
            return
        fields = {k: m.get(k) for k in ("transcription_delay", "end_of_turn_delay", "llm_node_ttft",
                                       "tts_node_ttfb", "playback_latency", "e2e_latency") if m.get(k) is not None}
        if not fields:
            return
        if (e2e := fields.get("e2e_latency")) is not None:
            self.e2e.append(e2e)
        log.info("latency %s %s", item.role, " ".join(f"{k}={v:.2f}s" for k, v in fields.items()))

    def on_usage(self, ev: agents.SessionUsageUpdatedEvent) -> None:
        self.usage = ev.usage

    def brain(self, seconds: float) -> None:
        self.brain_ttfr.append(seconds)
        log.info("brain time-to-first-reply=%.2fs", seconds)

    def summary(self) -> str:
        if not self.e2e:
            return "no completed turns"
        xs = sorted(self.e2e)
        return f"turns={len(xs)} voice-to-voice p50={xs[len(xs) // 2]:.2f}s max={xs[-1]:.2f}s"


# --------------------------------------------------------------------------- model factories


def build_stt(cfg: dict[str, Any], vad: Any) -> lk_stt.STT:
    p = cfg["stt"]["primary"]
    primary = sarvam.STT(language=p["language"], model=p["model"], mode=p["mode"],
                         high_vad_sensitivity=p["high_vad_sensitivity"],
                         sample_rate=cfg["audio"]["input_sample_rate"])
    if not cfg["stt"]["fallback"]["enabled"]:
        return primary
    f = cfg["stt"]["fallback"]
    backup = sarvam.STTRealtime(language=f["language"], stream_type=f["stream_type"],
                                sample_rate=cfg["audio"]["input_sample_rate"])
    return lk_stt.FallbackAdapter([primary, backup], vad=vad, attempt_timeout=cfg["stt"]["attempt_timeout_s"])


def build_llm(cfg: dict[str, Any]) -> llm.LLM:
    c = cfg["llm"]
    models = [sarvam.LLM(model=m, temperature=c["temperature"], max_tokens=c["max_tokens"])
              for m in dict.fromkeys([c["model"], c["fallback_model"]])]
    return models[0] if len(models) == 1 else llm.FallbackAdapter(models, attempt_timeout=c["attempt_timeout_s"])


class VoiceBank:
    """The TTS engines plus the per-language voice for each, so replies switch language cleanly."""

    def __init__(self, cfg: dict[str, Any]):
        t, lang = cfg["tts"], cfg["languages"]["default"]
        rate = cfg["audio"]["output_sample_rate"]
        common = dict(pace=t["pace"], min_buffer_size=t["min_buffer_size"], max_chunk_length=t["max_chunk_length"],
                      speech_sample_rate=rate)
        self.engines: list[tuple[sarvam.TTS, dict[str, str]]] = [
            (sarvam.TTS(model=t["model"], target_language_code=lang, speaker=t["speakers"][lang],
                        temperature=t["temperature"], **common), t["speakers"])]
        if t["fallback"]["enabled"]:
            fb = t["fallback"]
            self.engines.append((sarvam.TTS(model=fb["model"], target_language_code=lang,
                                            speaker=fb["speakers"][lang], **common), fb["speakers"]))
        self.lang = lang
        self.tts: lk_tts.TTS = (self.engines[0][0] if len(self.engines) == 1
                                else lk_tts.FallbackAdapter([e for e, _ in self.engines], sample_rate=rate))

    def use(self, lang: str) -> None:
        if lang == self.lang:
            return
        for engine, speakers in self.engines:
            engine.update_options(target_language_code=lang, speaker=speakers[lang])
        self.lang = lang
        log.info("tts language -> %s", lang)


# --------------------------------------------------------------------------- the agent


class BolsevaVoiceAgent(Agent):
    def __init__(self, *, hooks: WorkflowHooks, voices: VoiceBank, tracker: LatencyTracker, brain: str,
                 greeting: list[str] | None = None):
        super().__init__(instructions=PROMPTS["system"]["instructions"],
                         tools=build_tools(hooks) if brain == "sarvam" else None)
        self.hooks = hooks
        self.voices = voices
        self.tracker = tracker
        self.brain = brain
        self.greeting = greeting  # from the dispatch: what the web app showed but nobody has said yet
        self.feed: EventFeed | None = None
        self.turn_active = False
        self.heard: list[tuple[str, float]] = []  # (final transcript, STT confidence) since the last turn

    def phrase(self, key: str) -> str:
        return PROMPTS[key][self.hooks.state.lang]

    def start_feed(self) -> None:
        if self.brain != "bolseva" or self.hooks.state.session_id is None or self.feed is not None:
            return
        self.feed = EventFeed(self.hooks.client, self.hooks.state.session_id, phrase=self.phrase,
                              on_reply=self._reply_outside_turn, repeat_window_s=CONFIG["brain"]["repeat_window_s"])
        self.feed.start()

    def _reply_outside_turn(self, text: str) -> None:
        """A reply the user did not trigger by voice (approval tapped, upload, follow-up): say it."""
        if not self.turn_active:
            self.session.say(text)

    async def on_enter(self) -> None:
        if self.brain == "bolseva" and not self.hooks.state.owns_session:
            for text in self.greeting or [self.phrase("voice_ready")]:
                self.session.say(text)
            self.start_feed()
            return
        if self.brain == "bolseva":
            try:
                replies = await self.hooks.on_session_start()  # greeting, or "shall we continue <task>?"
            except BackendError as e:
                log.error("backend unavailable at start: %s", e)
                self.session.say(self.phrase("backend_down"))
                return
            for r in replies:
                self.session.say(r.text)
            self.start_feed()
        else:
            self.session.say(self.phrase("greeting"))

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        text = new_message.text_content or ""
        if (lang := requested_language(text)) is not None:
            await self.hooks.on_language_change(lang, explicit=True)
        elif not self.hooks.state.language_locked:
            await self.hooks.on_language_change(script_language(text, self.hooks.state.lang), explicit=False)

    async def llm_node(self, chat_ctx: llm.ChatContext, tools: list[llm.Tool],
                       model_settings: ModelSettings) -> AsyncIterable[llm.ChatChunk | str | FlushSentinel]:
        if self.brain == "sarvam":
            async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
                yield chunk
            return

        user_text = next((m.text_content for m in reversed(chat_ctx.messages())
                          if m.role == "user" and m.text_content), "")
        if not user_text:
            return
        b = CONFIG["brain"]
        started = time.perf_counter()
        self.turn_active = True
        progress = self.feed.begin_turn() if (self.feed and b["narrate"]) else asyncio.Queue()
        # The backend call is never cancelled: on barge-in it still finishes (it may have side effects).
        call = asyncio.ensure_future(self.hooks.on_user_turn(user_text, self._confidence_for(user_text)))
        spoken_replies: list[str] = []
        try:
            said, last_said = 0, float("-inf")
            getter: asyncio.Future | None = None
            try:
                # Speak while the backend works: progress lines from the event feed (research, site
                # opened, form filling); a short filler if nothing has been said after ack_after_s.
                while not call.done():
                    if getter is None:
                        getter = asyncio.ensure_future(progress.get())
                    wait_s = (max(0.0, started + b["ack_after_s"] - time.perf_counter())
                              if said == 0 and b.get("filler") else None)
                    done, _ = await asyncio.wait({call, getter}, timeout=wait_s,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if call in done:
                        break
                    now = time.perf_counter()
                    if getter in done:
                        line, getter = getter.result(), None
                        if said == 0 or now - last_said >= b["narrate_min_gap_s"]:
                            yield line
                            yield FlushSentinel()
                            said, last_said = said + 1, now
                    elif said == 0:
                        yield self.phrase("ack")
                        yield FlushSentinel()
                        said, last_said = 1, now
            finally:
                if getter is not None:
                    getter.cancel()
            turn = await asyncio.shield(call)
            spoken_replies = [r.text for r in turn.replies]  # the feed must not say these again
        except BackendBusy:
            yield self.phrase("still_working")
            return
        except BackendError as e:
            log.error("backend turn failed: %s", e)
            yield self.phrase("backend_down")
            return
        finally:
            self.turn_active = False
            if self.feed:
                self.feed.end_turn(spoken_replies)
        self.tracker.brain(time.perf_counter() - started)
        for r in turn.replies:
            yield r.text
            yield FlushSentinel()  # each reply becomes its own utterance: audio starts on the first

    async def stt_node(self, audio, model_settings: ModelSettings):
        """Pass speech through unchanged, remembering how sure STT was of each final transcript."""
        async for ev in Agent.default.stt_node(self, audio, model_settings):
            if (isinstance(ev, lk_stt.SpeechEvent) and ev.type == lk_stt.SpeechEventType.FINAL_TRANSCRIPT
                    and ev.alternatives):
                alt = ev.alternatives[0]
                self.heard.append((alt.text.strip(), alt.confidence))
                self.heard = self.heard[-6:]
            yield ev

    def _confidence_for(self, user_text: str) -> float | None:
        """Lowest STT confidence among the finals that make up this turn; None for typed text or no score."""
        scores = [conf for text, conf in self.heard if text and text in user_text and 0 < (conf or 0) <= 1]
        self.heard = []
        return min(scores) if scores else None

    async def tts_node(self, text: AsyncIterable[str], model_settings: ModelSettings) -> AsyncIterable[rtc.AudioFrame]:
        """Pick the voice from the text itself, so a Tamil reply is never read by the English voice."""
        it = text.__aiter__()
        try:
            first = await it.__anext__()
        except StopAsyncIteration:
            return
        self.voices.use(script_language(first, self.hooks.state.lang))

        async def chained() -> AsyncIterable[str]:
            yield first
            async for chunk in it:
                yield chunk

        async for frame in Agent.default.tts_node(self, chained(), model_settings):
            yield frame


# --------------------------------------------------------------------------- server


def turn_handling(cfg: dict[str, Any], brain: str) -> agents.TurnHandlingOptions:
    th = cfg["turn_handling"]
    pre = dict(th["preemptive_generation"])
    if brain == "bolseva":
        # Backend turns have side effects (they can fill a form); never run them on a guess.
        pre["enabled"] = False
        pre["preemptive_tts"] = False
    return agents.TurnHandlingOptions(
        turn_detection=th["turn_detection"],
        endpointing=agents.EndpointingOptions(**th["endpointing"]),
        interruption=agents.InterruptionOptions(**th["interruption"]),
        preemptive_generation=agents.PreemptiveGenerationOptions(**pre),
    )


def prewarm(proc: JobProcess) -> None:
    """Load Silero once per worker process, before any call arrives."""
    proc.userdata["vad"] = silero.VAD.load(**CONFIG["vad"])


_lk = CONFIG["livekit"]
server = AgentServer(
    setup_fnc=prewarm,
    num_idle_processes=_lk["idle_processes"],
    initialize_process_timeout=_lk["init_timeout_s"],
    # Whole-machine CPU above this -> no new calls (protects audio quality). On a shared dev
    # laptop, VOICE_LOAD_THRESHOLD (< 1) can raise it; in Docker the container's own CPU counts.
    load_threshold=ServerEnvOption(dev_default=math.inf,
                                   prod_default=float(os.environ.get("VOICE_LOAD_THRESHOLD", _lk["load_threshold"]))),
    host=_lk["health_host"],
)


def _dispatch(ctx: JobContext) -> dict[str, Any]:
    """{session_id, user_id, lang, greeting} when the backend dispatched this call; {} otherwise."""
    raw = getattr(ctx.job, "metadata", None) or getattr(ctx.room, "metadata", None) or "{}"
    try:
        meta = json.loads(raw or "{}")
    except ValueError:
        log.warning("ignoring malformed dispatch metadata")
        return {}
    return meta if isinstance(meta, dict) and meta.get("session_id") else {}


async def _caller_identity(ctx: JobContext) -> str:
    if ctx.room.remote_participants:
        return next(iter(ctx.room.remote_participants.values())).identity
    try:
        return (await asyncio.wait_for(ctx.wait_for_participant(), 5)).identity
    except TimeoutError:
        return "console-user"  # console mode has no remote participant


@server.rtc_session(agent_name=CONFIG["livekit"]["agent_name"])
async def entrypoint(ctx: JobContext) -> None:
    brain = CONFIG["brain"]["mode"]
    meta = _dispatch(ctx)
    await ctx.connect(auto_subscribe=agents.AutoSubscribe.AUDIO_ONLY)
    client = BolsevaClient(os.environ.get(CONFIG["brain"]["api_url_env"], "http://127.0.0.1:8000"),
                           timeout_s=CONFIG["brain"]["request_timeout_s"])
    if meta:  # the web app's conversation: join it
        state = VoiceState(user_id=meta["user_id"], lang=CONFIG["languages"]["default"])
        hooks = WorkflowHooks(client, state)
        hooks.attach(meta["session_id"], meta["user_id"], meta.get("lang") or "en")
    else:  # a bare call (console / phone): its own session, named after the caller
        state = VoiceState(user_id=await _caller_identity(ctx), lang=CONFIG["languages"]["default"])
        hooks = WorkflowHooks(client, state)
    tracker = LatencyTracker()
    vad = ctx.proc.userdata["vad"]
    voices = VoiceBank(CONFIG)

    session = AgentSession(
        vad=vad,
        stt=build_stt(CONFIG, vad),
        # The session only runs the reply step when an LLM is set. In bolseva mode llm_node is
        # overridden (turns go to the backend), so this model is never called: no credits used.
        llm=build_llm(CONFIG),
        tts=voices.tts,
        turn_handling=turn_handling(CONFIG, brain),
        user_away_timeout=CONFIG["livekit"]["user_away_timeout_s"],
    )
    agent = BolsevaVoiceAgent(hooks=hooks, voices=voices, tracker=tracker, brain=brain,
                              greeting=list(meta.get("greeting") or []) if meta else None)

    session.on("conversation_item_added", tracker.on_item)
    session.on("session_usage_updated", tracker.on_usage)

    @session.on("user_state_changed")
    def _away(ev: agents.UserStateChangedEvent) -> None:
        if ev.new_state == "away" and not agent.turn_active:
            session.say(agent.phrase("listening"))

    @session.on("user_input_transcribed")
    def _transcribed(ev: agents.UserInputTranscribedEvent) -> None:
        if ev.is_final:
            log.info("user (%s): %s", ev.language or "?", ev.transcript[:120])

    @session.on("error")
    def _error(ev: agents.ErrorEvent) -> None:
        recoverable = getattr(ev.error, "recoverable", True)
        log.error("pipeline error from %s (recoverable=%s): %s", type(ev.source).__name__, recoverable, ev.error)
        if not recoverable:  # fallbacks exhausted: tell the user instead of going silent
            session.say(agent.phrase("error"))

    async def _shutdown() -> None:
        if agent.feed:
            await agent.feed.stop()
        summary = await hooks.on_session_end()
        log.info("session ended; %s; usage=%s; summary=%s", tracker.summary(), tracker.usage, summary[:160])

    ctx.add_shutdown_callback(_shutdown)

    await session.start(
        agent=agent,
        room=ctx.room,
        room_options=room_io.RoomOptions(
            audio_input=room_io.AudioInputOptions(
                sample_rate=CONFIG["audio"]["input_sample_rate"],
                frame_size_ms=CONFIG["audio"]["frame_size_ms"],
                auto_gain_control=CONFIG["audio"]["auto_gain_control"],
                pre_connect_audio=CONFIG["audio"]["pre_connect_audio"],
            ),
            close_on_disconnect=CONFIG["livekit"]["close_on_disconnect"],
        ),
    )


if __name__ == "__main__":
    agents.cli.run_app(server)
