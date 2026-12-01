"""Failures, limits and edge cases: the agent degrades gracefully and never double-acts."""

from __future__ import annotations

from cryptography.fernet import Fernet

from app.agent.executor.dispatcher import idempotency_key
from app.agent.executor.scheduler import LoopCaps
from app.agent.policies.engine import Limits
from app.agent.proposals import DecisionOut
from app.agent.runtime import TaskBusy
from app.agent.state import Event, Status, TaskState
from app.memory.working_packet import build_packet
from app.tools.browser.schemas import Navigate, Target, Touch

from .fakes import FakeLLM, Packet, generic_planner, load_fixtures, make_env

FLOW = ["My electricity bill is too high", "4521883067", "yes", "October"]


async def start(env, user="u1"):
    return (await env.sessions.start(user)).session.session_id


async def test_crash_mid_task_resumes_without_repeating_steps(tmp_path):
    fx = load_fixtures()
    base = generic_planner(fx)
    state = {"crashed": False}

    class Crash(Exception):
        pass

    def crashing(p: Packet):
        if p.fields.get("Consumer number") and not state["crashed"]:
            state["crashed"] = True
            raise Crash("process killed")
        return base(p)

    key = Fernet.generate_key()
    env = await make_env(tmp_path, crashing, key=key)
    sid = await start(env)
    for t in FLOW:
        await env.sessions.say(sid, t)
    try:
        await env.sessions.say(sid, "High bill")
        raise AssertionError("expected crash")
    except Crash:
        pass
    tid = (await env.deps.memory.sessions.get(sid)).active_task_id
    saved = await env.store.get_task(tid)
    assert saved.observation.fields[0].value == "******3067"  # typed, but stored masked
    turns = saved.turn_no
    browser, clock = env.browser, env.clock
    await env.close()

    env2 = await make_env(tmp_path, base, browser=browser, clock=clock, key=key)  # "restart"
    assert await env2.worker.recover() == 1
    results = await env2.worker.run_once()
    assert results[0].replies[-1].template == "approval_request"
    log = browser.tab(tid).log
    assert log.count(("write", "Consumer number")) == 1 and log.count(("navigate", "https://eb.example.gov.in/")) == 1
    assert results[0].task.turn_no == turns
    assert env2.submissions("electricity_complaint") == []
    await env2.close()


async def test_ledger_replays_and_interrupted_submit_is_not_repeated(env):
    t = TaskState(user_id="u1")
    await env.store.create_task(t)
    nav = Navigate(url="https://eb.example.gov.in/")
    first = await env.deps.dispatcher.dispatch(t, nav, "low")
    again = await env.deps.dispatcher.dispatch(t, nav, "low")
    assert first.ok and again.replayed and env.browser.tab(t.task_id).log == [("navigate", nav.url)]
    submit = Touch(target=Target(kind="role", role="button", value="Submit complaint"))
    t.action_seq = 5
    await env.store.ledger_start(idempotency_key(t, submit), t.task_id, {})
    r = await env.deps.dispatcher.dispatch(t, submit, "high")
    assert r.status == "unknown" and len(env.browser.tab(t.task_id).log) == 1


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
    env = await make_env(tmp_path, llm=FakeLLM(generic_planner(fx), fx, fail_on={"DecisionOut", "Understanding"}))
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


async def test_budget_exceeded_then_continue(tmp_path):
    env = await make_env(tmp_path, limits=Limits(max_llm_calls=6))  # turn 1 uses 5 (incl. the state nudge)
    sid = await start(env)
    r = None
    for t in FLOW[:3]:
        r = await env.sessions.say(sid, t)
    assert r.replies[-1].template == "budget_exceeded"
    r = await env.sessions.say(sid, "yes")
    assert r.task.progress.budget_extensions == 1 and r.text == ["Please tell me billing month."]
    await env.close()


async def test_step_cap_yields_and_worker_continues(tmp_path):
    env = await make_env(tmp_path, caps=LoopCaps(max_inner_steps=3, max_wall_s=60))
    sid = await start(env)
    for t in FLOW:
        await env.sessions.say(sid, t)
    r = await env.sessions.say(sid, "High bill")
    assert "working" not in [x.template for x in r.replies]  # no spoken filler: it continues in the background
    assert any(e.type == "progress" and e.data.get("step") == "continuing" for e in env.deps.bus.history)
    templates = []
    for _ in range(6):
        for res in await env.worker.run_once():
            templates += [x.template for x in res.replies]
    assert "approval_request" in templates and env.submissions("electricity_complaint") == []
    await env.close()


async def test_stuck_ladder(tmp_path):
    env = await make_env(tmp_path)
    sid = await start(env)
    await env.sessions.say(sid, "My electricity bill is too high")
    r = await env.sessions.say(sid, "I don't know")
    assert r.text == ["It is on your documents. What is your consumer number?"] and r.task.stuck.level == 1
    r = await env.sessions.say(sid, "I don't know")
    assert r.text == ["Do you have your documents with you?"] and r.task.stuck.level == 2
    r = await env.sessions.say(sid, "theriyala")
    assert r.replies[0].template == "stuck_alternatives" and r.task.stuck.level == 3
    r = await env.sessions.say(sid, "theriyala")
    assert r.replies[0].template == "parked"  # saved for later; no helpline / family push
    await env.close()


async def test_policy_keeps_rejecting_escalates(tmp_path):
    env = await make_env(tmp_path, lambda p: DecisionOut(kind="browser", tool="navigate", url="http://10.0.0.1/"))
    r = await env.runtime.start_task("u1", "do something")
    assert r.task.stuck.level >= 1 and r.task.status in (Status.WAITING_USER, Status.NEEDS_HUMAN)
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
    env.llm.policy = lambda p: DecisionOut(kind="ask_user", slot="note", question_kind="free", text_en="Tell me more.")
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
