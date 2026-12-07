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

from app.agent import guard as parsers
from app.agent.guard import Limits
from app.agent.loop import AgentDeps, AgentRuntime, PlanOut
from app.agent.session import SessionRuntime, TaskWorker
from app.agent.state import EventBus, Procedure
from app.browser import FakeBrowserService
from app.config import Settings
from app.llm import LLMError, ResponseCache
from app.memory_store import MemoryHub
from app.search import CreditGuard, FakeSearchProvider, SearchService
from app.store import SqliteStore as Store
from app.tests.db import open_test_store
from app.tests.site_spec import SiteSpec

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


Policy = Callable[[Packet], PlanOut]


def _stage(p: Packet, want: str) -> str | None:
    return want if p.stage != want and want in p.allowed else None


def ask(slot, kind, text, say_ta=None, **kw) -> PlanOut:
    return PlanOut(
        action="ask",
        ask_slot=slot,
        ask_digits=kw.get("digits_len"),
        ask_choices=kw.get("choices") or [],
        ask_secret=kw.get("sensitive", False),
        reply_en=text,
        reply_ta=say_ta or text,
        next_stage=kw.get("next_stage"),
    )


def browser(tool, say="Working on it.", **kw) -> PlanOut:
    action_map = {"navigate": "navigate", "read": "read", "write": "fill", "touch": "click", "scroll": "scroll", "back": "back", "press": "press"}
    act = action_map.get(tool, tool)
    if tool == "touch" and kw.get("touch_action") == "select":
        act = "select"
    target = kw.get("url") or kw.get("target_value") or kw.get("direction") or ""
    value = kw.get("fact") or kw.get("option") or kw.get("value") or ""
    return PlanOut(action=act, target=target, value=value, reply_en=say, reply_ta=say, next_stage=kw.get("next_stage"))


def generic_planner(fixtures: dict[str, dict]) -> Policy:
    def service_for(goal: str) -> dict | None:
        g = goal.lower()
        for fx in fixtures.values():
            if any(k.lower() in g for k in fx["keywords"]):
                return fx
        return None

    def policy(p: Packet) -> PlanOut:
        if p.value("status") == "done":
            ref = p.value("reference_id")
            return PlanOut(action="answer", reply_en=f"It is registered{' as ' + ref if ref else ''}.",
                           reply_ta="பதிவாயிடுச்சு.")
        for tid, status, goal, ref in p.other_tasks:
            if ref and ("status" in p.last_user.lower() or ref.lower() in p.last_user.lower()):
                return PlanOut(action="switch_task", target=tid, reply_en="Let me check that one.", reply_ta="அதை பார்க்கிறேன்.")
        flags = [f for f in p.flags if f in ("otp", "captcha", "payment", "login", "face_auth", "upload")]
        if flags:
            return PlanOut(action="handoff", handoff_kind=flags[0], reply_en="Please do this step yourself.",
                           reply_ta="இதை நீங்களே பண்ணுங்க.")
        if not p.has_procedure:
            goal = (p.value("goal") + " " + p.value("goal_en") + " " + p.value("goal_original") + " " + p.last_user).strip()
            fx = service_for(goal)
            if fx is None:
                return ask("service", "free", "What do you need help with?", "உங்களுக்கு என்ன உதவி வேணும்?")
            return PlanOut(action="search", target=fx["procedure"]["service"], service=fx["procedure"]["service"],
                           reply_en="Let me check the official process.",
                           reply_ta="அதிகாரப்பூர்வ வழிமுறையை பார்க்கிறேன்.",
                           next_stage=_stage(p, "research_official_process"))

        for n in p.needs:
            if n.status != "confirmed":
                return ask(n.slot, n.kind, f"Please tell me {n.label}.", f"உங்க {n.label} சொல்லுங்க.",
                           digits_len=n.digits, choices=n.choices, next_stage=_stage(p, "collect_information"))

        if p.reference and p.value("submitted_already") == "True":
            return PlanOut(action="complete", value=p.reference, reply_en="All done.", reply_ta="எல்லாம் முடிஞ்சது.")
        if p.url in ("", "(no page open)") or not p.url:
            return browser("navigate", url=p.value("official_url"), next_stage=_stage(p, "guided_browser_step"))
        fields = p.fields
        if not fields:
            for q in p.step_quotes:
                if q in p.links:
                    return browser("touch", target_value=q)
            return browser("read")
        for label, value in fields.items():
            if value:
                continue
            need = next((n for n in p.needs if label in n.form_labels), None)
            if need is None:
                return ask(parsers.slugify(label), "free", f"What should I enter for {label}?")
            if need.choices:
                return browser("touch", target_value=label, touch_action="select", fact=need.slot)
            return browser("write", target_value=label, fact=need.slot)
        return browser("touch", target_value=p.buttons[0], say="I'll submit it now.")

    return policy


class FakeLLM:
    def __init__(self, policy: Policy, fixtures: dict[str, dict] | None = None,
                 fail_on: set[str] | None = None, tamil_rewrite: str = "சரி, நான் பார்க்கிறேன்."):
        self.policy = policy
        self.fixtures = fixtures or {}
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
        if schema is PlanOut:
            return self.policy(Packet(text))
        if schema.__name__ == "DigestOut":
            data = json.loads(text)
            for fx in self.fixtures.values():
                if fx["procedure"]["service"] == data["service"]:
                    return schema(procedure=Procedure.model_validate(fx["procedure"]))
            raise LLMError("no digest fixture")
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
        self.worker = TaskWorker(self.runtime)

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
    dev_hosts = cfg.pop("dev_hosts", [])
    settings = Settings(llm_provider="mock", search_provider="fake", browser_mode="fake",
                        data_dir=tmp, agent_dev_hosts=",".join(dev_hosts) if isinstance(dev_hosts, list) else str(dev_hosts))
    deps = AgentDeps(llm=llm, store=store, memory=MemoryHub.build(store, key, tmp / "artifacts"), browser=browser,
                     search=search, events=EventBus(), settings=settings)
    rt = AgentRuntime(deps)
    return Env(rt, SessionRuntime(rt), deps, llm, browser, provider, clock, store, fixtures)
