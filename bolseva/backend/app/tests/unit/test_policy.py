"""Policy engine, risk, typed browser calls and verification."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import TypeAdapter, ValidationError

from app.agent.policies.engine import Limits, evaluate
from app.agent.policies.risk_engine import classify
from app.agent.proposals import Browser, Complete, Decision, DecisionOut, RequestApproval, action_hash
from app.agent.state import Approval, BrowserObservation, Fact, Stage, TaskState, utcnow
from app.agent.verification import check_step, completion_evidence, find_reference
from app.tools.browser.observer import build_observation
from app.tools.browser.schemas import BrowserCall, ExpectedState, Navigate, Target, Touch, Write

CALL = TypeAdapter(BrowserCall)


def task(**kw) -> TaskState:
    kw.setdefault("stage", Stage.BROWSER_STEP)
    return TaskState(user_id="u", **kw)


def d(call) -> Decision:
    return Decision(proposal=Browser(call=call))


def btn(name: str, role: str = "button") -> Touch:
    return Touch(target=Target(kind="role", role=role, value=name), action="click")


def test_typed_calls_reject_free_javascript_and_bad_input():
    with pytest.raises(ValidationError):
        CALL.validate_python({"tool": "run_script", "script_id": "document.cookie"})
    with pytest.raises(ValidationError):
        CALL.validate_python({"tool": "evaluate", "js": "alert(1)"})
    with pytest.raises(ValidationError):
        CALL.validate_python({"tool": "press", "key": "Control+A"})
    assert CALL.validate_python({"tool": "run_script", "script_id": "get_table_rows"}).script_id == "get_table_rows"


def test_submit_needs_matching_approval():
    t = task()
    call = btn("Submit application")
    assert evaluate(t, d(call), Limits()).outcome == "needs_approval"
    t.pending_approval = Approval(action_hash=action_hash(call), proposal=call.model_dump(mode="json"), summary_en="s",
                                  expires_at=utcnow() + timedelta(minutes=5), approved=True)
    assert evaluate(t, d(call), Limits()).outcome == "allow"
    assert evaluate(t, d(btn("Pay now")), Limits()).outcome == "needs_approval"  # bound to one action


def test_domains_facts_secrets_handoff_budget():
    t = task()
    v = evaluate(t, d(Navigate(url="https://someblog.example.com/")), Limits())
    assert v.outcome == "needs_approval" and v.approval_kind == "domain" and v.host == "someblog.example.com"
    assert evaluate(t, d(Navigate(url="http://10.1.2.3/")), Limits()).outcome == "deny"
    assert evaluate(t, d(Navigate(url="https://pension.example.gov.in/")), Limits()).outcome == "allow"
    w = Write(target=Target(kind="label", value="Aadhaar"), value="1234 5678 9012")
    assert "sensitive" in evaluate(t, d(w), Limits()).reason
    wf = Write(target=Target(kind="label", value="Name"), fact="applicant_name")
    assert evaluate(t, d(wf), Limits()).outcome == "deny"
    t.facts["applicant_name"] = Fact(value="Lakshmi", status="confirmed")
    assert evaluate(t, d(wf), Limits()).outcome == "allow"
    t.observation = BrowserObservation(flags=["otp"])
    v = evaluate(t, d(Write(target=Target(kind="label", value="Enter OTP"), value="1234")), Limits())
    assert v.outcome == "handoff" and v.handoff_kind == "otp"
    assert evaluate(t, d(CALL.validate_python({"tool": "read"})), Limits()).outcome == "allow"  # reading is fine
    t.budgets.llm_calls = 999
    assert "budget" in evaluate(t, d(btn("Next")), Limits()).reason


def test_request_approval_is_always_honoured():
    t = task()
    p = RequestApproval(call=btn("Next"), summary_en="go to next page")
    assert evaluate(t, Decision(proposal=p), Limits()).outcome == "needs_approval"


def test_complete_needs_evidence_after_submit():
    t = task(stage=Stage.VERIFY_COMPLETION, submitted=True)
    dec = Decision(proposal=Complete(reference_id="FAKE-1"))
    assert evaluate(t, dec, Limits()).outcome == "deny"
    t.observation = BrowserObservation(text="Submitted successfully. Reference number: FAKE-1")
    assert evaluate(t, dec, Limits()).outcome == "allow"


def test_risk_link_vs_button_and_tamil():
    obs = BrowserObservation(links=["Apply for old age pension"])
    assert classify(btn("Apply for old age pension", "link"), obs) == "low"
    assert classify(btn("Apply for old age pension"), obs) == "high"
    assert classify(btn("சமர்ப்பி"), obs) == "high"
    assert classify(btn("Next"), obs) == "low"
    for name in ("Get OTP", "Send OTP", "Login", "Sign in", "Verify"):  # these message a real phone
        assert classify(btn(name), obs) == "high", name


def test_decision_out_conversion():
    dec = DecisionOut(kind="browser", tool="touch", target_kind="role", target_role="button", target_value="Go",
                      touch_action="click", expect_text=["Done"]).to_decision()
    assert dec.proposal.call.expected.visible_text == ["Done"]
    assert DecisionOut(kind="research", service="ration card").to_decision().proposal.service == "ration card"
    for bad in (DecisionOut(kind="research"), DecisionOut(kind="browser", tool="write"),
                DecisionOut(kind="browser", tool="run_script", script_id="steal"),
                DecisionOut(kind="switch_task"), DecisionOut(kind="ask_user", text_en="x", next_stage="nope")):
        with pytest.raises(ValueError):
            bad.to_decision()


def test_observation_masks_flags_and_verification():
    obs = build_observation({
        "url": "https://x.gov.in/otp", "heading": "Verify",
        "fields": [{"label": "Aadhaar number", "type": "text", "value": "123456789012"},
                   {"label": "Password", "type": "password", "value": "****"}],
        "text": "Enter the OTP sent to your phone.", "probe": {"captcha": True},
    })
    assert obs.fields[0].value == "********9012" and {"otp", "captcha"} <= set(obs.flags)
    assert find_reference("Application number: OAP-4521.") == "OAP-4521"
    assert completion_evidence(build_observation({"text": "Booked successfully. Token number: TKN-77"})) == "TKN-77"
    before = build_observation({"url": "u", "text": "form"})
    after = build_observation({"url": "u", "text": "form", "errors": ["Age must be 60+"]})
    assert not check_step(btn("Submit"), before, after).ok
    nav = check_step(Navigate(url="https://x.gov.in"), before, before)
    assert not nav.ok and "no visible effect" in nav.notes[0]
    assert not check_step(btn("Go"), before, build_observation({"url": "v"}), ["expected text 'Done' did not appear"]).ok
    assert ExpectedState().is_empty()


def test_long_replies_are_shortened_not_dropped():
    from app.agent.nodes.output import MAX_SENTENCE_WORDS, _shorten, _valid
    text = ("The listed pension services are old age pension, widow pension, deserted woman pension, "
            "unmarried women pension, farmer pension, and differently abled pension. Shall I help you apply?")
    assert not _valid(text, "en")
    short = _shorten(text)
    assert _valid(short, "en") and "old age pension" in short and "Shall I help you apply?" in short
    assert all(len(x.split()) <= MAX_SENTENCE_WORDS for x in short.split(". "))


def test_repeated_reply_is_rejected_so_the_planner_moves_on():
    """The planner said 'you can change it online on UIDAI' again and again instead of acting."""
    from app.agent.nodes.reasoning import _already_said
    from app.agent.state import TaskState, Turn

    t = TaskState(user_id="u1")
    t.recent_turns = [Turn(role="user", text_en="help me change my address"),
                      Turn(role="agent", text_en="You can change your address online through the UIDAI website.")]
    assert _already_said(t, "You can change your address online on the UIDAI website.")
    assert not _already_said(t, "Opening the official address update page now.")
    assert not _already_said(t, "Okay.")  # short acknowledgements may repeat


def test_same_question_is_not_asked_a_third_time():
    """'Please enter your 12-digit Aadhaar number' was asked again and again while the user asked
    to see the browser; after two unanswered asks the planner must respond to what was said."""
    from app.agent.nodes.reasoning import _no_progress
    from app.agent.proposals import AskUser, Decision
    from app.agent.state import Question, TaskState

    t = TaskState(user_id="u1")
    ask = Decision(proposal=AskUser(slot="aadhaar_number", question_kind="number", text_en="Your Aadhaar number?"),
                   say_en="Please enter your 12-digit Aadhaar number.")
    assert _no_progress(t, ask) is None  # first time: fine
    t.current_question = Question(slot="aadhaar_number", kind="number", text_en="?", purpose="slot", attempts=0)
    assert _no_progress(t, ask) is None  # asking once more after one miss: fine
    t.current_question.attempts = 1
    assert _no_progress(t, ask) == "question already asked twice"
    other = Decision(proposal=AskUser(slot="district", text_en="Which district?"), say_en="Which district?")
    assert _no_progress(t, other) is None  # a different question is fine


def test_login_step_says_which_box_and_button():
    """The user said 'I don't know how to log in': tell them the box and the button from the real page."""
    from app.agent.nodes.acting import _on_screen_steps
    from app.agent.state import BrowserObservation, FieldObs
    from app.agent.templates import render

    obs = BrowserObservation(url="https://portal.gov.in/login", fields=[
        FieldObs(label="Enter Number", type="text"), FieldObs(label="Captcha", type="text")],
        buttons=["Help", "Login With OTP"])
    m = _on_screen_steps(obs)
    assert m.template == "handoff_steps" and m.params == {"field": "Enter Number", "button": "Login With OTP"}
    assert "'Enter Number'" in render(m.template, "ta", **m.params)
    assert _on_screen_steps(BrowserObservation(url="x")) is None


def test_completion_needs_evidence():
    """'Done' after a submission needs a success message or a reference shown on the page."""
    from app.agent.nodes.reasoning import _no_progress
    from app.agent.proposals import Complete, Decision
    from app.agent.state import BrowserObservation, TaskState

    t = TaskState(user_id="u1")
    done = Decision(proposal=Complete(summary_en="done"), say_en="Done.")
    assert _no_progress(t, done) is None  # information-only task: fine
    t.submitted = True
    t.observation = BrowserObservation(url="https://x.gov.in/form", text="Please fill all fields")
    assert _no_progress(t, done) == "completion without evidence"
    made_up = Decision(proposal=Complete(summary_en="done", reference_id="ABC123"), say_en="Done.")
    assert _no_progress(t, made_up) == "reference not on the page"
    t.observation = BrowserObservation(url="https://x.gov.in/ok", text="Application submitted successfully. Reference No: ABC123")
    assert _no_progress(t, made_up) is None
