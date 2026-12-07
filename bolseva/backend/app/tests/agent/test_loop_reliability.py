"""Reliability guarantees of the ReAct loop: exclusion, approvals, timeouts, failures, loops."""

from __future__ import annotations

import asyncio

import pytest

from app.agent.loop import _TURN_EVENT_ID, PlanOut, TaskBusy
from app.agent.state import Event, Status
from app.browser import Target, Touch

from .fakes import FakeLLM, browser, load_fixtures, make_env

FLOW = ["My electricity bill is too high", "4521883067", "yes", "October", "High bill"]


async def _at_approval(env):
    sid = (await env.sessions.start("u1")).session.session_id
    r = None
    for line in FLOW:
        r = await env.sessions.say(sid, line)
    assert r.replies[-1].template == "approval_request"
    return sid, r.task.task_id


async def test_approval_not_used_when_page_changed(env):
    """A 'yes' must never submit a page different from the one the user reviewed."""
    sid, tid = await _at_approval(env)
    await env.browser.user_action(tid, Touch(target=Target(kind="label", value="Reason"), action="select",
                                             option="Power cut"))
    r = await env.sessions.say(sid, "yes")
    templates = [x.template for x in r.replies]
    assert templates[0] == "approval_expired" and templates[-1] == "approval_request"
    assert "Reason: Power cut" in r.text[-1]
    assert env.submissions("electricity_complaint") == []
    # Approving the fresh request on an unchanged page does submit.
    r = await env.sessions.say(sid, "yes")
    assert env.submissions("electricity_complaint") and r.task.status == Status.DONE


async def test_approval_continuation_is_not_a_user_turn(env):
    sid, tid = await _at_approval(env)
    before = (await env.store.get_task(tid)).turn_no
    r = await env.sessions.say(sid, "yes")
    assert r.task.turn_no == before + 1  # only the real "yes"
    assert not any("Approved, continue" in t.text_en for t in r.task.recent_turns)


async def test_store_lease_excludes_other_runtimes_and_is_released(env):
    r = await env.runtime.start_task("u1", "My electricity bill is too high")
    tid = r.task.task_id
    # Another process (different owner) holds the lease: even a timer must not run.
    assert await env.store.acquire_lease(tid, "other-runtime", 60)
    with pytest.raises(TaskBusy):
        await env.runtime.handle(Event(task_id=tid, kind="timer", payload={"reason": "retry"}))
    await env.store.release_lease(tid, "other-runtime")
    # The caller that holds the lease can pass it through.
    assert await env.store.acquire_lease(tid, "worker-x", 60)
    assert (await env.runtime.handle(Event(task_id=tid, kind="timer", payload={"reason": "retry"}),
                                     lease_owner="worker-x")).replies
    await env.store.release_lease(tid, "worker-x")
    # Our own turns release the lease and drop the in-process lock afterwards.
    await env.runtime.send(tid, "4521883067")
    assert await env.store.acquire_lease(tid, "someone-else", 60)
    assert tid not in env.runtime._locks


async def test_lease_is_renewed_during_a_long_turn(tmp_path):
    env = await make_env(tmp_path)
    env.deps.settings.agent_lease_ttl_s = 1.5
    r = await env.runtime.start_task("u1", "My electricity bill is too high")
    tid = r.task.task_id
    renewals = []
    real = env.store.acquire_lease

    async def counting(task_id, owner, ttl):
        renewals.append(owner)
        return await real(task_id, owner, ttl)

    env.store.acquire_lease = counting
    real_refresh = env.runtime._refresh_observation

    async def slow(task):  # runs on every user turn: stands in for a slow site
        await asyncio.sleep(1.2)
        return await real_refresh(task)

    env.runtime._refresh_observation = slow
    await env.runtime.send(tid, "4521883067")
    assert len(renewals) >= 2  # initial take + at least one heartbeat renewal
    await env.close()


async def test_concurrent_turns_mark_their_own_events(env):
    a = (await env.runtime.start_task("u1", "My electricity bill is too high")).task.task_id
    b = (await env.runtime.start_task("u2", "My electricity bill is too high")).task.task_id
    ea = Event(task_id=a, kind="user_message", text="4521883067")
    eb = Event(task_id=b, kind="user_message", text="4521883067")
    seen: dict[str, str | None] = {}
    real = env.store.save_task

    async def spy(task, processed_event_id=None):
        await asyncio.sleep(0)  # yield so the two turns interleave
        seen.setdefault(task.task_id, processed_event_id)
        return await real(task, processed_event_id)

    env.store.save_task = spy
    await asyncio.gather(env.runtime.handle(ea), env.runtime.handle(eb))
    assert seen == {a: ea.event_id, b: eb.event_id}
    assert await env.store.event_status(ea.event_id) is True and await env.store.event_status(eb.event_id) is True
    assert _TURN_EVENT_ID.get() is None


async def test_hung_llm_times_out_and_schedules_retry(tmp_path):
    env = await make_env(tmp_path)
    env.deps.settings.agent_llm_timeout_s = 0.2

    async def hang(*a, **kw):
        await asyncio.sleep(30)

    env.llm.generate_tool_step = hang
    r = await env.runtime.start_task("u1", "My electricity bill is too high")
    assert r.replies[0].template == "llm_down" and r.task.status == Status.SCHEDULED
    await env.close()


async def test_hung_browser_times_out_as_tool_error(tmp_path):
    env = await make_env(tmp_path, lambda p: browser("navigate", url="https://test.gov.in/"))
    env.deps.settings.agent_tool_timeout_s = 0.2
    env.deps.settings.agent_max_steps = 1

    async def hang(*a, **kw):
        await asyncio.sleep(30)

    env.browser.execute = hang
    r = await env.runtime.start_task("u1", "open the portal")
    assert r.replies[-1].template == "cannot_do" and "timed out" in (r.task.last_error or "")
    await env.close()


async def test_unexpected_error_still_replies_and_saves(tmp_path):
    env = await make_env(tmp_path)
    r = await env.runtime.start_task("u1", "My electricity bill is too high")
    tid = r.task.task_id

    async def boom(*a, **kw):
        raise RuntimeError("bug in a node")

    env.runtime._execute_tool = boom
    env.llm.policy = lambda p: browser("read")
    ev = Event(task_id=tid, kind="user_message", text="read the page please")
    r = await env.runtime.handle(ev)
    assert r.replies[-1].template == "turn_failed"
    saved = await env.store.get_task(tid)
    assert saved.status == Status.WAITING_USER and "RuntimeError" in (saved.last_error or "")
    assert await env.store.event_status(ev.event_id) is True
    await env.close()


async def test_research_network_error_is_a_tool_failure(tmp_path):
    env = await make_env(tmp_path)

    async def down(*a, **kw):
        raise ConnectionError("dns failure")

    env.deps.search.research = down
    env.deps.settings.agent_max_steps = 1
    r = await env.runtime.start_task("u1", "My electricity bill is too high")
    assert r.replies[-1].template == "cannot_do" and "research failed" in (r.task.last_error or "")
    await env.close()


async def test_alternating_tool_loop_is_stopped(tmp_path):
    """A -> B -> A -> B -> A on an unchanged page stops at the third A, before the step cap."""
    import itertools

    targets = itertools.cycle(["Help", "Home"])
    llm = FakeLLM(lambda p: PlanOut(action="click", target=next(targets), reply_en="Working on it."), load_fixtures())
    env = await make_env(tmp_path, llm=llm)
    env.deps.settings.agent_max_steps = 10

    async def same_page(task, action, target, value):  # tool "succeeds" but the page never changes
        from app.agent.state import ToolResult
        return ToolResult(ok=True)

    env.runtime._run_browser_action = same_page
    r = await env.runtime.start_task("u1", "click around")
    assert r.replies[-1].template == "cannot_do"
    assert llm.calls.count("PlanOut") == 5
    await env.close()


async def test_step_cap_reply_does_not_claim_success(tmp_path):
    env = await make_env(tmp_path, lambda p: browser("scroll", say="Your form is submitted!", direction="down"))
    env.deps.settings.agent_max_steps = 1
    r = await env.runtime.start_task("u1", "Check the pension portal page")
    assert "submitted" not in r.text[-1].lower() and r.replies[-1].template in ("step_done", "cannot_do")
    await env.close()
