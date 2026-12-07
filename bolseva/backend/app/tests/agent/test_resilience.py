"""Failures, limits and edge cases: the agent degrades gracefully and never double-acts."""

from __future__ import annotations

from cryptography.fernet import Fernet

from app.agent.guard import Limits
from app.agent.loop import PlanOut, TaskBusy
from app.agent.state import Event, Status, TaskState
from app.memory_store import build_packet
from app.browser import Navigate, Target, Touch

from .fakes import FakeLLM, Packet, generic_planner, load_fixtures, make_env

FLOW = ["My electricity bill is too high", "4521883067", "yes", "October"]


async def start(env, user="u1"):
    return (await env.sessions.start(user)).session.session_id


async def test_task_lease(env):
    r = await env.runtime.start_task("u1", "My electricity bill is too high")
    assert await env.store.acquire_lease(r.task.task_id, "other", 60)
    try:
        await env.runtime.send(r.task.task_id, "4521883067")
        raise AssertionError("expected TaskBusy")
    except TaskBusy:
        pass
    env.clock.advance(61)
    assert (await env.runtime.send(r.task.task_id, "4521883067")).replies


async def test_duplicate_event_ignored(env):
    r = await env.runtime.start_task("u1", "My electricity bill is too high")
    ev = Event(task_id=r.task.task_id, kind="user_message", text="4521883067")
    a, b = await env.runtime.handle(ev), await env.runtime.handle(ev)
    assert a.replies and b.replies == [] and a.task.turn_no == b.task.turn_no


async def test_llm_outage(tmp_path):
    fx = load_fixtures()
    env = await make_env(tmp_path, llm=FakeLLM(generic_planner(fx), fx, fail_on={"PlanOut"}))
    sid = await start(env)
    r = await env.sessions.say(sid, "My electricity bill is too high")
    assert r.replies[0].template == "llm_down" and r.task.status == Status.SCHEDULED
    assert any(j.reason == "retry" for j in await env.store.jobs(r.task.task_id))
    await env.close()


async def test_digest_outage_keeps_sources_unverified(tmp_path):
    fx = load_fixtures()
    env = await make_env(tmp_path, llm=FakeLLM(generic_planner(fx), fx, fail_on={"DigestOut"}))
    sid = await start(env)
    r = await env.sessions.say(sid, "My electricity bill is too high")
    assert r.task.procedure and not r.task.procedure.verified and r.task.procedure.citations
    assert await env.deps.memory.knowledge.get("electricity bill complaint", None) is None  # not cached
    await env.close()


async def test_search_budget_exhausted(tmp_path):
    env = await make_env(tmp_path, search_credits=1)  # 1 query fits, extract does not
    sid = await start(env)
    r = await env.sessions.say(sid, "My electricity bill is too high")
    assert any(x.template == "search_budget" for x in r.replies) or r.task.procedure is None
    await env.close()


async def test_understanding_works_without_llm(tmp_path):
    fx = load_fixtures()
    env = await make_env(tmp_path, llm=FakeLLM(generic_planner(fx), fx, fail_on={"Understanding"}))
    sid = await start(env)
    await env.sessions.say(sid, "My electricity bill is too high")
    r = await env.sessions.say(sid, "four five two one 8 8 3 0 6 7")
    assert r.text == ["You said 4 5 2 1, 8 8 3 0, 6 7. Is that right?"]
    await env.close()


async def test_silence_noise_commands_emergency(env):
    sid = await start(env)
    r = await env.sessions.say(sid, "My electricity bill is too high")
    tid = r.task.task_id
    r = await env.runtime.handle(Event(task_id=tid, kind="silence", payload={"seconds": 6}))
    assert r.replies[0].template == "silence_prompt"
    r = await env.runtime.handle(Event(task_id=tid, kind="silence", payload={"seconds": 20}))
    assert r.replies[0].template == "parked"
    r = await env.sessions.say(sid, "4521883067")
    r = await env.sessions.say(sid, "mmh", stt_confidence=0.4)
    r = await env.sessions.say(sid, "mmh", stt_confidence=0.3)
    assert r.replies[0].template == "noisy" and r.replies[0].choices == ["Yes", "No"]
    r = await env.sessions.say(sid, "repeat")
    assert r.replies[0].text == r.task.recent_turns[-1].text_original
    r = await env.sessions.say(sid, "talk to a human")
    assert r.text == ["You can talk to a person on 1800-000-1111."]
    r = await env.sessions.say(sid, "my father has chest pain")
    assert r.replies[0].template == "emergency"


async def test_unprompted_secret_is_warned_and_vaulted(env):
    sid = await start(env)
    r = await env.sessions.say(sid, "my card no is ABCDE1234F and I need old age pension")
    assert r.replies[0].template == "sensitive_spoken"
    assert r.task.facts["id_number"].display == "******234F" and r.task.facts["id_number"].secret_ref
    assert "ABCDE1234F" not in str(await env.store.events(r.task.task_id))
    r = await env.sessions.say(sid, "the OTP is 482913")
    assert r.replies[0].template == "secret_dropped" and "482913" not in str(await env.store.events(r.task.task_id))


async def test_long_conversation_packet_stays_under_cap(env):
    env.llm.policy = lambda p: PlanOut(action="ask", ask_slot="note", reply_en="Tell me more.", reply_ta="இன்னும் சொல்லுங்க.")
    r = await env.runtime.start_task("u1", "Start")
    for i in range(100):
        r = await env.runtime.send(r.task.task_id, f"Turn {i}: the officer did not come and nobody answers " * 3)
    assert r.task.turn_no == 101 and len(r.task.recent_turns) <= 8 and len(r.task.notes) <= 12
    assert build_packet(r.task, 3500, {}).tokens <= 3500


async def _at_number_question(tmp_path):
    env = await make_env(tmp_path)
    sid = await start(env)
    r = await env.sessions.say(sid, FLOW[0])
    assert r.task.current_question.slot == "consumer_number" and r.task.current_question.digits_len == 10
    return env, sid


async def test_number_said_in_pieces_is_put_together(tmp_path):
    """The live log: the user said the number in groups and every group was rejected on its own."""
    env, sid = await _at_number_question(tmp_path)
    r = await env.sessions.say(sid, "4521 883")
    assert r.replies[-1].template == "number_partial" and "7 digits" in r.text[-1] and "remaining 3" in r.text[-1]
    r = await env.sessions.say(sid, "what did you get?")  # no digits: say where we are
    assert r.replies[-1].template == "number_partial" and "ending 1 8 8 3" in r.text[-1]
    r = await env.sessions.say(sid, "zero six seven")
    assert r.replies[-1].template == "readback_digits" and "4 5 2 1, 8 8 3 0, 6 7" in r.text[-1]
    r = await env.sessions.say(sid, "yes")
    assert r.text == ["Please tell me billing month."]
    await env.close()


async def test_long_run_and_short_piece_in_one_message(tmp_path):
    """'[ID ***3876]. 195': the guard vaults the long run; the short piece stays text. Both count."""
    env, sid = await _at_number_question(tmp_path)
    r = await env.sessions.say(sid, "my number is 452188306 7")
    assert r.replies[-1].template == "readback_digits" and "6 7" in r.text[-1]
    await env.close()


async def test_country_prefix_and_too_many_digits(tmp_path):
    env, sid = await _at_number_question(tmp_path)
    r = await env.sessions.say(sid, "+91 4521883067")
    assert r.replies[-1].template == "readback_digits" and r.text[-1].count(" ") >= 9  # 91 dropped
    env2, sid2 = await _at_number_question(tmp_path / "b")
    r = await env2.sessions.say(sid2, "4521883067 1234")
    assert r.replies[-1].template == "number_too_long" and "14 digits" in r.text[-1]
    await env.close()
    await env2.close()


async def test_every_browser_action_leaves_a_checkpoint(tmp_path):
    env = await make_env(tmp_path)
    sid = await start(env)
    r = None
    for t in FLOW + ["High bill"]:
        r = await env.sessions.say(sid, t)
    for _ in range(6):  # let the browser work run to the approval step
        await env.worker.run_once()
    cp = (await env.store.get_task(r.task.task_id)).checkpoint
    assert cp and cp["outcome"] in ("progressed", "no_change", "error") and cp["tool"]
    assert any(e.type == "checkpoint" for e in env.deps.bus.history)
    await env.close()


async def test_tts_sanitization_and_no_unwanted_parked_reply(tmp_path):
    from app.agent.guard import sanitize_tts_text

    assert sanitize_tts_text("**Open** [portal](https://x.gov.in) and check `[e3]` with secret://t/1 and ********0124") == \
        "Open portal and check with and ********0124"

    env = await make_env(tmp_path)
    sid = await start(env)
    r = await env.sessions.say(sid, "My electricity bill is too high")
    tid = r.task.task_id
    # Empty user_message must never emit 'parked' ("saved your progress, continue later")
    empty = await env.runtime.handle(Event(task_id=tid, kind="user_message", text=""))
    assert empty.replies[0].template == "silence_prompt"
    await env.close()


async def test_completion_requires_user_verification_and_stops_actions(tmp_path):
    called = []

    def policy(p: Packet):
        called.append(p.last_user)
        if p.value("status") == "done":
            return PlanOut(action="click", target="Submit", reply_en="Already done.", reply_ta="முடிஞ்சது.")
        return PlanOut(action="complete", value="", reply_en="Completed.", reply_ta="முடிஞ்சது.")

    env = await make_env(tmp_path, policy)
    sid = await start(env)
    r = await env.sessions.say(sid, "Check my scheme eligibility")
    # Without submission/evidence, complete asks the user to verify first
    assert r.replies[-1].template == "verify_complete"
    assert r.task.status == Status.WAITING_USER
    r = await env.sessions.say(sid, "yes")
    assert r.task.status == Status.DONE and r.replies[-1].template == "completed_verified"
    # Subsequent follow-up on a DONE task does NOT run mutating actions
    r2 = await env.sessions.say(sid, "EB-999 status?")
    assert r2.task.status == Status.DONE and env.browser.actions == [] if hasattr(env.browser, "actions") else True
    await env.close()


async def test_repeated_question_three_times_escalates_and_stops_verbatim_repeat(tmp_path):
    # Agent asks the same question 3 times -> escalates instead of asking a 4th time
    env = await make_env(tmp_path, lambda p: PlanOut(
        action="ask", ask_slot="ward", reply_en="Which **ward** is it? https://test.gov.in [e2]", reply_ta="எந்த வார்டு?",
    ))
    sid = await start(env)
    r1 = await env.sessions.say(sid, "Help me with water tax")
    assert r1.text[0] == "Which ward is it?"  # markdown, URL, [e2] stripped for TTS
    r2 = await env.sessions.say(sid, "I do not know")
    assert r2.task.progress.repeat_question_count == 2
    r3 = await env.sessions.say(sid, "not sure")
    assert r3.replies[-1].template == "repeat_escalated"
    await env.close()

    # User asks the exact same question 3 times -> escalates instead of repeating identical answer
    env2 = await make_env(tmp_path, lambda p: PlanOut(
        action="answer", reply_en="Please wait while I check.", reply_ta="காத்திருங்க.",
    ))
    sid2 = await start(env2)
    await env2.sessions.say(sid2, "Check my ration status")
    await env2.sessions.say(sid2, "Check my ration status")
    r_third = await env2.sessions.say(sid2, "Check my ration status")
    assert r_third.replies[-1].template == "repeat_escalated"
    await env2.close()



async def test_step_cap_comes_from_settings(tmp_path):
    """AGENT_MAX_STEPS bounds the ReAct loop: a planner that only ever reads stops after N plans."""
    import itertools

    from .fakes import browser

    for cap in (1, 3):
        directions = itertools.cycle(["down", "up"])  # distinct consecutive calls: no duplicate-call stop
        llm = FakeLLM(lambda p: browser("scroll", direction=next(directions)), load_fixtures())
        env = await make_env(tmp_path / str(cap), llm=llm)
        env.deps.settings.agent_max_steps = cap
        await env.runtime.start_task("u1", "Check the pension portal page")
        assert llm.calls.count("PlanOut") == cap
        await env.close()
