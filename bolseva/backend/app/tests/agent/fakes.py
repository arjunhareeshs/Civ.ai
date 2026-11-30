"""Test doubles. No network, no LLM credits.

- FakeLLM: answers `understand` with the deterministic parsers, `digest` from fixture data,
  and `decide` with a GENERIC rule-based planner that only reads the WorkingPacket
  (procedure needs, page fields/links, flags). It has no per-service logic, which is the
  point: the same planner completes every fixture service.
- make_env: wires the real graph with a fake browser (SiteSpecs), fake search (fixtures),
  real SQLite, real vault/artifacts.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.fernet import Fernet

from app.agent import parsers
from app.agent.deps import AgentConfig, AgentDeps
from app.agent.executor.scheduler import LoopCaps
from app.agent.policies.engine import Limits
from app.agent.proposals import DecisionOut, DigestOut, ReplyText, SlotUpdate, Understanding
from app.agent.runtime import AgentRuntime
from app.agent.session import SessionRuntime
from app.agent.state import Procedure
from app.database.repositories import Store
from app.tests.db import open_test_store
from app.llm.cache import ResponseCache
from app.llm.types import LLMError
from app.memory import MemoryHub
from app.tools.browser.fake import FakeBrowserService
from app.tools.http.site_spec import SiteSpec
from app.tools.web_search import SearchService
from app.tools.web_search.credits import CreditGuard
from app.tools.web_search.fake import FakeSearchProvider
from app.workers.task_worker import TaskWorker

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "services"


def load_fixtures() -> dict[str, dict]:
    return {p.stem: json.loads(p.read_text("utf-8")) for p in sorted(FIXTURES.glob("*.json"))}


# ---------------------------------------------------------------------------- packet reader


@dataclass
class Need:
    slot: str
    kind: str
    label: str
    status: str
    digits: int | None = None
    choices: list[str] = field(default_factory=list)
    form_labels: list[str] = field(default_factory=list)


class Packet:
    """Reads the WorkingPacket text the way a model would."""

    def __init__(self, text: str):
        self.text = text

    def value(self, key: str) -> str:
        m = re.search(rf"^{key}: (.*)$", self.text, re.M)
        return m.group(1).strip() if m else ""

    def fact(self, name: str) -> tuple[str, str] | None:
        m = re.search(rf"^fact {re.escape(name)} = '(.*)' \[(\w+)\]", self.text, re.M)
        return (m.group(1), m.group(2)) if m else None

    @property
    def has_procedure(self) -> bool:
        return "(none yet" not in self.text

    @property
    def needs(self) -> list[Need]:
        out = []
        for m in re.finditer(r"^needs: (\w+) \((\w+)([^)]*)\) '(.*?)' \[(\w+)\]$", self.text, re.M):
            extra = m.group(3)
            d = re.search(r"digits=(\d+)", extra)
            c = re.search(r"choices=(\[.*?\])", extra)
            fl = re.search(r"form_labels=(\[.*?\])", extra)
            out.append(Need(m.group(1), m.group(2), m.group(4), m.group(5), int(d.group(1)) if d else None,
                            ast.literal_eval(c.group(1)) if c else [], ast.literal_eval(fl.group(1)) if fl else []))
        return out

    @property
    def url(self) -> str:
        return self.value("url")

    @property
    def stage(self) -> str:
        return self.value("stage")

    @property
    def allowed(self) -> list[str]:
        return [s.strip() for s in self.value("allowed_next_stages").split(",")]

    @property
    def last_error(self) -> str:
        v = self.value("last_error")
        return "" if v == "(none)" else v

    @property
    def assist(self) -> str:
        return self.value("assist")

    @property
    def fields(self) -> dict[str, str]:
        return {m.group(1): m.group(2) for m in re.finditer(r"^field: (.+?) = '(.*?)' \(", self.text, re.M)}

    @property
    def links(self) -> list[str]:
        return re.findall(r"^link: (.*)$", self.text, re.M)

    @property
    def buttons(self) -> list[str]:
        return re.findall(r"^button: (.*)$", self.text, re.M)

    @property
    def flags(self) -> list[str]:
        v = self.value("page_flags")
        return [f.strip() for f in v.split(",")] if v else []

    @property
    def step_quotes(self) -> list[str]:
        return [q for line in re.findall(r"^step \d+ .*$", self.text, re.M) for q in re.findall(r"'([^']+)'", line)]

    @property
    def reference(self) -> str | None:
        m = re.search(r"(?:Reference|Application|Token) number: ([A-Z0-9-]+)", self.text)
        return m.group(1) if m else None

    @property
    def other_tasks(self) -> list[tuple[str, str, str, str | None]]:
        return [(m.group(1), m.group(2), m.group(3), m.group(5)) for m in re.finditer(
            r"^task \w+ id=(\w+) status=(\w+) goal='(.*?)'( ref=(\S+))?$", self.text, re.M)]

    @property
    def last_user(self) -> str:
        users = re.findall(r"^user: (.*?)(?:  \[original:.*)?$", self.text, re.M)
        return users[-1] if users else ""


def default_understand(payload: dict) -> Understanding:
    """What a good model would return, computed with the deterministic parsers."""
    text = payload["utterance"]
    q = payload.get("current_question") or {}
    und = Understanding(text_en=text, confidence=0.95)
    if parsers.is_dont_know(text):
        und.answer_kind = "dont_know"
        return und
    if parsers.clear_yes(text):
        und.answer_kind = "yes"
    elif parsers.clear_no(text):
        und.answer_kind = "no"
    digits = parsers.extract_digits(text)
    slot, kind = q.get("slot"), q.get("kind")
    if slot and q.get("purpose") == "slot":
        if kind == "number" and digits:
            und.slot_updates.append(SlotUpdate(slot=slot, value=digits))
        elif kind == "choice":
            for c in q.get("choices") or []:
                if c.lower() in text.lower():
                    und.slot_updates.append(SlotUpdate(slot=slot, value=c))
    if parsers.is_emergency(text):
        und.emergency = True
    for district in ("Chennai", "Madurai", "Coimbatore", "Salem"):  # a model would know places
        if district.lower() in text.lower():
            und.region = district
    return und


# ---------------------------------------------------------------------------- generic planner

Policy = Callable[[Packet], DecisionOut]


def _stage(p: Packet, want: str) -> str | None:
    return want if p.stage != want and want in p.allowed else None


def ask(slot, kind, text, say_ta=None, **kw) -> DecisionOut:
    return DecisionOut(kind="ask_user", slot=slot, question_kind=kind, text_en=text, say_en=text,
                       say_target=say_ta, **kw)


def browser(tool, say="Working on it.", **kw) -> DecisionOut:
    return DecisionOut(kind="browser", tool=tool, say_en=say, **kw)


def generic_planner(fixtures: dict[str, dict]) -> Policy:
    def service_for(goal: str) -> dict | None:
        g = goal.lower()
        for fx in fixtures.values():
            if any(k.lower() in g for k in fx["keywords"]):
                return fx
        return None

    def policy(p: Packet) -> DecisionOut:
        if p.value("status") == "done":
            ref = p.value("reference_id")
            return DecisionOut(kind="respond", say_en=f"It is registered{' as ' + ref if ref else ''}.",
                               say_target="பதிவாயிடுச்சு.")
        for tid, status, goal, ref in p.other_tasks:  # the user asks about another task
            if ref and ("status" in p.last_user.lower() or ref.lower() in p.last_user.lower()):
                return DecisionOut(kind="switch_task", task_id=tid, say_en="Let me check that one.")
        flags = [f for f in p.flags if f in ("otp", "captcha", "payment", "login", "face_auth", "upload")]
        if flags:
            return DecisionOut(kind="handoff", handoff_kind=flags[0], say_en="Please do this step yourself.")
        if "simpler words" in p.assist:
            n = next((n for n in p.needs if n.status != "confirmed"), None)
            if n:
                return ask(n.slot, n.kind, f"It is on your documents. What is your {n.label}?",
                           digits_len=n.digits, choices=n.choices)
        if "yes/no" in p.assist:
            return ask("has_documents", "yes_no", "Do you have your documents with you?")

        if not p.has_procedure:
            goal = p.value("goal_en") + " " + p.value("goal_original")
            fx = service_for(goal)
            if fx is None:
                return ask("service", "free", "What do you need help with?", "உங்களுக்கு என்ன உதவி வேணும்?")
            region = p.value("region")
            return DecisionOut(kind="research", service=fx["procedure"]["service"],
                               region=None if region.startswith("(") else region,
                               say_en="Let me check the official process.",
                               next_stage=_stage(p, "research_official_process"))

        for n in p.needs:
            if n.status != "confirmed":
                return ask(n.slot, n.kind, f"Please tell me {n.label}.", f"{n.label} சொல்லுங்க.",
                           digits_len=n.digits, choices=n.choices, next_stage=_stage(p, "collect_information"))

        if p.reference and p.value("submitted_already") == "True":
            return DecisionOut(kind="complete", reference_id=p.reference, say_en="All done.",
                               say_target="எல்லாம் முடிஞ்சது.")
        if p.url in ("", "(no page open)") or not p.url:
            return browser("navigate", url=p.value("official_url"), next_stage=_stage(p, "guided_browser_step"))
        fields = p.fields
        if not fields:
            for q in p.step_quotes:
                if q in p.links:
                    return browser("touch", target_kind="role", target_role="link", target_value=q,
                                   touch_action="click", expect_url_change=True)
            return browser("read")
        for label, value in fields.items():
            if value:
                continue
            need = next((n for n in p.needs if label in n.form_labels), None)
            if need is None:
                return ask(parsers.slugify(label), "free", f"What should I enter for {label}?")
            if need.choices:
                return browser("touch", target_kind="label", target_value=label, touch_action="select", fact=need.slot)
            return browser("write", target_kind="label", target_value=label, fact=need.slot)
        return browser("touch", target_kind="role", target_role="button", target_value=p.buttons[0],
                       touch_action="click", say="I'll submit it now.")

    return policy


class FakeLLM:
    def __init__(self, policy: Policy, fixtures: dict[str, dict] | None = None,
                 understand: Callable[[dict], Understanding] = default_understand,
                 fail_on: set[str] | None = None, tamil_rewrite: str = "சரி, நான் பார்க்கிறேன்."):
        self.policy = policy
        self.fixtures = fixtures or {}
        self.understand = understand
        self.fail_on = fail_on or set()
        self.tamil_rewrite = tamil_rewrite
        self.calls: list[str] = []
        self.prompts: list[str] = []

    async def generate_json(self, messages, schema, **kw):
        text = messages if isinstance(messages, str) else messages[-1].content
        self.calls.append(schema.__name__)
        self.prompts.append(text)
        if schema.__name__ in self.fail_on:
            raise LLMError(f"{schema.__name__} unavailable (test)")
        if schema is Understanding:
            return self.understand(json.loads(text))
        if schema is DecisionOut:
            return self.policy(Packet(text))
        if schema is DigestOut:
            data = json.loads(text)
            for fx in self.fixtures.values():
                if fx["procedure"]["service"] == data["service"]:
                    return DigestOut(procedure=Procedure.model_validate(fx["procedure"]))
            raise LLMError("no digest fixture")
        if schema is ReplyText:
            return ReplyText(text=self.tamil_rewrite)
        raise AssertionError(f"unexpected schema {schema}")


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@dataclass
class Env:
    runtime: AgentRuntime
    sessions: SessionRuntime
    deps: AgentDeps
    llm: FakeLLM
    browser: FakeBrowserService
    search: FakeSearchProvider
    clock: FakeClock
    store: Store
    fixtures: dict[str, dict]
    worker: TaskWorker = field(init=False)

    def __post_init__(self):
        self.worker = TaskWorker(self.runtime, recover_after_s=0)

    def submissions(self, fixture: str) -> list[dict]:
        return self.browser.submissions.get(self.fixtures[fixture]["site"]["host"], [])

    async def close(self):
        await self.store.close()


async def make_env(tmp: Path, policy: Policy | None = None, *, llm: FakeLLM | None = None,
                   browser: FakeBrowserService | None = None, clock: FakeClock | None = None,
                   key: bytes | None = None, extra_sites: list[SiteSpec] | None = None,
                   search_credits: int = 100, **cfg) -> Env:
    fixtures = load_fixtures()
    clock = clock or FakeClock()
    store = await open_test_store(tmp, clock)
    key = key or Fernet.generate_key()
    sites = [SiteSpec.model_validate(fx["site"]) for fx in fixtures.values()] + (extra_sites or [])
    browser = browser or FakeBrowserService(sites)
    provider = FakeSearchProvider([{"keywords": fx["keywords"], **fx["search"]} for fx in fixtures.values()])
    search = SearchService(provider, CreditGuard(tmp / "credits.json", search_credits),
                           ResponseCache(tmp / "search_cache.sqlite", 3600))
    llm = llm or FakeLLM(policy or generic_planner(fixtures), fixtures)
    if llm.fixtures == {}:
        llm.fixtures = fixtures
    config = AgentConfig(caps=cfg.pop("caps", LoopCaps(max_inner_steps=12, max_wall_s=60)),
                         limits=cfg.pop("limits", Limits()), **cfg)
    deps = AgentDeps(llm=llm, store=store, memory=MemoryHub.build(store, key, tmp / "artifacts"), browser=browser,
                     search=search, config=config, clock=clock)
    deps.dispatcher.delay = 0.0
    rt = AgentRuntime(deps)
    return Env(rt, SessionRuntime(rt), deps, llm, browser, provider, clock, store, fixtures)
