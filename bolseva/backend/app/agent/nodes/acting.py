"""Acting nodes: execute -> (digest) -> verify -> save_step -> progress_check, plus yield points
(wait, handoff, finalize, budget_stop, yield) and the stuck ladder (assist)."""

from __future__ import annotations

import json
import logging
import time

from ...llm.types import LLMError
from ...memory.knowledge_cache import service_key
from ...memory.privacy import protect
from ...tools.registry import ToolResult
from ...tools.web_search import ResearchBundle, citation_manager
from ..deps import AgentDeps
from ..executor import checkpoints
from ..executor.scheduler import must_yield
from ..policies.engine import HANDOFF_FLAGS, budget_exceeded
from ..prompts import load as load_prompt
from ..proposals import Complete, DigestOut, Handoff as HandoffProposal, Research, UpdateFacts, Wait, call_of
from ..state import Fact, GraphState, Handoff, OutMessage, Procedure, Question, Source, Stage, Status
from ..state_machine import can_transition
from ..verification import check_step

log = logging.getLogger("bolseva.agent")


# ---------------------------------------------------------------------------- execute


async def execute(deps: AgentDeps, s: GraphState) -> dict:
    task, d, v = s["task"], s["decision"], s["verdict"]
    p = d.proposal

    if isinstance(p, UpdateFacts):
        for u in p.updates:
            cur = task.facts.get(u.name)
            if cur and cur.source == "user" and cur.status == "confirmed":
                continue  # the agent never overwrites what the user confirmed
            task.facts[u.name] = Fact(value=protect(u.value).text, status="confirmed", source="agent", turn=task.turn_no)
        return {"task": task, "result": ToolResult(ok=True), "before": task.observation, "route": "verify"}

    if isinstance(p, Research):
        if p.refresh or not task.service:  # the request changed: research is about the new service now
            task.service = p.service
        task.region = p.region or task.region
        if not p.refresh:
            cached = await deps.memory.knowledge.get(p.service, p.region or task.region)
            if cached is not None:
                task.procedure = cached
                deps.emit("research", task, state="cached", service=cached.service)
                return {"task": task, "result": ToolResult(ok=True, data={"cached": True}),
                        "before": task.observation, "route": "verify"}
        deps.emit("progress", task, step="researching", service=p.service, say_template="researching")
        result = await deps.dispatcher.dispatch(task, p, "low")
        task.action_seq += 1
        task.budgets.research_calls += 1
        await deps.store.audit(task.task_id, "action", {"kind": "research", "ok": result.ok,
                                                       "error_kind": result.error_kind, "replayed": result.replayed})
        return {"task": task, "result": result, "before": task.observation,
                "route": "digest" if result.ok else "verify"}

    call = call_of(p)
    before = task.observation
    deps.emit("progress", task, step="browser", tool=call.tool,
              target=getattr(getattr(call, "target", None), "value", None) or getattr(call, "url", None))
    result = await deps.dispatcher.dispatch(task, call, v.risk)
    task.action_seq += 1
    task.budgets.browser_actions += 1
    if v.risk == "high":
        task.pending_approval = None
        if result.status != "error":
            task.submitted = True  # "unknown" counts: it may have gone through
    if v.approval_kind == "domain":
        task.pending_approval = None
    if result.observation is not None:
        from ..state import BrowserObservation

        task.observation = BrowserObservation.model_validate(result.observation) \
            if isinstance(result.observation, dict) else result.observation
        deps.emit("browser", task, url=task.observation.url, title=task.observation.title,
                  flags=task.observation.flags)
        deps.emit("form_card", task, fields=[f.model_dump() for f in task.observation.fields])
    task.artifact_ids += result.artifact_ids
    after = task.observation
    errors = (after.errors[:3] if after else []) or ([result.error] if result.error else [])
    if not result.ok or (after and after.errors):
        outcome = "error"
    elif before is None or (after and after.page_hash != before.page_hash):
        outcome = "progressed"
    else:
        outcome = "no_change"
    target = getattr(getattr(call, "target", None), "value", None) or getattr(call, "url", None) or ""
    task.checkpoint = {"tool": call.tool, "target": str(target)[:80], "outcome": outcome,
                       "url": after.url if after else "", "errors": [str(e)[:120] for e in errors]}
    await deps.store.audit(task.task_id, "action", {
        "kind": p.kind, "tool": call.tool, "ok": result.ok, "error_kind": result.error_kind,
        "replayed": result.replayed, "risk": v.risk, "outcome": outcome,
    })
    deps.emit("checkpoint", task, **task.checkpoint)
    return {"task": task, "result": result, "before": before, "route": "verify"}


# ---------------------------------------------------------------------------- digest


def _digest_input(bundle: ResearchBundle) -> str:
    return json.dumps({
        "service": bundle.request.service,
        "region": bundle.request.region,
        "sources": [{"id": c.id, "url": c.url, "title": c.title, "official": c.official, "excerpt": c.excerpt[:1500]}
                    for c in bundle.citations[:6]],
    }, ensure_ascii=False)


async def digest(deps: AgentDeps, s: GraphState) -> dict:
    """Research bundle -> a cited Procedure (LLM), checked by the citation verifier, then
    stored: task state, knowledge cache (if verified) and artifacts (sources + procedure)."""
    task, r = s["task"], s["result"]
    bundle = ResearchBundle.model_validate(r.data["bundle"])
    req = bundle.request
    task.sources = [Source(url=h.url, title=h.title, snippet=h.content[:300], official=h.official, score=h.rank_score)
                    for h in bundle.hits[:5]]
    try:
        out = await deps.llm.generate_json(_digest_input(bundle), DigestOut, system=load_prompt("digest"),
                                           prefer="smart", temperature=0)
        task.budgets.llm_calls += 1
        proc = out.procedure
    except LLMError as e:
        log.warning("digest unavailable, keeping sources only: %s", e)
        proc = Procedure(service=req.service, summary_en="Official sources found; steps not yet summarised.")
    # Citations are ours, not the model's: only sources we actually retrieved count.
    proc.citations = bundle.citations
    proc.service = proc.service or req.service
    proc.service_key = service_key(req.service)
    proc.region = req.region or proc.region
    proc = citation_manager.verify(proc)
    task.procedure = proc

    for page in bundle.pages:
        ref = await deps.memory.artifacts.put(user_id=task.user_id, session_id=task.session_id, task_id=task.task_id,
                                              kind="research_page", data=page.text, mime="text/plain",
                                              title=page.url, meta={"url": page.url, "hash": page.content_hash})
        task.artifact_ids.append(ref.artifact_id)
    ref = await deps.memory.artifacts.put(user_id=task.user_id, session_id=task.session_id, task_id=task.task_id,
                                          kind="procedure", data=proc.model_dump_json(), mime="application/json",
                                          title=f"procedure: {proc.service}")
    task.artifact_ids.append(ref.artifact_id)
    if await deps.memory.knowledge.put(proc):
        log.info("cached verified procedure for %s/%s", proc.service_key, proc.region)
    deps.emit("research", task, state="done", service=proc.service, verified=proc.verified,
              sources=[c.url for c in proc.citations[:5]], credits=bundle.credits_used)
    return {"task": task, "route": "verify"}


# ---------------------------------------------------------------------------- verify


async def verify(deps: AgentDeps, s: GraphState) -> dict:
    task, d, r = s["task"], s["decision"], s["result"]
    cfg = deps.config
    p = d.proposal
    pr = task.progress

    if not r.ok:
        pr.no_progress_count += 1
        k = r.error_kind
        if r.status == "unknown":
            task.last_error = r.error
        elif k == "locator":
            pr.locator_failures += 1
            task.last_error = (f"{r.error}. Several attempts failed: re-plan (read the page, scroll, try another "
                               "locator kind, or ask the user)." if pr.locator_failures > cfg.max_locator_retries
                               else f"{r.error}. Use the exact names shown in the PAGE section.")
        elif k in ("site_down", "timeout"):
            task.status = Status.SCHEDULED
            task.last_error = f"site problem: {r.error}"
            await deps.store.schedule_job(task.task_id, deps.clock() + cfg.site_retry_delay_s, "retry")
            tpl = "research_failed" if isinstance(p, Research) else "site_down"
            return {"task": task, "outbox": [OutMessage(kind="error", template=tpl)], "route": "compose"}
        elif k == "quota":
            task.last_error = "search budget used for this month: continue with what is known, or ask the user"
            return {"task": task, "outbox": [OutMessage(kind="error", template="search_budget")], "route": "save_step"}
        elif k == "blocked":
            pr.denials += 1
            task.last_error = f"Blocked: {r.error}. Use official sites or ask the user to approve the domain."
        elif k == "control":
            task.last_error = "the user has control of the browser; wait for them"
            return {"task": task, "route": "compose"}
        else:
            task.last_error = r.error
        return {"task": task, "route": "save_step"}

    task.last_error = None
    pr.locator_failures = 0
    pr.steps_in_stage += 1
    call = call_of(p)
    if call is not None and r.observation is not None:
        chk = check_step(call, s.get("before"), task.observation, r.verification_notes)
        if r.network and (r.network.http_errors or r.network.failed_requests) and call.tool in ("touch", "press"):
            chk.notes.append("network errors after the action: " + "; ".join(
                (r.network.http_errors + r.network.failed_requests)[:2]))
        if chk.notes:
            pr.no_progress_count += 1
            task.last_error = "; ".join(chk.notes)[:300]
        else:
            pr.no_progress_count = 0
        if chk.reference_id and task.submitted:
            task.reference_id = chk.reference_id
            task.facts["reference_id"] = Fact(value=chk.reference_id, status="confirmed", source="page",
                                              turn=task.turn_no)
            if can_transition(task.stage, Stage.VERIFY_COMPLETION):
                task.set_stage(Stage.VERIFY_COMPLETION)
        if any(f in task.observation.flags for f in HANDOFF_FLAGS):
            return {"task": task, "route": "handoff"}
    else:
        pr.no_progress_count = 0
        if isinstance(p, Research) and task.procedure and not task.procedure.verified:
            task.last_error = ("procedure is not fully verified: " + "; ".join(task.procedure.notes))[:300]
    return {"task": task, "route": "save_step"}


async def save_step(deps: AgentDeps, s: GraphState) -> dict:
    """Mid-loop checkpoint: a crash after this point resumes after this step."""
    await checkpoints.save(deps.store, s["task"], deps.config.recent_turns_window)
    return {}


# ---------------------------------------------------------------------------- progress / stuck


async def progress_check(deps: AgentDeps, s: GraphState) -> dict:
    task = s["task"]
    cfg = deps.config
    pr = task.progress
    reason = None
    if pr.dont_know_count >= 1:
        reason = "user does not know the answer"
    elif pr.repeat_question_count >= 2:
        reason = "same question asked twice with no answer"
    elif len(pr.recent_proposal_hashes) >= 3 and len(set(pr.recent_proposal_hashes[-3:])) == 1:
        reason = "same step proposed three times"
    elif pr.no_progress_count >= 6:
        reason = "no progress in six steps"
    elif pr.steps_in_stage > cfg.max_stage_steps:
        reason = "stage open too long"
    if reason:
        task.stuck.level += 1
        task.stuck.reason = reason
        pr.dont_know_count = pr.repeat_question_count = pr.no_progress_count = pr.steps_in_stage = 0
        pr.recent_proposal_hashes = []
        return {"task": task, "route": "assist"}
    if budget_exceeded(task, cfg.limits):
        return {"route": "budget_stop"}
    if must_yield(s.get("inner_steps", 0), s.get("started", time.monotonic()), cfg.caps):
        return {"route": "yield"}
    return {"route": "load_context"}


async def assist(deps: AgentDeps, s: GraphState) -> dict:
    """Stuck ladder. Each rung changes the approach; the same wording is never repeated."""
    task = s["task"]
    cfg = deps.config
    level, reason = task.stuck.level, task.stuck.reason
    user_stuck = "user" in reason or "question" in reason
    if level <= 1:
        instr = ("The user is stuck. Ask the current question again in simpler words and say where to find it."
                 if user_stuck else
                 "Your recent steps made no progress. Re-observe the page first: use read, or run_script with "
                 "find_validation_errors, list_form_controls or detect_modal_overlay; scroll if content is missing; "
                 "then act on the same element with a different locator (role, label or text).")
        return {"task": task, "assist": instr, "route": "load_context"}
    if level == 2:
        instr = ("Ask a yes/no question or offer 2-3 short choices instead." if user_stuck else
                 "Take the alternate official path: navigate to PROCEDURE official_url again, or to another official "
                 "page from SOURCES, or research with refresh=true for the official online portal.")
        return {"task": task, "assist": instr, "route": "load_context"}
    if level == 3 and not user_stuck:
        return {"task": task, "route": "load_context", "assist":
                "Ask the user ONE precise question that unblocks the page (what they see on the screen, or which "
                "option applies to them). Do not suggest a helpline or a family member."}
    task.status = Status.WAITING_USER
    if level == 3:
        out = [OutMessage(template="stuck_alternatives")]
    else:
        if not user_stuck:
            task.status = Status.NEEDS_HUMAN
        await deps.store.schedule_job(task.task_id, deps.clock() + cfg.reminder_delay_s, "reminder")
        out = [OutMessage(template="parked")]
    return {"task": task, "outbox": out, "route": "compose"}


# ---------------------------------------------------------------------------- yield points


async def wait(deps: AgentDeps, s: GraphState) -> dict:
    task, d = s["task"], s["decision"]
    p: Wait = d.proposal
    task.status = Status.SCHEDULED
    await deps.store.schedule_job(task.task_id, deps.clock() + p.seconds, "wake", {"why": p.reason_en})
    return {"task": task, "outbox": [OutMessage(say_en=d.say_en or p.reason_en, say_target=d.say_target)]}


def _handoff_kind(s: GraphState) -> str:
    d, v, task = s.get("decision"), s.get("verdict"), s["task"]
    if d is not None and isinstance(d.proposal, HandoffProposal):
        return d.proposal.handoff_kind
    if v is not None and getattr(v, "handoff_kind", None):
        return v.handoff_kind
    flags = task.observation.flags if task.observation else []
    return next((f for f in HANDOFF_FLAGS if f in flags), "takeover")


def _on_screen_steps(obs) -> OutMessage | None:
    """'Tap the X box, type it there, then press Y' from the real page (labels are page text)."""
    if obs is None:
        return None
    field = next((f.label for f in obs.fields if f.label and f.type not in ("hidden", "checkbox", "radio")), "")
    buttons = [b for b in obs.buttons if b and len(b) <= 40]
    commit = [b for b in buttons if any(w in b.lower() for w in ("otp", "login", "log in", "sign in", "verify",
                                                                   "submit", "continue", "next", "upload"))]
    button = (commit or buttons or [""])[0]
    if not field and not button:
        return None
    return OutMessage(kind="handoff", template="handoff_steps" if field else "handoff_button",
                      params={"field": field[:60], "button": button})


async def handoff(deps: AgentDeps, s: GraphState) -> dict:
    """Give the browser to the user (live mode). The agent never sees OTP/captcha/payment values."""
    task = s["task"]
    kind = _handoff_kind(s)
    obs = task.observation
    steps = _on_screen_steps(obs)
    if task.pending_handoff and task.pending_handoff.kind == kind:
        # Already waiting on this step and the user is still stuck: guide, don't repeat the same line.
        task.status = Status.WAITING_USER
        if deps.browser.has_session(task.task_id):
            await deps.browser.set_control(task.task_id, "user")  # brings the window forward again
        deps.emit("handoff", task, state="requested", kind=kind)
        return {"task": task, "outbox": [steps or OutMessage(kind="handoff", template="handoff_how")]}
    task.pending_handoff = Handoff(kind=kind, page_hash=obs.page_hash if obs else "")
    task.control = "user"
    task.status = Status.WAITING_USER
    if deps.browser.has_session(task.task_id):
        await deps.browser.set_control(task.task_id, "user")
    if can_transition(task.stage, Stage.AWAITING_USER_INPUT):
        task.set_stage(Stage.AWAITING_USER_INPUT)
    await deps.store.audit(task.task_id, "handoff", {"kind": kind})
    deps.emit("handoff", task, state="requested", kind=kind)
    out = [OutMessage(kind="handoff", template=f"handoff_{kind}")]
    if steps:
        out.append(steps)
    return {"task": task, "outbox": out}


async def finalize(deps: AgentDeps, s: GraphState) -> dict:
    task, d = s["task"], s["decision"]
    p: Complete = d.proposal
    ref = p.reference_id or task.reference_id
    task.reference_id = ref
    task.set_stage(Stage.COMPLETED)
    task.status = Status.DONE
    task.current_question = None
    await deps.store.cancel_jobs(task.task_id, "reminder")
    if deps.browser.has_session(task.task_id):
        if deps.config.screenshot_milestones and (png := await deps.browser.screenshot(task.task_id)):
            task.artifact_ids.append(await deps.save_png(task.task_id, png, "completion receipt", kind="receipt"))
        await deps.browser.close(task.task_id)
    receipt = {"reference_id": ref, "service": task.service, "summary": d.say_en or p.summary_en,
               "url": task.observation.url if task.observation else None}
    art = await deps.memory.artifacts.put(user_id=task.user_id, session_id=task.session_id, task_id=task.task_id,
                                          kind="receipt_text", data=json.dumps(receipt), mime="application/json",
                                          title=f"result {ref or ''}".strip())
    task.artifact_ids.append(art.artifact_id)
    if ref:
        await deps.store.schedule_job(task.task_id, deps.clock() + deps.config.follow_up_delay_s, "follow_up")
    await deps.store.audit(task.task_id, "completed", {"reference_id": ref})
    deps.emit("status", task, status="done", reference_id=ref)
    out = [OutMessage(kind="info", template="completed", params={"ref": ref})] if ref else []
    if not ref or (d.say_en and "reference" not in d.say_en.lower()):
        out.append(OutMessage(say_en=d.say_en or p.summary_en, say_target=d.say_target))
    return {"task": task, "outbox": out}


async def budget_stop(deps: AgentDeps, s: GraphState) -> dict:
    task = s["task"]
    task.status = Status.WAITING_USER
    if task.progress.budget_extensions >= 2:
        task.status = Status.NEEDS_HUMAN
        await deps.store.schedule_job(task.task_id, deps.clock() + deps.config.reminder_delay_s, "reminder")
        return {"task": task, "outbox": [OutMessage(template="parked")]}
    task.current_question = Question(kind="yes_no", purpose="budget", text_en="Shall I continue?")
    return {"task": task, "outbox": [OutMessage(kind="question", template="budget_exceeded", choices=["Yes", "No"])]}


async def yield_turn(deps: AgentDeps, s: GraphState) -> dict:
    task = s["task"]
    await deps.store.schedule_job(task.task_id, deps.clock(), "continue")
    task.status = Status.RUNNING
    deps.emit("progress", task, step="continuing")  # the app shows it; nothing is spoken
    return {"task": task, "outbox": []}
