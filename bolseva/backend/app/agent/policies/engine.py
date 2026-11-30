"""The policy engine. Deterministic. Every LLM proposal passes through `evaluate` before anything runs.

Outcomes: allow | needs_approval (action or domain) | deny (reason fed back to the LLM) | handoff.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ...memory.privacy import looks_sensitive
from ..proposals import Complete, Decision, Handoff, RequestApproval, Research, action_hash, call_of
from ..state import Stage, TaskState
from ..state_machine import can_transition
from .permissions import host_of, navigation_policy
from .risk_engine import Risk, classify

HANDOFF_FLAGS = ("otp", "captcha", "payment", "face_auth", "login", "upload")
ACTING_TOOLS = {"write", "touch", "press"}


@dataclass(frozen=True)
class Limits:
    max_turns: int = 200
    max_llm_calls: int = 150
    max_browser_actions: int = 120
    max_research_calls: int = 12
    max_vision_calls: int = 10


@dataclass(frozen=True)
class Verdict:
    outcome: Literal["allow", "needs_approval", "deny", "handoff"]
    reason: str = ""
    risk: Risk = "low"
    handoff_kind: str | None = None
    approval_kind: Literal["action", "domain"] = "action"
    host: str | None = None


def budget_left(task: TaskState, limits: Limits) -> dict[str, int]:
    b = task.budgets
    return {
        "turns": limits.max_turns - b.turns,
        "llm_calls": limits.max_llm_calls - b.llm_calls,
        "browser_actions": limits.max_browser_actions - b.browser_actions,
        "research_calls": limits.max_research_calls - b.research_calls,
    }


def budget_exceeded(task: TaskState, limits: Limits) -> str | None:
    for k, v in budget_left(task, limits).items():
        if v <= 0:
            return k
    return None


def evaluate(task: TaskState, decision: Decision, limits: Limits, dev_hosts: list[str] | None = None) -> Verdict:
    p = decision.proposal

    if decision.next_stage and not can_transition(task.stage, decision.next_stage):
        return Verdict("deny", f"stage {task.stage.value} -> {decision.next_stage.value} is not allowed")
    # The "stop and ask" gate runs before each LLM call (decide/progress_check). Here we only
    # refuse real overflow, so the proposal that used the last call is not thrown away.
    if (over := next((k for k, v in budget_left(task, limits).items() if v < 0), None)) is not None:
        return Verdict("deny", f"budget exhausted: {over}")
    if isinstance(p, Research) and task.budgets.research_calls >= limits.max_research_calls:
        return Verdict("deny", "research budget exhausted")

    if isinstance(p, Complete):
        if not can_transition(task.stage, Stage.COMPLETED) and task.stage != Stage.VERIFY_COMPLETION:
            return Verdict("deny", f"cannot complete from stage {task.stage.value}; verify first")
        if task.submitted and not _reference_on_page(task, p.reference_id):
            return Verdict("deny", "a submission was made but no reference id is visible on the page")
        return Verdict("allow")
    if isinstance(p, Handoff):
        return Verdict("allow", handoff_kind=p.handoff_kind)

    call = call_of(p)
    if call is None:
        return Verdict("allow")
    return _browser(task, call, dev_hosts or [], force_approval=isinstance(p, RequestApproval))


def _approved(task: TaskState, call) -> bool:
    a = task.pending_approval
    return bool(a and a.approved and a.action_hash == action_hash(call))


def _browser(task: TaskState, call, dev_hosts: list[str], force_approval: bool) -> Verdict:
    obs = task.observation
    tool = call.tool

    # Sensitive pages: the user acts themselves (live mode). Reading is still fine.
    if obs and tool in ACTING_TOOLS:
        for flag in HANDOFF_FLAGS:
            if flag in obs.flags:
                return Verdict("handoff", f"{flag} page: the user must do this step", handoff_kind=flag)

    if tool == "navigate":
        outcome, why = navigation_policy(call.url, task.approved_domains, dev_hosts)
        if outcome == "deny":
            return Verdict("deny", f"navigation blocked: {why}")
        if outcome == "approve":
            if _approved(task, call):
                return Verdict("allow", "domain approved by user", approval_kind="domain", host=host_of(call.url))
            return Verdict("needs_approval", why, risk="medium", approval_kind="domain", host=host_of(call.url))

    fact = getattr(call, "fact", None)
    if fact:
        f = task.facts.get(fact)
        if f is None or f.status != "confirmed":
            return Verdict("deny", f"fact '{fact}' is not confirmed yet; ask the user first")
    if tool == "write":
        if not fact and call.value is None:
            return Verdict("deny", "write needs a value or a fact")
        if call.value and looks_sensitive(call.value):
            return Verdict("deny", "sensitive value in plain text; use fact=<name> instead")
    if tool == "touch" and call.action == "select" and not (fact or call.option):
        return Verdict("deny", "select needs an option or a fact")

    risk = "high" if force_approval else classify(call, obs)
    if risk == "high":
        if _approved(task, call):
            return Verdict("allow", "approved by user", risk=risk)
        return Verdict("needs_approval", "irreversible step needs a clear yes", risk=risk)
    return Verdict("allow", risk=risk)


def _reference_on_page(task: TaskState, ref: str | None) -> bool:
    ref = ref or task.reference_id
    if not ref:
        return False
    page = task.observation.text if task.observation else ""
    return ref in page or ref == task.reference_id
