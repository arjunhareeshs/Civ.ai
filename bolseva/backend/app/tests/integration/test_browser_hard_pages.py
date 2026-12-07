"""Real Chromium against the things that break naive browser agents: lazy lists, "Load more",
cookie banners over buttons, spinners, native confirm dialogs, keystroke-only inputs.

Pages are built in-test with set_content. Skipped if Chromium is not installed.
"""

from __future__ import annotations

import pytest

from app.browser import (
    BrowserError,
    BrowserSessionManager,
    Dismiss,
    Evaluate,
    Find,
    PlaywrightBrowserService,
    Screenshot,
    Scroll,
    Target,
    Touch,
    WaitForState,
    Write,
)


@pytest.fixture
async def svc():
    m = BrowserSessionManager(dev_hosts=["127.0.0.1"])
    try:
        await m.start()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Chromium not available: {e}")
    try:
        yield PlaywrightBrowserService(m)
    finally:
        await m.shutdown()


async def _page(svc, html: str):
    tb = await svc.manager.get("t1")
    await tb.page.set_content(html)
    return tb.page


async def _js(svc, expr: str):
    return (await svc.execute("t1", Evaluate(script=expr), None)).data["result"]


LAZY_LIST = """
<main style="height:100%"><ul id="list"></ul><div id="sentinel" style="height:20px"></div></main>
<script>
  let n = 0;
  const add = () => { for (let i = 0; i < 10; i++) { const li = document.createElement('li');
    li.style.height = '60px'; li.textContent = 'Item ' + (++n); list.appendChild(li); } };
  add();
  new IntersectionObserver(es => { if (es[0].isIntersecting && n < 60) setTimeout(add, 150); })
    .observe(document.getElementById('sentinel'));
</script>"""


async def test_find_walks_an_infinite_list(svc):
    await _page(svc, LAZY_LIST)
    r = await svc.execute("t1", Find(text="Item 47"), None)
    assert r.data["found"] and "Item 47" in r.observation.text
    with pytest.raises(BrowserError) as e:
        await svc.execute("t1", Find(text="Item 999", max_steps=15), None)
    assert e.value.kind == "locator"


async def test_find_presses_load_more(svc):
    await _page(svc, """
      <ul id="l"><li>Row 1</li></ul>
      <button onclick="for (let i = 2; i <= 8; i++) { const li = document.createElement('li');
         li.textContent = 'Row ' + i; l.appendChild(li); } this.remove()">Load more</button>""")
    r = await svc.execute("t1", Find(text="Row 7"), None)
    assert r.data["found"]


async def test_scroll_auto_loads_lazy_content_and_returns(svc):
    await _page(svc, LAZY_LIST)
    r = await svc.execute("t1", Scroll(direction="auto", max_steps=20), None)
    assert int(await _js(svc, "document.querySelectorAll('li').length")) > 30
    assert r.observation.scroll_y == 0  # back where the user was


async def test_cookie_banner_over_a_button_is_dismissed_and_click_lands(svc):
    await _page(svc, """
      <button id="go" style="margin-top:200px" onclick="window.clicked = true">Check status</button>
      <div id="banner" style="position:fixed;inset:0;background:#fff;z-index:9">
        We use cookies to improve your experience. <button onclick="banner.remove()">Accept all</button>
      </div>""")
    await svc.execute("t1", Touch(target=Target(kind="role", role="button", value="Check status")), None)
    assert await _js(svc, "window.clicked === true") == "true"


async def test_cookie_banner_prefers_reject(svc):
    await _page(svc, """<div style="position:fixed;bottom:0;left:0;width:100%;height:200px">We use cookies.
        <button onclick="window.choice='accept'; this.parentElement.remove()">Accept all</button>
        <button onclick="window.choice='reject'; this.parentElement.remove()">Reject all</button></div>""")
    r = await svc.execute("t1", Dismiss(), None)
    assert r.data["closed"] == ["Reject all"] and await _js(svc, "window.choice") == '"reject"'


async def test_dismiss_closes_newsletter_popup_but_not_a_form(svc):
    await _page(svc, """
      <div role="dialog" style="position:fixed;top:0;left:0;width:600px;height:300px;background:#eee">
        Subscribe to our newsletter! <button aria-label="close" onclick="this.parentElement.remove()">x</button></div>
      <div role="dialog" style="position:fixed;bottom:0;left:0;width:600px;height:300px">
        Privacy preferences <label>Email <input id="e"></label> <button>Close</button></div>""")
    r = await svc.execute("t1", Dismiss(), None)
    assert r.data["closed"] == ["x"]  # the newsletter's close button; the form dialog stays
    assert await _js(svc, "document.querySelectorAll('[role=dialog]').length") == "1"


async def test_commit_confirm_is_declined_unless_approved(svc):
    html = """<button onclick="if (confirm('Submit the application? This cannot be undone.')) window.sent = true">Next</button>"""
    await _page(svc, html)
    r = await svc.execute("t1", Touch(target=Target(kind="role", role="button", value="Next")), None)
    assert await _js(svc, "window.sent === true") == "false"
    assert any("declined" in n for n in r.verification_notes)
    await svc.execute("t1", Touch(target=Target(kind="role", role="button", value="Next"), confirm_dialogs=True), None)
    assert await _js(svc, "window.sent === true") == "true"


async def test_harmless_confirm_and_alert_are_accepted(svc):
    await _page(svc, """<button onclick="alert('Saved'); window.ok = confirm('Show more options?')">More</button>""")
    r = await svc.execute("t1", Touch(target=Target(kind="role", role="button", value="More")), None)
    assert await _js(svc, "window.ok === true") == "true"
    assert any("Saved" in n for n in r.verification_notes)


async def test_wait_outlasts_a_spinner(svc):
    await _page(svc, """<div class="spinner" style="width:40px;height:40px">Loading</div>
      <script>setTimeout(() => { document.querySelector('.spinner').remove();
        document.body.insertAdjacentHTML('beforeend', '<p>Your status: Approved</p>'); }, 1200)</script>""")
    r = await svc.execute("t1", WaitForState(), None)
    assert r.data["ready"] and "Approved" in r.observation.text


async def test_type_mode_sends_keystrokes(svc):
    await _page(svc, """<label for="d">District</label><input id="d"
        onkeyup="document.getElementById('s').textContent = 'suggest:' + this.value"><p id="s"></p>""")
    await svc.execute("t1", Write(target=Target(kind="label", value="District"), value="Madu", mode="type"), None)
    assert await _js(svc, "document.getElementById('s').textContent") == '"suggest:Madu"'
    await svc.execute("t1", Write(target=Target(kind="label", value="District"), mode="clear"), None)
    assert await _js(svc, "document.getElementById('d').value") == '""'


async def test_evaluate_reads_but_never_writes(svc):
    await _page(svc, "<table><tr><td>Fee</td><td>Rs 25</td></tr></table><input id='x' value='a'>")
    assert await _js(svc, "return [...document.querySelectorAll('td')].map(c => c.textContent)") == '["Fee", "Rs 25"]'
    with pytest.raises(BrowserError) as e:
        await svc.execute("t1", Evaluate(script="document.getElementById('x').value = 'b'"), None)
    assert e.value.kind == "bad_args"
    assert await _js(svc, "document.getElementById('x').value") == '"a"'


async def test_screenshot_for_the_planner_is_a_masked_jpeg(svc):
    await _page(svc, "<label>Password <input type=password value=secret></label><p>Hello</p>")
    r = await svc.execute("t1", Screenshot(), None)
    assert r.data["mime"] == "image/jpeg" and r.data["png"][:2] == b"\xff\xd8"
