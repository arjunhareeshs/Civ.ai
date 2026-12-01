"""Typed task state (persisted) and graph state (one invocation).

TaskState is small and JSON-serialisable; it is saved after every step. Big things
(screenshots, full history, secrets) live outside it and are referenced by id.
"""

from __future__ import annotations

import operator
import uuid
from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

Lang = Literal["en", "ta"]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex


class Status(StrEnum):
    RUNNING = "running"
    WAITING_USER = "waiting_user"
    WAITING_EXTERNAL = "waiting_external"
    SCHEDULED = "scheduled"
    DONE = "done"
    FAILED = "failed"
    NEEDS_HUMAN = "needs_human"


class Stage(StrEnum):
    UNDERSTAND_REQUEST = "understand_request"
    IDENTIFY_TYPE = "identify_type"
    CHECK_ELIGIBILITY = "check_eligibility_and_channel"
    COLLECT_INFORMATION = "collect_information"
    RESEARCH = "research_official_process"
    BROWSER_STEP = "guided_browser_step"
    AWAITING_USER_INPUT = "awaiting_user_input"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    VERIFY_COMPLETION = "verify_completion"
    COMPLETED = "completed"
    NEEDS_HUMAN_VISIT = "needs_human_visit"


DEFAULT_ROUTE = [
    Stage.UNDERSTAND_REQUEST,
    Stage.COLLECT_INFORMATION,
    Stage.RESEARCH,
    Stage.BROWSER_STEP,
    Stage.VERIFY_COMPLETION,
]


class Fact(BaseModel):
    value: str | None = None
    secret_ref: str | None = None  # secret://... handle; the real value is only in the vault
    display: str | None = None  # masked form for prompts/UI, e.g. ********9012
    status: Literal["unknown", "needed", "asked", "pending_readback", "confirmed"] = "unknown"
    source: Literal["user", "page", "research", "agent"] = "user"
    turn: int = 0
    depends_on: list[str] = Field(default_factory=list)

    def shown(self) -> str:
        return self.display if self.secret_ref else (self.value or "")


class Question(BaseModel):
    id: str = Field(default_factory=new_id)
    slot: str | None = None
    kind: Literal["yes_no", "choice", "number", "free"] = "free"
    text_en: str
    text_target: str | None = None
    choices: list[str] = Field(default_factory=list)
    digits_len: int | None = None
    attempts: int = 0
    purpose: Literal["slot", "readback", "resume", "budget", "consent", "generic"] = "slot"
    pending_memory: dict[str, str] | None = None  # for purpose=consent: {key, value}
    ask_kind: Literal["yes_no", "choice", "number", "free"] | None = None  # readback: how to re-ask on "no"
    # A number said in pieces ("98765 ... 43 ... 210"): the digits so far, kept in the vault.
    partial_ref: str | None = None


class LangState(BaseModel):
    user_pref: Lang = "en"
    detected: Lang = "en"
    script: Literal["tamil", "latin", "mixed"] = "latin"
    confidence: float = 0.5
    mixed: bool = False
    locked: bool = False  # user explicitly chose a language; auto-detect stops changing it


class Turn(BaseModel):
    role: Literal["user", "agent"]
    text_en: str
    text_original: str | None = None
    lang: Lang = "en"
    turn: int = 0


class FieldObs(BaseModel):
    label: str
    type: str = "text"
    value: str = ""  # already masked if sensitive
    required: bool = False
    options: list[str] = Field(default_factory=list)


class BrowserObservation(BaseModel):
    url: str = ""
    title: str = ""
    heading: str = ""
    fields: list[FieldObs] = Field(default_factory=list)
    buttons: list[str] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    text: str = ""  # visible text excerpt; UNTRUSTED
    flags: list[str] = Field(default_factory=list)  # otp, captcha, payment, login, face_auth, upload
    dialogs: list[str] = Field(default_factory=list)  # open modals / consent banners
    tables: list[list[list[str]]] = Field(default_factory=list)
    tabs: int = 1
    page_hash: str = ""


class Approval(BaseModel):
    approval_id: str = Field(default_factory=new_id)
    kind: Literal["action", "domain"] = "action"
    host: str | None = None  # for kind=domain
    screenshot_id: str | None = None  # masked screenshot for the user/family to review
    action_hash: str
    proposal: dict[str, Any]
    summary_en: str
    details: str = ""
    amount: str | None = None
    page_hash: str = ""
    expires_at: datetime
    approved: bool = False


class Handoff(BaseModel):
    kind: Literal["otp", "captcha", "upload", "payment", "login", "face_auth", "takeover"]
    reason_en: str = ""
    since: datetime = Field(default_factory=utcnow)
    page_hash: str = ""


class Progress(BaseModel):
    region_nudged: bool = False  # asked once to learn the state before research
    steps_in_stage: int = 0
    no_progress_count: int = 0
    last_fact_turn: int = 0
    recent_proposal_hashes: list[str] = Field(default_factory=list)
    dont_know_count: int = 0
    repeat_question_count: int = 0
    locator_failures: int = 0
    denials: int = 0
    stt_failures: int = 0
    budget_extensions: int = 0


class StuckState(BaseModel):
    level: int = 0
    reason: str = ""


class Budgets(BaseModel):
    turns: int = 0
    llm_calls: int = 0
    browser_actions: int = 0
    research_calls: int = 0
    vision_calls: int = 0


class Source(BaseModel):
    url: str
    title: str = ""
    snippet: str = ""
    official: bool = False
    score: float = 0.0


class Citation(BaseModel):
    """One fact source: which official page backs a procedure step."""

    id: str  # c1, c2 ... (stable within a procedure)
    url: str
    title: str = ""
    excerpt: str = ""
    retrieved_at: datetime = Field(default_factory=utcnow)
    content_hash: str = ""
    official: bool = False


class InfoItem(BaseModel):
    """A piece of information the service needs from the user."""

    slot: str  # snake_case fact name, e.g. "ration_card_no"
    label_en: str
    kind: Literal["yes_no", "choice", "number", "free"] = "free"
    digits_len: int | None = None
    choices: list[str] = Field(default_factory=list)
    sensitive: bool = False  # never spoken back in full; stored in the vault
    form_labels: list[str] = Field(default_factory=list)  # labels this value goes into on web forms


class ProcedureStep(BaseModel):
    n: int
    text_en: str
    channel: Literal["online", "offline", "phone", "sms", "app"] = "online"
    url: str | None = None
    citations: list[str] = Field(default_factory=list)  # Citation ids


class Procedure(BaseModel):
    """How a service works, built from official sources at runtime. No service is hardcoded."""

    service: str  # human name, e.g. "Old age pension"
    service_key: str = ""  # slug used for the knowledge cache
    region: str | None = None
    summary_en: str = ""
    eligibility: list[str] = Field(default_factory=list)
    documents: list[str] = Field(default_factory=list)
    required_info: list[InfoItem] = Field(default_factory=list)
    steps: list[ProcedureStep] = Field(default_factory=list)
    official_url: str | None = None
    helpline: str | None = None
    fees: str | None = None
    can_do_online: bool = True
    blockers: list[str] = Field(default_factory=list)  # otp, biometric, office_visit, payment...
    citations: list[Citation] = Field(default_factory=list)
    confidence: float = 0.5
    verified: bool = False  # passed the citation verifier
    notes: list[str] = Field(default_factory=list)  # verifier warnings


class TaskState(BaseModel):
    task_id: str = Field(default_factory=new_id)
    user_id: str
    session_id: str | None = None
    conversation_id: str | None = None
    service: str | None = None
    region: str | None = None
    procedure: Procedure | None = None
    approved_domains: list[str] = Field(default_factory=list)  # non-official hosts the user OK'd
    artifact_ids: list[str] = Field(default_factory=list)
    status: Status = Status.RUNNING
    stage: Stage = Stage.UNDERSTAND_REQUEST
    route: list[Stage] = Field(default_factory=lambda: list(DEFAULT_ROUTE))
    stage_history: list[str] = Field(default_factory=list)
    goal_en: str = ""
    goal_original: str = ""
    facts: dict[str, Fact] = Field(default_factory=dict)
    current_question: Question | None = None
    lang: LangState = Field(default_factory=LangState)
    summary: str = ""
    notes: list[str] = Field(default_factory=list)  # compressed older user turns
    recent_turns: list[Turn] = Field(default_factory=list)
    turn_no: int = 0
    observation: BrowserObservation | None = None
    sources: list[Source] = Field(default_factory=list)
    pending_approval: Approval | None = None
    pending_handoff: Handoff | None = None
    control: Literal["agent", "user"] = "agent"
    progress: Progress = Field(default_factory=Progress)
    stuck: StuckState = Field(default_factory=StuckState)
    budgets: Budgets = Field(default_factory=Budgets)
    action_seq: int = 0
    submitted: bool = False  # a high-risk action (submit/pay) has been executed
    reference_id: str | None = None
    last_error: str | None = None
    # Evidence of the last browser action: {tool, target, outcome: progressed|no_change|error, url, errors}
    checkpoint: dict | None = None
    last_event_id: str | None = None  # makes ingest idempotent when an event is replayed after a crash
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    def set_stage(self, stage: Stage) -> None:
        if stage != self.stage:
            self.stage_history.append(self.stage.value)
            self.stage = stage
            self.progress.steps_in_stage = 0
            self.stuck = StuckState()


EventKind = Literal[
    "user_message",  # user said/typed something
    "approval",  # explicit approve/reject from the UI
    "timer",  # scheduled job fired (payload.reason: follow_up, reminder, retry)
    "continue",  # keep working after an invocation hit its step cap
    "external_status",
    "resume_after_crash",
    "silence",  # voice layer: payload.seconds
    "handoff_done",  # user finished an OTP/captcha step and handed control back
]


class Event(BaseModel):
    event_id: str = Field(default_factory=new_id)
    task_id: str
    kind: EventKind
    text: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)


class OutMessage(BaseModel):
    """Something to say. Either a fixed template (critical messages) or LLM text."""

    kind: Literal["say", "question", "approval", "handoff", "info", "error"] = "say"
    template: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    # Overrides for the stored/LLM-visible form, e.g. a read-back is SPOKEN in full to the
    # user but logged as "******3067" in the transcript, recent turns and events.
    log_params: dict[str, Any] = Field(default_factory=dict)
    say_en: str | None = None
    say_target: str | None = None
    choices: list[str] = Field(default_factory=list)  # shown as tap buttons


class Reply(BaseModel):
    text: str
    text_en: str
    lang: Lang
    kind: str
    template: str | None = None
    choices: list[str] = Field(default_factory=list)


class GraphState(TypedDict, total=False):
    task: TaskState
    event: Event
    understanding: Any
    decision: Any
    verdict: Any
    result: Any
    before: Any  # observation before the action, for verify
    packet: Any
    assist: str | None
    outbox: Annotated[list[OutMessage], operator.add]
    replies: list[Reply]
    inner_steps: int
    started: float
    route: str
    secrets_in_turn: list[dict[str, str]]  # [{kind, ref, masked}] vaulted at ingest this turn
    switch: dict[str, Any] | None  # {"task_id": ...} or {"new_goal": "..."} for the session runtime
    memory: Any  # MemoryContext for the packet
