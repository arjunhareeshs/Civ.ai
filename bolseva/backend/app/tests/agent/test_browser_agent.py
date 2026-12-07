"""The agent uses the extended browser tools: it sees screenshots, gets a CHANGES line, is looked
for an automatic screenshot when text fails, reads run_js output, and is held to completeness."""

from __future__ import annotations

from app.agent.state import Fact, InfoItem, Procedure
from app.agent.loop import PlanOut

from .fakes import FakeLLM, load_fixtures, make_env

SITE = "https://pension.example.gov.in/"


def _scripted(*plans: PlanOut):
    """A planner that plays the given plans in order, then answers."""
    it = iter(plans)
    return lambda p: next(it, PlanOut(action="answer", reply_en="Done looking.", reply_ta="பார்த்தேன்."))


def _spy(llm: FakeLLM) -> list[tuple[str, tuple]]:
    seen: list[tuple[str, tuple]] = []
    real = llm.generate_json

    async def spy(messages, schema, **kw):
        if schema is PlanOut:
            seen.append((messages[-1].content, messages[-1].images))
        return await real(messages, schema, **kw)

    llm.generate_json = spy
    return seen


async def test_screenshot_is_shown_to_the_planner_and_saved(tmp_path):
    llm = FakeLLM(_scripted(
        PlanOut(action="navigate", target=SITE, reply_en="Opening.", reply_ta="திறக்கிறேன்."),
        PlanOut(action="screenshot", reply_en="Looking.", reply_ta="பார்க்கிறேன்."),
    ), load_fixtures())
    seen = _spy(llm)
    env = await make_env(tmp_path, llm=llm)
    r = await env.runtime.start_task("u1", "look at the pension site")
    assert [len(imgs) for _, imgs in seen] == [0, 0, 1]  # only the step after the screenshot sees it
    assert "screenshot you took is attached" in seen[2][0]
    shots = await env.deps.memory.artifacts.list(task_id=r.task.task_id, kind="screenshot")
    assert len(shots) == 1
    await env.close()


async def test_changes_line_and_run_js_output_reach_the_planner(tmp_path):
    llm = FakeLLM(_scripted(
        PlanOut(action="navigate", target=SITE, reply_en="Opening.", reply_ta="திறக்கிறேன்."),
        PlanOut(action="run_js", target="document.title", reply_en="Reading.", reply_ta="படிக்கிறேன்."),
        PlanOut(action="run_js", target="document.querySelector('button').click()", reply_en="x", reply_ta="x"),
    ), load_fixtures())
    seen = _spy(llm)
    env = await make_env(tmp_path, llm=llm)
    await env.runtime.start_task("u1", "look at the pension site")
    after_nav, after_js, after_bad = seen[1][0], seen[2][0], seen[3][0]
    assert "CHANGES: opened" in after_nav
    assert "Tool `run_js` result: ok=True; detail=returned null" in after_js
    assert "script refused" in after_bad and "acts on the page" in after_bad
    await env.close()


async def test_automatic_screenshot_after_repeated_misses(tmp_path):
    llm = FakeLLM(_scripted(
        PlanOut(action="navigate", target=SITE, reply_en="Opening.", reply_ta="திறக்கிறேன்."),
        PlanOut(action="click", target="Grievance", reply_en="Clicking.", reply_ta="அழுத்துகிறேன்."),
        PlanOut(action="click", target="Complaint", reply_en="Clicking.", reply_ta="அழுத்துகிறேன்."),
    ), load_fixtures())
    seen = _spy(llm)
    env = await make_env(tmp_path, llm=llm)
    await env.runtime.start_task("u1", "find the grievance page")
    assert [len(imgs) for _, imgs in seen] == [0, 0, 0, 1]
    assert "could not be found twice" in seen[3][0]
    await env.close()


async def test_completeness_gate_sends_planner_back_once(tmp_path):
    calls = []

    def policy(p):
        calls.append(p.assist)
        return PlanOut(action="complete", reply_en="All done.", reply_ta="முடிஞ்சது.")

    env = await make_env(tmp_path, policy)
    task = await env.runtime.create_task("u1")
    task.procedure = Procedure(service="pension", required_info=[InfoItem(slot="age", label_en="Age")])
    await env.store.save_task(task)
    r = await env.runtime.send(task.task_id, "I think we're finished")
    assert len(calls) == 2 and "COMPLETENESS" in (calls[1] or "") and "Age" in calls[1]
    assert r.replies[-1].template == "verify_complete"  # second time it falls through to the user check

    calls.clear()
    task = r.task
    task.facts["age"] = Fact(value="72", status="confirmed")
    task.current_question = None
    await env.store.save_task(task)
    await env.runtime.send(task.task_id, "we are finished now")
    assert len(calls) == 1  # nothing missing: no detour
    await env.close()
