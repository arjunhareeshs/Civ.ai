from __future__ import annotations

# --- tools/registry.py ---
"""Tool catalogue and shared result types. Every external effect goes through a registered tool."""


from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

ErrorKind = Literal["locator", "timeout", "site_down", "blocked", "control", "unavailable",
                    "quota", "bad_args", "other"]


class ToolError(Exception):
    def __init__(self, kind: ErrorKind, message: str):
        super().__init__(message)
        self.kind = kind


class NetworkSummary(BaseModel):
    failed_requests: list[str] = Field(default_factory=list)
    http_errors: list[str] = Field(default_factory=list)  # "500 https://..."
    page_errors: list[str] = Field(default_factory=list)


class ToolResult(BaseModel):
    ok: bool
    status: Literal["ok", "error", "unknown"] = "ok"
    error: str | None = None
    error_kind: ErrorKind | None = None
    observation: Any = None  # BrowserObservation
    network: NetworkSummary | None = None
    verification_notes: list[str] = Field(default_factory=list)
    artifact_ids: list[str] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict)
    replayed: bool = False


@dataclass
class ToolCall:
    task_id: str
    args: dict[str, Any]
    secret_value: str | None = None


Handler = Callable[[ToolCall], Awaitable[ToolResult]]


@dataclass
class ToolSpec:
    name: str
    description: str
    risk: Literal["low", "medium", "high"]
    handler: Handler
    capabilities: list[str] = field(default_factory=list)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name} already registered")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolError("unavailable", f"no tool named {name}") from None

    def names(self) -> list[str]:
        return sorted(self._tools)

    def by_capability(self, capability: str) -> list[ToolSpec]:
        return [t for t in self._tools.values() if capability in t.capabilities]

# --- agent/state.py ---
"""Typed task state (persisted) and graph state (one invocation).

TaskState is small and JSON-serialisable; it is saved after every step. Big things
(screenshots, full history, secrets) live outside it and are referenced by id.
"""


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
    sensitive: bool = False
    partial_digits: str = ""
    attempts: int = 0
    purpose: Literal["slot", "readback", "resume", "budget", "consent", "reuse", "verify_complete", "generic"] = "slot"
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
    scroll_y: int = 0
    scroll_height: int = 0
    viewport_height: int = 0
    scroll_pct: int = 0
    can_scroll_up: bool = False
    can_scroll_down: bool = False
    elements: list[str] = Field(default_factory=list)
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


HandoffKind = Literal["otp", "captcha", "upload", "payment", "login", "face_auth", "takeover"]


class Handoff(BaseModel):
    kind: HandoffKind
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
    last_question_key: str = ""
    asked_counts: dict[str, int] = Field(default_factory=dict)
    repeat_user_count: int = 0
    last_user_norm: str = ""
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
    control: Literal["agent", "user"] = "user"
    progress: Progress = Field(default_factory=Progress)
    stuck: StuckState = Field(default_factory=StuckState)
    budgets: Budgets = Field(default_factory=Budgets)
    action_seq: int = 0
    step_trace: list[dict[str, Any]] = Field(default_factory=list)
    recent_agent_replies: list[str] = Field(default_factory=list)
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


ReActRoute = Literal["reason", "act", "observe", "next", "finish", "end"]


class ReActState(TypedDict, total=False):
    """Per-turn state of the LangGraph ReAct loop in ``loop.py``.

    intake -> (reason -> act -> observe)* -> finish. ``TaskState`` is the durable record
    (saved by ``_finish``); everything else here is scratch for one turn and is never persisted,
    so the graph runs without a checkpointer.
    """

    task: TaskState
    event: Event
    lang: Lang
    safe_text: str  # user text after privacy protection
    first_msg: str  # message fed to the first REASON step
    mem_ctx: Any  # MemoryContext gathered once per turn
    step_messages: list[Any]  # llm.Message trace of tool calls/results within this turn
    assist: str | None  # one-shot steering hint for the next REASON step
    last_tool_sig: tuple[str, str, str, str] | None  # duplicate-tool-call guard (back-to-back)
    tool_sigs: list[tuple[str, str, str, str]]  # every tool call this turn (catches A->B->A loops)
    step_idx: int  # ReAct iterations used this turn
    max_steps: int  # per-turn cap, from Settings.agent_max_steps
    plan: Any  # PlanOut chosen by REASON, executed by ACT
    tool_result: Any  # ToolResult produced by ACT, inspected by OBSERVE
    obs_before: Any  # BrowserObservation before ACT, for the CHANGES line
    images: list[Any]  # llm.Image list the planner looks at on step `images_step`
    images_step: int
    visual_misses: int  # element-not-found failures this turn (2 -> automatic screenshot)
    auto_shot: bool  # an automatic screenshot was already taken this turn
    completeness_checked: bool  # the completeness gate already sent the planner back once
    replies: Annotated[list[Reply], operator.add]  # nodes append; reducer concatenates
    route: ReActRoute  # where the last node wants to go next
    result: Any  # TurnResult once the turn is finished

# --- agent/state_machine.py ---
"""Optimistic stage transition table. Keeps terminal boundaries while letting the agent act directly."""



S = Stage

_ACTIVE_STAGES = frozenset({
    S.UNDERSTAND_REQUEST,
    S.IDENTIFY_TYPE,
    S.CHECK_ELIGIBILITY,
    S.COLLECT_INFORMATION,
    S.RESEARCH,
    S.BROWSER_STEP,
    S.AWAITING_USER_INPUT,
    S.AWAITING_CONFIRMATION,
    S.VERIFY_COMPLETION,
})

TRANSITIONS: dict[Stage, frozenset[Stage]] = {
    S.UNDERSTAND_REQUEST: _ACTIVE_STAGES | {S.COMPLETED},
    S.IDENTIFY_TYPE: _ACTIVE_STAGES | {S.COMPLETED},
    S.CHECK_ELIGIBILITY: _ACTIVE_STAGES | {S.COMPLETED},
    S.COLLECT_INFORMATION: _ACTIVE_STAGES | {S.COMPLETED},
    S.RESEARCH: _ACTIVE_STAGES | {S.COMPLETED},
    S.BROWSER_STEP: _ACTIVE_STAGES | {S.COMPLETED},
    S.AWAITING_USER_INPUT: _ACTIVE_STAGES | {S.COMPLETED},
    S.AWAITING_CONFIRMATION: _ACTIVE_STAGES | {S.COMPLETED},
    S.VERIFY_COMPLETION: frozenset({S.COMPLETED, S.BROWSER_STEP, S.COLLECT_INFORMATION, S.RESEARCH, S.AWAITING_USER_INPUT}),
    S.COMPLETED: frozenset(),
    S.NEEDS_HUMAN_VISIT: frozenset({S.COLLECT_INFORMATION, S.RESEARCH, S.BROWSER_STEP}),
}

# Any live stage may escalate to a human visit.
_TERMINAL = {S.COMPLETED, S.NEEDS_HUMAN_VISIT}


def can_transition(src: Stage, dst: Stage) -> bool:
    if src == dst:
        return True
    if dst == S.NEEDS_HUMAN_VISIT and src not in _TERMINAL:
        return True
    return dst in TRANSITIONS[src]


def allowed_next(src: Stage) -> list[str]:
    nxt = set(TRANSITIONS[src])
    if src not in _TERMINAL:
        nxt.add(S.NEEDS_HUMAN_VISIT)
    return sorted(s.value for s in nxt)

# --- agent/events.py ---
"""In-process event bus: progress, replies, form card, approvals, handoffs, browser state.

The UI / voice layer subscribes per session (or per task) over a WebSocket. Publishing never
blocks the agent: slow subscribers drop old events.
"""


import asyncio
import contextlib
from collections import defaultdict
from typing import Any

from pydantic import BaseModel, Field



class AgentEvent(BaseModel):
    type: str  # reply | progress | form_card | approval | handoff | browser | status | research
    task_id: str | None = None
    session_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    at: str = Field(default_factory=lambda: utcnow().isoformat())


class EventBus:
    def __init__(self, queue_size: int = 200):
        self._subs: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._size = queue_size
        self.history: list[AgentEvent] = []  # bounded; useful for tests and late subscribers

    def publish(self, ev: AgentEvent) -> None:
        self.history = (self.history + [ev])[-500:]
        for key in {f"session:{ev.session_id}", f"task:{ev.task_id}", "*"}:
            for q in list(self._subs.get(key, ())):
                if q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                q.put_nowait(ev)

    @contextlib.contextmanager
    def subscribe(self, key: str):
        q: asyncio.Queue = asyncio.Queue(self._size)
        self._subs[key].add(q)
        try:
            yield q
        finally:
            self._subs[key].discard(q)
