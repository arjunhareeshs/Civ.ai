"""Reasoning nodes: load_context -> decide (LLM) -> guard (code) -> ask | request_approval |
remember | respond | switch_task | execute ..."""

from __future__ import annotations

import dataclasses
import logging
import time
from datetime import timedelta

from ...llm.types import LLMError
from ...memory.retrieval import gather, reusable
from ...memory.working_packet import build_packet
from ..deps import AgentDeps
from ..executor.scheduler import must_yield
from ..policies.engine import budget_exceeded, budget_left, evaluate
from ..prompts import load as load_prompt
from ..proposals import AskUser, DecisionOut, Remember, SwitchTask, action_hash, call_of, proposal_hash
from ..state import Approval, Fact, GraphState, OutMessage, Question, Stage, Status
from ..state_machine import can_transition
from ..verification import success_shown

log = logging.getLogger("bolseva.agent")


async def load_context(deps: AgentDeps, s: GraphState) -> dict:
    task = s["task"]
    cfg = deps.config
    mem = s.get("memory") or await gather(deps.memory, task)
    packet = build_packet(task, cfg.packet_token_cap, budget_left(task, cfg.limits),
                          assist=s.get("assist"), memory=mem)
    return {"packet": packet, "memory": mem}


def _escalate(task, reason: str) -> None:
    task.stuck.level += 1
    task.stuck.reason = reason
    task.progress.denials = 0


async def decide(deps: AgentDeps, s: GraphState) -> dict:
    task = s["task"]
    cfg = deps.config
    steps = s.get("inner_steps", 0)
    if budget_exceeded(task, cfg.limits):
        return {"route": "budget_stop"}
    if must_yield(steps, s.get("started", time.monotonic()), cfg.caps):
        return {"route": "yield"}

    deps.emit("progress", task, step="thinking", n=steps + 1)
    try:
        out = await deps.llm.generate_json(s["packet"].text, DecisionOut, system=load_prompt("decide"),
                                           prefer="smart", temperature=0.2)
    except LLMError as e:
        log.warning("decide: LLM unavailable: %s", e)
        task.status = Status.SCHEDULED
        await deps.store.schedule_job(task.task_id, deps.clock() + cfg.llm_retry_delay_s, "retry")
        return {"task": task, "outbox": [OutMessage(kind="error", template="llm_down")], "route": "compose"}
    task.budgets.llm_calls += 1

    try:
        decision = out.to_decision()
    except ValueError as e:
        task.progress.denials += 1
        task.last_error = f"Your last reply was malformed: {str(e)[:240]}"
        if task.progress.denials > cfg.max_repairs:
            _escalate(task, "planner kept returning malformed steps")
            return {"task": task, "inner_steps": steps + 1, "route": "assist"}
        return {"task": task, "inner_steps": steps + 1, "route": "load_context"}

    task.progress.recent_proposal_hashes = (task.progress.recent_proposal_hashes
                                            + [proposal_hash(decision.proposal)])[-6:]
    return {"task": task, "decision": decision, "assist": None, "inner_steps": steps + 1, "route": "guard"}


REPEAT_HINT = ("You already told the user this. Do NOT say it again. Move the task forward instead: if the "
               "user's latest request differs from PROCEDURE (another service, or online when PROCEDURE is "
               "offline-only), use research with refresh=true for the new request; if they asked you to help "
               "or do it and an official online URL is known, take a browser navigate step; otherwise ask ONE "
               "new question or complete.")


PROGRESS_HINTS = {
    "repeats an earlier reply": REPEAT_HINT,
    "completion without evidence": (
        "Do not complete yet: a submission happened but the page shows no success message or reference number. "
        "Read the page (run_script find_validation_errors, read) and fix any error, or wait_for_state for the "
        "confirmation, then complete with the reference_id shown on the page."),
    "reference not on the page": (
        "That reference_id is not on the page. Never invent one: read the page and use the exact reference shown, "
        "or complete without reference_id if this was an information-only task."),
    "region unknown": (
        "Do not research yet: the user's state is not known, and most public services are run by each state "
        "with their own portals and rules. ask_user which state they live in. For a service run by the central "
        "government for the whole country, research with region=\"India\"."),
    "question already asked twice": (
        "You asked this question twice and the user did not answer it. Do NOT ask it again. Respond to what "
        "the user actually said (they may want something else, e.g. to see the website), or take a different "
        "step: open the official page, explain the offline way, or offer the helpline."),
}


def _no_progress(task, d) -> str | None:
    """A step that would not move the task forward, or would ask too much too early."""
    p = d.proposal
    if p.kind == "respond" and _already_said(task, d.say_en):
        return "repeats an earlier reply"
    if p.kind == "complete":
        obs = task.observation
        ref = (p.reference_id or "").strip()
        if ref and ref != task.reference_id and not (obs and ref.lower() in (obs.text or "").lower()):
            return "reference not on the page"
        if task.submitted and not (ref or task.reference_id or success_shown(obs)):
            return "completion without evidence"
    if p.kind == "research" and not (p.region or task.region) and not task.progress.region_nudged:
        task.progress.region_nudged = True  # a nudge, once: a national service may still go ahead
        return "region unknown"
    if p.kind == "ask_user":
        q = task.current_question
        if q and p.slot and q.slot == p.slot and q.purpose == "slot" and q.attempts >= 1:
            return "question already asked twice"
    return None


def _words(text: str) -> set[str]:
    import re

    return set(re.findall(r"\w+", (text or "").lower()))


def _already_said(task, say_en: str, last: int = 2) -> bool:
    """True when this reply is (nearly) one of the agent's last replies: saying it again helps nobody."""
    new = _words(say_en)
    if len(new) < 4:
        return False  # short acknowledgements ("Okay.") may repeat
    said = [t for t in task.recent_turns if t.role == "agent"][-last:]
    for t in said:
        old = _words(t.text_en)
        if old and len(new & old) / len(new | old) >= 0.8:
            return True
    return False


_ROUTE_BY_KIND = {"ask_user": "ask", "wait": "wait", "handoff": "handoff", "complete": "finalize",
                  "remember": "remember", "respond": "respond", "switch_task": "switch_task"}


async def guard(deps: AgentDeps, s: GraphState) -> dict:
    task, d = s["task"], s["decision"]
    cfg = deps.config
    v = evaluate(task, d, cfg.limits, list(cfg.dev_hosts))
    if v.outcome == "allow" and (why := _no_progress(task, d)):
        v = dataclasses.replace(v, outcome="deny", reason=why)
    call = call_of(d.proposal)
    await deps.store.audit(task.task_id, "guard", {
        "kind": d.proposal.kind, "outcome": v.outcome, "reason": v.reason, "risk": v.risk,
        "tool": call.tool if call else None, "approval_kind": v.approval_kind if v.outcome == "needs_approval" else None,
    })
    if v.outcome == "deny":
        task.progress.denials += 1
        task.last_error = PROGRESS_HINTS.get(v.reason, f"Rejected by policy: {v.reason}. Choose a different step.")
        # A planner that repeats itself after one clear hint will repeat again: stop paying for it.
        limit = 1 if v.reason in PROGRESS_HINTS else cfg.max_repairs
        if task.progress.denials > limit:
            _escalate(task, "policy kept rejecting proposals")
            return {"task": task, "verdict": v, "route": "assist"}
        return {"task": task, "verdict": v, "route": "load_context"}
    if v.outcome == "handoff":
        return {"task": task, "verdict": v, "route": "handoff"}
    if v.outcome == "needs_approval":
        return {"task": task, "verdict": v, "route": "request_approval"}

    task.progress.denials = 0
    if d.next_stage:
        task.set_stage(d.next_stage)
    return {"task": task, "verdict": v, "route": _ROUTE_BY_KIND.get(d.proposal.kind, "execute")}


def _offer_known(task, p: AskUser, known) -> OutMessage:
    """Offer an answer the user already gave this session (or saved to their profile)."""
    if isinstance(known, str):
        task.facts[p.slot] = Fact(value=known, status="pending_readback", turn=task.turn_no)
        params, log = {"value": known}, {}
    else:
        task.facts[p.slot] = known.model_copy(update={"status": "pending_readback", "turn": task.turn_no})
        shown = known.shown()
        params = {"value": shown}
        log = {}
        if known.secret_ref:
            params = {"value": f"the number ending {' '.join(shown[-4:])}"}
    task.current_question = Question(slot=p.slot, kind="yes_no", purpose="readback", digits_len=p.digits_len,
                                     choices=p.choices, ask_kind=p.question_kind, text_en=p.text_en)
    return OutMessage(kind="question", template="reuse_fact", params=params, log_params=log, choices=["Yes", "No"])


async def ask(deps: AgentDeps, s: GraphState) -> dict:
    task, d = s["task"], s["decision"]
    p: AskUser = d.proposal
    if (known := reusable(s.get("memory"), p.slot, task)) is not None:
        task.status = Status.WAITING_USER
        return {"task": task, "outbox": [_offer_known(task, p, known)], "route": "compose"}
    prev = task.current_question
    q = Question(slot=p.slot, kind=p.question_kind, text_en=p.text_en, choices=p.choices,
                 digits_len=p.digits_len, text_target=d.say_target)
    if prev and prev.slot == q.slot and prev.purpose == "slot":
        q.attempts = prev.attempts + 1
    task.current_question = q
    if p.slot:
        f = task.facts.get(p.slot) or Fact()
        if f.status != "confirmed":
            f.status = "asked"
        task.facts[p.slot] = f
    task.status = Status.WAITING_USER
    msg = OutMessage(kind="question", say_en=d.say_en or p.text_en, say_target=d.say_target, choices=p.choices)
    return {"task": task, "outbox": [msg], "route": "compose"}


async def request_approval(deps: AgentDeps, s: GraphState) -> dict:
    """Bind the approval to the exact call (and page); ask with a fixed template; attach a
    masked screenshot so the user or a family member can review what will be submitted."""
    task, d, v = s["task"], s["decision"], s["verdict"]
    p = d.proposal
    call = call_of(p)
    summary = getattr(p, "summary_en", None) or d.say_en or f"{call.tool}"
    amount = getattr(p, "amount", None)
    obs = task.observation

    if v.approval_kind == "domain":
        appr = Approval(kind="domain", host=v.host, action_hash=action_hash(call), proposal=call.model_dump(mode="json"),
                        summary_en=f"open {v.host}", details=v.host or "",
                        expires_at=deps.now() + timedelta(seconds=deps.config.approval_ttl_s))
        out = [OutMessage(kind="approval", template="approval_domain", params={"host": v.host}, choices=["Yes", "No"])]
    else:
        details = "; ".join(f"{f.label}: {f.value}" for f in (obs.fields if obs else []) if f.value)[:240] or summary
        shot = None
        if deps.config.screenshot_milestones and deps.browser.has_session(task.task_id):
            png = await deps.browser.screenshot(task.task_id)
            if png:
                shot = await deps.save_png(task.task_id, png, "before submit (for review)", kind="review_screenshot")
                task.artifact_ids.append(shot)
        appr = Approval(action_hash=action_hash(call), proposal=call.model_dump(mode="json"), summary_en=summary,
                        details=details, amount=amount, page_hash=obs.page_hash if obs else "", screenshot_id=shot,
                        expires_at=deps.now() + timedelta(seconds=deps.config.approval_ttl_s))
        out = []
        if amount:
            out.append(OutMessage(kind="approval", template="approval_amount", params={"amount": amount}))
        out.append(OutMessage(kind="approval", template="approval_request", params={"details": details},
                              choices=["Yes", "No"]))
        if can_transition(task.stage, Stage.AWAITING_CONFIRMATION):
            task.set_stage(Stage.AWAITING_CONFIRMATION)

    task.pending_approval = appr
    task.status = Status.WAITING_USER
    await deps.store.audit(task.task_id, "approval_requested",
                           {"approval_id": appr.approval_id, "kind": appr.kind, "summary": appr.summary_en})
    deps.emit("approval", task, state="requested", approval_id=appr.approval_id, kind=appr.kind,
              summary=appr.summary_en, details=appr.details, screenshot_id=appr.screenshot_id)
    return {"task": task, "outbox": out, "route": "compose"}


async def remember(deps: AgentDeps, s: GraphState) -> dict:
    """Ask consent before saving anything to long-term user memory."""
    task, d = s["task"], s["decision"]
    p: Remember = d.proposal
    task.current_question = Question(kind="yes_no", purpose="consent", text_en=f"Remember {p.key}?",
                                     pending_memory={"key": p.key, "value": p.value})
    task.status = Status.WAITING_USER
    return {"task": task, "route": "compose", "outbox": [OutMessage(
        kind="question", template="consent_remember", choices=["Yes", "No"],
        params={"key": p.key.replace("_", " "), "value": p.value})]}


async def respond(deps: AgentDeps, s: GraphState) -> dict:
    task, d = s["task"], s["decision"]
    task.status = Status.WAITING_USER if task.status != Status.DONE else task.status
    return {"task": task, "route": "compose", "outbox": [OutMessage(say_en=d.say_en, say_target=d.say_target)]}


async def switch_task(deps: AgentDeps, s: GraphState) -> dict:
    """Park this task; the session runtime re-routes the utterance to the other/new task."""
    task, d = s["task"], s["decision"]
    p: SwitchTask = d.proposal
    if task.status not in (Status.DONE, Status.FAILED):
        task.status = Status.WAITING_USER
    if p.new_goal:
        return {"task": task, "route": "compose", "switch": {"new_goal": p.new_goal},
                "outbox": [OutMessage(template="task_parked_new")]}
    return {"task": task, "route": "compose", "switch": {"task_id": p.task_id},
            "outbox": [OutMessage(template="task_switched")]}
