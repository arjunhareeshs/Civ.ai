"""Real Chromium (Playwright) against a local mock site built from a fixture SiteSpec.

The LLM is still the generic fake planner. Skipped if Chromium is not installed
(`uv run playwright install chromium`).
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from app.agent.state import Status
from app.browser import BrowserError
from app.live_view import LiveView
from app.browser import Navigate, Read, Target, Touch, Write
from app.browser import PlaywrightBrowserService
from app.browser import BrowserSessionManager
from app.tests.mock_site import MockSite
from app.tests.site_spec import SiteSpec

from ..agent.fakes import FakeLLM, generic_planner, load_fixtures, make_env

AADHAAR = "234567890124"


async def _manager(**kw) -> BrowserSessionManager:
    m = BrowserSessionManager(dev_hosts=["127.0.0.1"], **kw)
    try:
        await m.start()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Chromium not available: {e}")
    return m


def _fixtures_for(site: MockSite, name: str) -> dict:
    fx = copy.deepcopy(load_fixtures())
    proc = fx[name]["procedure"]
    proc["official_url"] = site.base_url + "/"
    for s in proc["steps"]:
        if s.get("url"):
            s["url"] = site.base_url + "/"
    return fx


async def test_pension_application_in_real_browser(tmp_path):
    spec = SiteSpec.model_validate(load_fixtures()["old_age_pension"]["site"])
    with MockSite(spec) as site:
        manager = await _manager()
        fx = _fixtures_for(site, "old_age_pension")
        env = await make_env(tmp_path, llm=FakeLLM(generic_planner(fx), fx),
                             browser=PlaywrightBrowserService(manager), dev_hosts=["127.0.0.1"])
        try:
            sid = (await env.sessions.start("u1")).session.session_id
            r = None
            for line in ["I want to apply for old age pension", "Lakshmi Devi", "72", "yes", "Madurai",
                         f"{AADHAAR[:4]} {AADHAAR[4:8]} {AADHAAR[8:]}", "yes"]:
                r = await env.sessions.say(sid, line)
            assert r.replies[-1].template == "approval_request", r.task.last_error
            assert "Aadhaar number: ********0124" in r.text[-1]  # masked in the observation too
            assert site.submissions == []
            r = await env.sessions.say(sid, "yes")
            assert r.task.status == Status.DONE, r.task.last_error
            assert r.task.reference_id == "OAP-4521"
            assert site.submissions == [{"name": "Lakshmi Devi", "age": "72", "district": "Madurai",
                                         "aadhaar": AADHAAR}]
            shots = await env.deps.memory.artifacts.list(task_id=r.task.task_id, kind="review_screenshot")
            _, png = await env.deps.memory.artifacts.get(shots[0]["artifact_id"])
            assert png.startswith(b"\x89PNG")
        finally:
            await manager.shutdown()
            await env.close()


async def test_guards_profiles_and_errors(tmp_path):
    spec = SiteSpec.model_validate(load_fixtures()["certificate_appointment"]["site"])
    with MockSite(spec) as site:
        manager = await _manager()
        svc = PlaywrightBrowserService(manager)
        try:
            r = await svc.execute("t1", Navigate(url=site.base_url + "/"), None)
            assert r.observation.heading == "Citizen service centre" and "Book appointment" in r.observation.links
            r = await svc.execute("t1", Navigate(url=site.base_url + "/", profile="fast_read"), None)
            assert r.observation.heading == "Citizen service centre"  # images/fonts blocked, text intact
            with pytest.raises(BrowserError) as e:
                await svc.execute("t1", Touch(target=Target(kind="role", role="button", value="Nope")), None)
            assert e.value.kind == "locator"
            r = await svc.execute("t1", Touch(target=Target(kind="role", role="link", value="Book appointment"),
                                              action="click"), None)
            assert [f.label for f in r.observation.fields] == ["Mobile number", "Certificate type"]
            r = await svc.execute("t1", Touch(target=Target(kind="role", role="button", value="Book appointment")), None)
            assert r.observation.errors  # the browser's own required-field messages are read back
            await svc.execute("t1", Write(target=Target(kind="label", value="Mobile number"), value="123"), None)
            await svc.execute("t1", Touch(target=Target(kind="label", value="Certificate type"), action="select",
                                          option="Income certificate"), None)
            r = await svc.execute("t1", Touch(target=Target(kind="role", role="button", value="Book appointment")), None)
            assert "Enter a 10 digit mobile number" in r.observation.errors  # server-side error shown
            assert any(e.startswith("400 ") for e in r.network.http_errors)  # and the 400 is recorded
            with pytest.raises(BrowserError) as e:
                await svc.execute("t1", Navigate(url="https://evil.example/"), None)
            assert e.value.kind == "blocked"
        finally:
            await manager.shutdown()


async def test_live_view_frames_and_control_lock(tmp_path):
    spec = SiteSpec.model_validate(load_fixtures()["old_age_pension"]["site"])
    with MockSite(spec) as site:
        manager = await _manager()
        svc = PlaywrightBrowserService(manager)
        try:
            await svc.execute("t1", Navigate(url=site.base_url + "/apply"), None)
            view = LiveView(manager, "t1")
            await view.start()
            async with view.subscribe() as q:
                frame = await asyncio.wait_for(q.get(), 10)
            assert frame[:2] == b"\xff\xd8"  # JPEG
            assert view.control == "user"  # co-pilot default: human has primary control
            await manager.peek("t1").page.get_by_label("Applicant name").click()
            await view.user_input({"type": "text", "text": "Lakshmi"})
            # Right-click also works cleanly without handover lockouts
            rc = await view.user_input({"type": "click", "x": 0.1, "y": 0.1, "button": "right"})
            assert rc["ack"] == "click" and rc["button"] == "right"
            # AI can seamlessly act under lock without raising BrowserError("control") and leaves user in co-pilot
            obs_res = await svc.execute("t1", Read(), None)
            assert obs_res.observation.fields[0].value == "Lakshmi"
            assert view.control == "user"
            with pytest.raises(ValueError):
                await view.user_input({"type": "key", "key": "Control+A"})
            await view.stop()
        finally:
            await manager.shutdown()


async def test_takeover_reports_focus_and_refuses_blind_typing():
    """The user taps a box in the live view: the app learns which box has focus, gets a receipt for
    what was typed, and an error (not silence) when nothing is selected. Values are never echoed."""
    manager = BrowserSessionManager(headless=True, dev_hosts=["127.0.0.1"])
    try:
        view = LiveView(manager, "focus-test")
        await view.start()
        tb = await manager.get("focus-test")
        await tb.page.set_content('<label for="otp">Enter OTP</label>'
                                  '<input id="otp" style="position:absolute;left:0;top:100px;width:400px;height:40px">')
        tb.control = "user"
        with pytest.raises(ValueError, match="Tap the box"):
            await view.user_input({"type": "text", "text": "123456"})
        w, h = manager.viewport
        ack = await view.user_input({"type": "click", "x": 200 / w, "y": 120 / h})
        assert ack["focus"]["editable"] and ack["focus"]["label"] == "Enter OTP"
        ack = await view.user_input({"type": "text", "text": "123456"})
        assert ack == {"ack": "text", "chars": 6, "focus": ack["focus"]} and "123456" not in str(ack)
        assert await tb.page.input_value("#otp") == "123456"
    finally:
        await manager.shutdown()
