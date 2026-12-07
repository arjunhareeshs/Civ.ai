"""REST API over the fake environment (in-process ASGI, no network, no LLM)."""

from __future__ import annotations

import httpx

from app.agent.session import App
from app.api import create_api

from ..agent.fakes import make_env


async def test_session_flow_over_http(tmp_path):
    env = await make_env(tmp_path)
    api = create_api(App(env.runtime, env.sessions, env.deps, None), run_worker=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as c:
        s = (await c.post("/api/sessions", json={"user_id": "u1"})).json()
        sid = s["session_id"]
        assert s["replies"][0]["template"] == "greeting"
        r = None
        for text in ["I need an income certificate appointment", "9876543210", "yes", "Income certificate"]:
            r = (await c.post(f"/api/sessions/{sid}/messages", json={"text": text})).json()
        assert r["pending_approval"] and r["replies"][-1]["template"] == "approval_request"
        tid, appr = r["task_id"], r["pending_approval"]
        shot = (await c.get(f"/api/artifacts/{appr['screenshot_id']}"))
        assert shot.status_code == 200 and shot.content.startswith(b"\x89PNG")
        ok = (await c.post(f"/api/tasks/{tid}/approval",
                           json={"approval_id": appr["approval_id"], "approved": True})).json()
        assert ok["status"] == "done"
        task = (await c.get(f"/api/tasks/{tid}")).json()
        assert task["reference_id"] == "TKN-4521" and task["procedure"]["verified"]
        assert {a["kind"] for a in task["artifacts"]} >= {"procedure", "receipt_text"}
        tasks = (await c.get("/api/users/u1/tasks")).json()
        assert tasks[0]["reference_id"] == "TKN-4521"
        transcript = (await c.get(f"/api/sessions/{sid}/messages")).json()
        assert transcript[0]["role"] == "agent" and any(m["role"] == "user" for m in transcript)
        assert (await c.get(f"/api/sessions/{sid}")).json()["status"] == "active"
        assert (await c.post(f"/api/sessions/{sid}/end")).json()["summary"]
        conv = (await c.get(f"/api/sessions/{sid}")).json()
        assert conv["status"] == "completed" and conv["message_count"] >= 4 and "artifacts_dir" not in conv
        assert "transcript" in {a["kind"] for a in conv["artifacts"]}
        folders = list((tmp_path / "artifacts" / "u1" / "sessions" / "completed").glob(f"*/{sid}"))
        assert folders and (folders[0] / "manifest.json").exists()
        assert (await c.post(f"/api/sessions/{sid}/end")).status_code == 200  # ending twice is harmless
        assert (await c.get("/api/users/u1/sessions")).json()[0]["session_id"] == sid
        health = (await c.get("/api/health")).json()
        assert health["status"] == "ok" and health["db"] == "ok" and health["schema"] >= 1
        assert health["database"] in ("sqlite", "postgres")
        assert (await c.get("/")).status_code == 200
    await env.close()


async def test_new_conversation_does_not_resume_the_old_task(tmp_path):
    env = await make_env(tmp_path)
    api = create_api(App(env.runtime, env.sessions, env.deps, None), run_worker=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as c:
        sid = (await c.post("/api/sessions", json={"user_id": "u1"})).json()["session_id"]
        await c.post(f"/api/sessions/{sid}/messages", json={"text": "I need an income certificate appointment"})
        await c.post(f"/api/sessions/{sid}/end")
        again = (await c.post("/api/sessions", json={"user_id": "u1"})).json()
        assert again["resume_task_id"] and again["replies"][0]["template"] == "resume"  # default: offer to continue
        fresh = (await c.post("/api/sessions", json={"user_id": "u1", "resume": False})).json()
        assert fresh["resume_task_id"] is None and fresh["replies"][0]["template"] == "greeting"
        assert any(t["status"] != "done" for t in (await c.get("/api/users/u1/tasks")).json())  # task kept
    await env.close()


def test_old_page_is_shown_only_when_open_and_agreed():
    """Opening the app must not pop up the last task's browser before the user agrees to continue."""
    from types import SimpleNamespace

    from app.agent.state import BrowserObservation, Question, TaskState
    from app.api import show_open_page

    open_browser = SimpleNamespace(has_session=lambda tid: True)
    closed_browser = SimpleNamespace(has_session=lambda tid: False)
    t = TaskState(user_id="u1")
    assert not show_open_page(t, open_browser) and not show_open_page(None, open_browser)
    t.observation = BrowserObservation(url="https://x.gov.in/form")
    assert show_open_page(t, open_browser)
    assert not show_open_page(t, closed_browser)  # e.g. after a backend restart
    t.current_question = Question(kind="yes_no", purpose="resume", text_en="Shall we continue?")
    assert not show_open_page(t, open_browser)  # still only asking
