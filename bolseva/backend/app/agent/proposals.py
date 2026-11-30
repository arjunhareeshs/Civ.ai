"""What the LLM is allowed to propose. It proposes; code decides.

There is no Submit, Pay, SendOTP or RunJS proposal. Submitting only happens through a
browser `touch` that the policy engine marks high-risk and the user approves.
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from ..tools.browser.schemas import BrowserCall, ExpectedState, ScriptId, Target
from .state import Procedure, Stage

QuestionKind = Literal["yes_no", "choice", "number", "free"]
HandoffKind = Literal["otp", "captcha", "upload", "payment", "login", "face_auth", "takeover"]
ResearchPurpose = Literal["official_process", "local_service", "status_check", "general_research"]


class AskUser(BaseModel):
    kind: Literal["ask_user"] = "ask_user"
    slot: str | None = None
    question_kind: QuestionKind = "free"
    text_en: str
    choices: list[str] = Field(default_factory=list)
    digits_len: int | None = None


class Research(BaseModel):
    kind: Literal["research"] = "research"
    service: str  # e.g. "old age pension", "income certificate"
    region: str | None = None  # state / district
    queries: list[str] = Field(default_factory=list, max_length=3)
    purpose: ResearchPurpose = "official_process"
    language: Literal["en", "ta"] = "en"
    refresh: bool = False  # ignore the knowledge cache


class Browser(BaseModel):
    kind: Literal["browser"] = "browser"
    call: BrowserCall


class RequestApproval(BaseModel):
    kind: Literal["request_approval"] = "request_approval"
    call: BrowserCall
    summary_en: str
    amount: str | None = None


class FactUpdate(BaseModel):
    name: str
    value: str


class UpdateFacts(BaseModel):
    kind: Literal["update_facts"] = "update_facts"
    updates: list[FactUpdate]


class Remember(BaseModel):
    """Save a non-sensitive fact about the user for future tasks. Always asks consent first."""

    kind: Literal["remember"] = "remember"
    key: str
    value: str


class Respond(BaseModel):
    """Just answer (status, explanation, eligibility) and wait for the user."""

    kind: Literal["respond"] = "respond"


class SwitchTask(BaseModel):
    """The user is talking about another task, or wants a new one."""

    kind: Literal["switch_task"] = "switch_task"
    task_id: str | None = None
    new_goal: str | None = None


class Wait(BaseModel):
    kind: Literal["wait"] = "wait"
    seconds: int = Field(ge=60, le=30 * 24 * 3600)
    reason_en: str


class Handoff(BaseModel):
    kind: Literal["handoff"] = "handoff"
    handoff_kind: HandoffKind
    reason_en: str = ""


class Complete(BaseModel):
    kind: Literal["complete"] = "complete"
    reference_id: str | None = None
    summary_en: str = ""


Proposal = Annotated[
    Union[AskUser, Research, Browser, RequestApproval, UpdateFacts, Remember, Respond, SwitchTask,
          Wait, Handoff, Complete],
    Field(discriminator="kind"),
]

_CALL = TypeAdapter(BrowserCall)


class Decision(BaseModel):
    proposal: Proposal
    say_en: str = ""
    say_target: str | None = None
    next_stage: Stage | None = None
    rationale_en: str = ""


def call_of(p) -> BrowserCall | None:
    if isinstance(p, Browser):
        return p.call
    if isinstance(p, RequestApproval):
        return p.call
    return None


def action_hash(call) -> str:
    """Binds an approval to one exact browser call. `expected` is commentary, not the action."""
    blob = json.dumps(call.model_dump(mode="json", exclude={"expected"}), sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


def proposal_hash(p: BaseModel) -> str:
    return hashlib.sha256(json.dumps(p.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Flat schema the LLM fills. Flat is far more reliable across providers than a union;
# code converts it into the typed Proposal and rejects anything malformed.
# ---------------------------------------------------------------------------

DecisionKind = Literal[
    "ask_user", "research", "browser", "request_approval", "update_facts", "remember",
    "respond", "switch_task", "wait", "handoff", "complete",
]


class DecisionOut(BaseModel):
    kind: DecisionKind = Field(..., description="The ONE step to take now")
    say_en: str = Field("", description="Short reply in English, under 15 words, no jargon")
    say_target: str | None = Field(None, description="The same reply in the user's language (Tamil script for 'ta')")
    next_stage: str | None = Field(None, description="Only if the stage should change")
    rationale_en: str = ""
    # ask_user
    slot: str | None = Field(None, description="Fact slot the answer fills, e.g. mobile_number")
    question_kind: QuestionKind | None = Field(None, description="yes_no|choice|number|free")
    text_en: str | None = Field(None, description="The question in plain words (ask_user); free-text answer (respond)")
    choices: list[str] = Field(default_factory=list, description="Options for yes_no/choice questions")
    digits_len: int | None = Field(None, description="If the answer must have exactly this many digits")
    # research
    service: str | None = Field(None, description="Plain words, e.g. 'old age pension' (required for research)")
    region: str | None = Field(None, description="Indian state or district, when the service is state-run")
    queries: list[str] = Field(default_factory=list, description="Up to 3 precise search queries")
    purpose: ResearchPurpose | None = Field(None, description="official_process|local_service|status_check|general_research")
    refresh: bool = False
    # browser / request_approval
    tool: str | None = Field(None, description="One browser tool: navigate|read|write|touch|press|wait_for_state|screenshot|run_script|scroll|back")
    url: str | None = Field(None, description="For navigate: the full URL from PROCEDURE or PAGE")
    target_kind: str | None = Field(None, description="How to find the element: role|label|text|placeholder|test_id")
    target_value: str | None = Field(None, description="The exact visible name/label/text from PAGE")
    target_role: str | None = Field(None, description="With target_kind=role: button|link|checkbox|radio|combobox|textbox|tab|option|switch|listbox|searchbox|spinbutton|heading|cell|row")
    touch_action: str | None = Field(None, description="click|check|uncheck|select")
    option: str | None = Field(None, description="For select: the visible option text (or a fact name via `fact`)")
    value: str | None = Field(None, description="Literal text to type; non-personal only, user data goes in `fact`")
    fact: str | None = Field(None, description="Name of a known fact to type or select; the system fills it securely")
    key: str | None = Field(None, description="Enter|Tab|Escape|ArrowDown|ArrowUp|PageDown|PageUp|Space")
    expect_url_change: bool = False
    expect_text: list[str] = Field(default_factory=list, description="Up to 5 texts that should appear if the action worked")
    script_id: str | None = Field(None, description="Reviewed page script, e.g. extract_visible_text, list_form_controls")
    profile: str | None = Field(None, description="navigate profile: interactive for forms, fast_read for reading pages")
    summary_en: str | None = Field(None, description="request_approval/complete: one line of what will happen or what finished")
    amount: str | None = Field(None, description="For payments only")
    # update_facts / remember
    updates: list[FactUpdate] = Field(default_factory=list)
    memory_key: str | None = None
    memory_value: str | None = None
    # switch_task
    task_id: str | None = Field(None, description="An existing task from OTHER_TASKS")
    new_goal: str | None = Field(None, description="The user's different request, in plain words")
    # wait / handoff / complete
    seconds: int | None = Field(None, description="How long to wait, minimum 60")
    reason_en: str | None = Field(None, description="wait/handoff/screenshot: why, in one short sentence")
    handoff_kind: HandoffKind | None = Field(None, description="otp|captcha|upload|payment|login|face_auth|takeover")
    reference_id: str | None = Field(None, description="complete: the reference number shown by the service, exactly as displayed")

    def _call(self) -> BrowserCall:
        t = self.tool
        target = None
        if self.target_value:
            target = Target(kind=self.target_kind or "text", value=self.target_value, role=self.target_role)
        raw: dict = {"tool": t}
        if t == "navigate":
            raw.update(url=self.url, profile=self.profile or "interactive")
        elif t == "read":
            raw.update(target=target)
        elif t == "write":
            raw.update(target=target, value=self.value, fact=self.fact)
        elif t == "touch":
            exp = ExpectedState(url_changes=self.expect_url_change, visible_text=self.expect_text[:5])
            raw.update(target=target, action=self.touch_action or "click", option=self.option or self.value,
                       fact=self.fact, expected=None if exp.is_empty() else exp)
        elif t == "press":
            raw.update(key=self.key or "Enter")
        elif t == "wait_for_state":
            raw.update(target=target, visible_text=(self.expect_text or [None])[0])
        elif t == "screenshot":
            raw.update(reason=self.reason_en if self.reason_en in ("user_review", "error", "visual_verification")
                       else "user_review")
        elif t == "run_script":
            raw.update(script_id=ScriptId(self.script_id or ""))
        return _CALL.validate_python({k: v for k, v in raw.items() if v is not None})

    def to_decision(self) -> Decision:
        """Raises ValueError if required fields for `kind` are missing or invalid."""
        k = self.kind
        try:
            if k == "ask_user":
                p = AskUser(slot=self.slot, question_kind=self.question_kind or "free",
                            text_en=self.text_en or self.say_en, choices=self.choices, digits_len=self.digits_len)
            elif k == "research":
                p = Research(service=self.service or "", region=self.region, queries=self.queries[:3],
                             purpose=self.purpose or "official_process", refresh=self.refresh)
                if not p.service:
                    raise ValueError("research needs a service")
            elif k == "browser":
                p = Browser(call=self._call())
            elif k == "request_approval":
                p = RequestApproval(call=self._call(), summary_en=self.summary_en or self.say_en, amount=self.amount)
            elif k == "update_facts":
                p = UpdateFacts(updates=self.updates)
            elif k == "remember":
                if not (self.memory_key and self.memory_value):
                    raise ValueError("remember needs memory_key and memory_value")
                p = Remember(key=self.memory_key, value=self.memory_value)
            elif k == "respond":
                p = Respond()
            elif k == "switch_task":
                if not (self.task_id or self.new_goal):
                    raise ValueError("switch_task needs task_id or new_goal")
                p = SwitchTask(task_id=self.task_id, new_goal=self.new_goal)
            elif k == "wait":
                p = Wait(seconds=self.seconds or 3600, reason_en=self.reason_en or "")
            elif k == "handoff":
                p = Handoff(handoff_kind=self.handoff_kind or "takeover", reason_en=self.reason_en or "")
            else:
                p = Complete(reference_id=self.reference_id, summary_en=self.summary_en or self.say_en)
            stage = Stage(self.next_stage) if self.next_stage else None
        except (ValidationError, ValueError, KeyError) as e:
            raise ValueError(f"malformed {k} proposal: {str(e)[:300]}") from e
        return Decision(proposal=p, say_en=self.say_en, say_target=self.say_target,
                        next_stage=stage, rationale_en=self.rationale_en)


class SlotUpdate(BaseModel):
    slot: str
    value: str


class Understanding(BaseModel):
    """Output of `understand`: utterance -> English + language-neutral slot values."""

    text_en: str
    intent: str = ""
    slot_updates: list[SlotUpdate] = Field(default_factory=list)
    answer_kind: Literal["answer", "yes", "no", "dont_know", "question", "new_goal", "other"] = "answer"
    confusion: bool = False
    confidence: float = 0.5
    distress: bool = False
    emergency: bool = False
    region: str | None = None  # state/district if mentioned


class ReplyText(BaseModel):
    text: str


class DigestOut(BaseModel):
    """What the LLM returns when turning research into a procedure (validated into Procedure)."""

    procedure: Procedure
