"""Browser-tool building blocks that need no browser: JS policy, change summaries, completeness."""

from __future__ import annotations

import pytest

from app.agent.loop import _completion_gaps, _describe_changes
from app.agent.state import BrowserObservation, Fact, FieldObs, InfoItem, Procedure, TaskState
from app.browser import build_observation, js_policy, js_wrap


@pytest.mark.parametrize("script", [
    "document.title",
    "return [...document.querySelectorAll('table tr')].map(r => r.innerText)",
    "document.querySelector('#fee').textContent.trim()",
    "location.href",
    "(() => document.images.length)()",
    "const rows = document.querySelectorAll('li'); return rows.length === 3",
])
def test_read_only_js_is_allowed(script):
    assert js_policy(script) is None


@pytest.mark.parametrize("script", [
    "document.querySelector('button').click()",
    "document.forms[0].submit()",
    "document.querySelector('#name').value = 'x'",
    "el.innerHTML += '<b>hi</b>'",
    "fetch('/api/apply', {method: 'POST'})",
    "document.cookie",
    "localStorage.getItem('token')",
    "location.href = 'https://evil.example'",
    "window.open('https://x')",
    "eval('1+1')",
    "document.querySelector('input[type=password]')",
    "el.setAttribute('disabled', '')",
    "el.dispatchEvent(new Event('change'))",
    "history.back()",
])
def test_acting_js_is_refused(script):
    assert js_policy(script) is not None


def test_js_wrap_shapes():
    assert js_wrap("document.title") == "() => (document.title)"
    assert js_wrap("const a = 1; return a").startswith("async () => {")
    assert js_wrap("() => 42") == "() => 42"


def _obs(**kw) -> BrowserObservation:
    return build_observation({"url": "https://x.gov.in/a", "title": "A", "heading": "Apply", **kw})


def test_describe_changes_reports_what_moved():
    before = _obs(fields=[{"label": "Name", "type": "text", "value": ""}])
    after = _obs(fields=[{"label": "Name", "type": "text", "value": "Lakshmi"},
                         {"label": "District", "type": "select", "value": ""}],
                 errors=["Name is required"])
    line = _describe_changes(before, after)
    assert "Name='Lakshmi'" in line and "new fields: District" in line and "NEW ERRORS" in line
    assert _describe_changes(before, before) == "nothing changed on the page"
    moved = build_observation({"url": "https://x.gov.in/b", "title": "B"})
    assert "address changed" in _describe_changes(before, moved)


def test_completion_gaps():
    t = TaskState(user_id="u")
    t.procedure = Procedure(service="s", required_info=[InfoItem(slot="name", label_en="Full name")])
    t.observation = BrowserObservation(url="https://x.gov.in", fields=[FieldObs(label="Name", type="text", required=True)],
                                       errors=["Name is required"])
    gaps = _completion_gaps(t)
    assert any("Full name" in g for g in gaps) and any("errors" in g for g in gaps) and any("empty" in g for g in gaps)
    t.facts["name"] = Fact(value="L", status="confirmed")
    t.observation = BrowserObservation(url="https://x.gov.in/done", text="Application submitted. Reference AB-1")
    assert _completion_gaps(t) == []
