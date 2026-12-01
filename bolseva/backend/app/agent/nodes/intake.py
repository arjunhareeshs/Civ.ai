"""Intake nodes: everything between an event arriving and the agent deciding what to do.

ingest -> (handle_command | understand -> update_facts | apply_approval | handle_silence |
           handle_timer | resume_handoff | load_context)
"""

from __future__ import annotations

import json
import logging
import re

from ...llm.types import LLMError
from ...memory.privacy import Context, is_credential_word, protect
from ...memory.summarizer import last_agent_turn
from ...tools.registry import ToolError
from ..language import detect_language
from .. import parsers
from ..deps import AgentDeps
from ..prompts import load as load_prompt
from ..proposals import Decision, SlotUpdate, Understanding, _CALL
from ..state import Budgets, Fact, GraphState, OutMessage, Question, Stage, Status, StuckState, TaskState, Turn
from ..state_machine import can_transition
from ..verification import completion_evidence, success_shown

log = logging.getLogger("bolseva.agent")


def _slot_sensitive(task: TaskState, slot: str | None) -> bool:
    """The procedure (from official sources) says this slot is sensitive."""
    if not slot or task.procedure is None:
        return False
    return any(i.slot == slot and i.sensitive for i in task.procedure.required_info)


def privacy_context(task: TaskState) -> Context:
    """What the agent is waiting for decides how strictly the next utterance is protected."""
    q = task.current_question
    handoff = task.pending_handoff.kind if task.pending_handoff else None
    asked = bool(q and q.purpose == "slot" and is_credential_word(q.slot))  # "What is the PIN?"
    on_step = handoff in ("otp", "login", "payment")  # the user is doing it on the page, still talking
    sensitive = bool(q and q.purpose in ("slot", "readback") and _slot_sensitive(task, q.slot))
    return Context(sensitive_answer=sensitive, credential_answer=asked, credential_step=on_step and not asked)


# ---------------------------------------------------------------------------- ingest


async def ingest(deps: AgentDeps, s: GraphState) -> dict:
    """Dedupe, protect (vault identifiers, drop credentials), detect language, log.
    Raw identifiers and credentials never pass this node."""
    task, ev = s["task"], s["event"]
    seen = await deps.store.event_status(ev.event_id)
    if seen is True:
        return {"route": "duplicate"}

    out: list[OutMessage] = []
    secrets: list[dict[str, str]] = []
    replay = task.last_event_id == ev.event_id  # crashed mid-turn earlier; state already has it
    if ev.text:
        pr = protect(ev.text, privacy_context(task))
        if not replay:
            for item in pr.of("identifier"):
                ref = await deps.vault.put(task.task_id, "id", item.value)
                secrets.append({"ref": ref.ref, "masked": ref.masked, "shape": item.shape})
            if pr.of("credential"):
                out.append(OutMessage(kind="info", template="secret_dropped"))
        ev = ev.model_copy(update={"text": pr.text})

    if seen is None:
        await deps.store.append_event(ev)  # the log only ever holds redacted text

    if ev.kind == "user_message" and ev.text and not replay:
        info = detect_language(ev.text)
        task.lang.detected, task.lang.script = info.lang, info.script
        task.lang.confidence, task.lang.mixed = info.confidence, info.mixed
        if not task.lang.locked and info.confidence >= 0.6:
            task.lang.user_pref = info.lang
        task.turn_no += 1
        task.budgets.turns += 1
        task.recent_turns.append(Turn(role="user", text_en=ev.text, text_original=ev.text, lang=info.lang,
                                      turn=task.turn_no))
        if not task.goal_original:
            task.goal_original = ev.text[:300]
        await deps.memory.conversation.add(role="user", text_en=ev.text, text_original=ev.text, lang=info.lang,
                                           session_id=task.session_id, task_id=task.task_id,
                                           message_id=f"u:{ev.event_id}",
                                           meta={k: ev.payload[k] for k in ("stt_confidence",) if k in ev.payload})
    task.last_event_id = ev.event_id
    return {"task": task, "event": ev, "outbox": out, "route": ev.kind, "secrets_in_turn": secrets}


def route_after_ingest(s: GraphState) -> str:
    if s.get("route") == "duplicate":
        return "end"
    ev = s["event"]
    if ev.kind == "user_message":
        return "handle_command" if parsers.detect_command(ev.text) else "understand"
    return {
        "approval": "apply_approval", "silence": "handle_silence",
        "handoff_done": "resume_handoff", "timer": "handle_timer",
    }.get(ev.kind, "load_context")


# ---------------------------------------------------------------------------- commands


async def handle_command(deps: AgentDeps, s: GraphState) -> dict:
    """repeat / back / stop / human / tasks / switch language. No LLM."""
    task = s["task"]
    cmd = parsers.detect_command(s["event"].text)
    out: list[OutMessage] = []
    route = "compose"

    if cmd == "repeat":
        last = last_agent_turn(task)
        if last:
            same = last.lang == task.lang.user_pref
            out.append(OutMessage(say_en=last.text_en, say_target=last.text_original if same else None))
        else:
            out.append(OutMessage(template="repeat_none"))
    elif cmd == "back":
        user_facts = [(k, f) for k, f in task.facts.items()
                      if f.status == "confirmed" and f.source == "user" and not f.secret_ref]
        if not user_facts:
            out.append(OutMessage(template="nothing_to_go_back"))
        else:
            _, f = max(user_facts, key=lambda kv: kv[1].turn)
            f.status, f.value = "needed", None
            task.current_question = None
            task.pending_approval = None
            out.append(OutMessage(template="went_back"))
            route = "load_context"
    elif cmd == "stop":
        task.pending_approval = None
        task.status = Status.WAITING_USER
        out.append(OutMessage(template="stopped"))
    elif cmd == "human":
        helpline = (task.procedure.helpline if task.procedure else None) or deps.config.helpline
        out.append(OutMessage(template="helpline", params={"helpline": helpline}) if helpline
                   else OutMessage(template="helpline_unknown"))
    elif cmd == "tasks":
        lines = await deps.memory.tasks.all(task.user_id)
        if not lines:
            out.append(OutMessage(template="no_tasks"))
        else:
            ta = task.lang.user_pref == "ta"
            items = "; ".join(f"{(l.goal_original if ta else l.goal)[:50]} ({l.status})" for l in lines[:5])
            out.append(OutMessage(template="open_tasks", params={"n": len(lines), "items": items}))
    elif cmd in ("switch_ta", "switch_en"):
        task.lang.user_pref = "ta" if cmd == "switch_ta" else "en"
        task.lang.locked = True
        await deps.store.save_profile(task.user_id, {"lang": task.lang.user_pref, "lang_locked": True})
        await deps.memory.users.remember(task.user_id, "language", task.lang.user_pref, consented=True)
        out.append(OutMessage(template="lang_switched"))
        if task.current_question and task.current_question.purpose == "slot":
            q = task.current_question
            out.append(OutMessage(kind="question", say_en=q.text_en, choices=q.choices))
    return {"task": task, "outbox": out, "route": route}


# ---------------------------------------------------------------------------- understand


def _fallback_understanding(text: str, q: Question | None) -> Understanding:
    kind = "answer"
    if parsers.is_dont_know(text):
        kind = "dont_know"
    elif parsers.clear_yes(text):
        kind = "yes"
    elif parsers.clear_no(text):
        kind = "no"
    und = Understanding(text_en=text, answer_kind=kind, confidence=0.5)
    if q and q.slot and kind == "answer":
        if (v := _implied_value(q, text, und)) is not None:
            und.slot_updates = [SlotUpdate(slot=q.slot, value=v)]
    return und


def _overrides(und: Understanding, text: str) -> Understanding:
    short = len(text.split()) <= 4  # "இல்ல, நான் செக் பண்ணனும்..." is a correction, not "no"
    if parsers.is_dont_know(text):
        und.answer_kind = "dont_know"
    elif short and parsers.clear_yes(text) and und.answer_kind in ("answer", "other", "no"):
        und.answer_kind = "yes"
    elif short and parsers.clear_no(text) and und.answer_kind in ("answer", "other", "yes"):
        und.answer_kind = "no"
    if parsers.is_emergency(text):
        und.emergency = True
    return und


async def understand(deps: AgentDeps, s: GraphState) -> dict:
    task, ev = s["task"], s["event"]
    q = task.current_question
    text = ev.text or ""
    payload = {
        "utterance": text,
        "current_question": q.model_dump(include={"slot", "kind", "text_en", "choices", "digits_len", "purpose"})
        if q else None,
        "known_facts": sorted(task.facts),
        "expected_slots": [i.slot for i in task.procedure.required_info] if task.procedure else [],
        "language_hint": task.lang.detected,
    }
    try:
        und = await deps.llm.generate_json(json.dumps(payload, ensure_ascii=False), Understanding,
                                           system=load_prompt("understand"), prefer="fast", temperature=0)
        task.budgets.llm_calls += 1
    except LLMError as e:
        log.warning("understand fell back to parsers: %s", e)
        und = _fallback_understanding(text, q)
    und = _overrides(und, text)

    if task.recent_turns and task.recent_turns[-1].role == "user":
        task.recent_turns[-1].text_en = und.text_en
    if not task.goal_en and task.turn_no <= 1:
        task.goal_en = und.text_en[:300]
    if und.region and not task.region:
        task.region = und.region[:60]
    if task.status in (Status.WAITING_USER, Status.SCHEDULED):
        task.status = Status.RUNNING
    return {"task": task, "understanding": und}


# ---------------------------------------------------------------------------- update_facts


def _implied_value(q: Question, text: str, und: Understanding) -> str | None:
    if q.slot and "month" in q.slot:
        m = parsers.parse_month(text) or parsers.parse_month(und.text_en)
        return str(m) if m else None
    if q.kind == "number":
        return parsers.extract_digits(text) or None
    if q.kind == "yes_no":
        return {"yes": "yes", "no": "no"}.get(und.answer_kind)
    if q.kind == "choice":
        for c in q.choices:
            if c.lower() in text.lower() or c.lower() in und.text_en.lower():
                return c
        return None
    return und.text_en.strip() or None


def _progress_made(task: TaskState) -> None:
    p = task.progress
    p.last_fact_turn = task.turn_no
    p.dont_know_count = 0
    p.repeat_question_count = 0
    task.stuck = StuckState()


def _invalidate_dependents(task: TaskState, slot: str) -> None:
    for f in task.facts.values():
        if slot in f.depends_on and f.status == "confirmed":
            f.status = "needed"


def _readback_question(slot: str, n: int | None, text: str) -> Question:
    return Question(slot=slot, kind="yes_no", purpose="readback", digits_len=n, text_en=text)


def _apply_update(task: TaskState, u: SlotUpdate, q: Question | None, text: str, out: list[OutMessage]) -> str:
    """Returns ok | readback | invalid."""
    slot, value = u.slot, u.value.strip()
    if "[ID" in value or "[REMOVED]" in value:
        return "ok"  # protected values are bound by handle, never copied as text
    direct = bool(q and q.slot == slot)
    prev = task.facts.get(slot)
    if prev and prev.secret_ref:
        return "ok"
    if "month" in slot:
        m = parsers.parse_month(value) or (parsers.parse_month(text) if direct else None)
        if m:
            value = str(m)
    llm_digits = re.sub(r"\D", "", value)
    is_number = (direct and q.kind == "number") or (len(llm_digits) >= 6 and len(llm_digits) == len(value.replace(" ", "")))
    if is_number:
        det = parsers.extract_digits(text)
        if direct and det and llm_digits and llm_digits not in det:
            out.append(OutMessage(template="number_mismatch"))
            q.attempts += 1
            return "invalid"
        digits = llm_digits or det
        n = q.digits_len if direct else None
        if not digits or (n and len(digits) != n):
            out.append(OutMessage(template="invalid_digits", params={"n": n or ""}))
            if q:
                q.attempts += 1
            return "invalid"
        if prev and prev.status == "confirmed" and prev.value != digits:
            _invalidate_dependents(task, slot)
        task.facts[slot] = Fact(value=digits, status="pending_readback", turn=task.turn_no,
                                depends_on=prev.depends_on if prev else [])
        task.current_question = _readback_question(
            slot, n, f"Is the {slot.replace('_', ' ')} {parsers.group_digits(digits)}?")
        out.append(OutMessage(kind="question", template="readback_digits",
                              params={"digits": parsers.group_digits(digits)}, choices=["Yes", "No"]))
        return "readback"
    corrected = bool(prev and prev.status == "confirmed" and prev.value != value)
    task.facts[slot] = Fact(value=value, status="confirmed", turn=task.turn_no,
                            depends_on=prev.depends_on if prev else [])
    if corrected:
        _invalidate_dependents(task, slot)
        out.append(OutMessage(template="fact_updated"))
    return "ok"


async def _bind_secret(deps: AgentDeps, task: TaskState, slot: str, digits_len: int | None, sec: dict,
                       out: list[OutMessage]) -> None:
    """A protected value answers `slot`: keep it as that fact (vault handle) and read it back.

    Read back in full only when the user just said it and the procedure does not mark the slot
    sensitive (they need to hear it to catch a mistake); otherwise only the last four. The full
    form is spoken only; the transcript, recent turns and LLM see the masked form."""
    value = await deps.vault.resolve(sec["ref"])
    if digits_len and sec["shape"] == "digits" and len(value) != digits_len:
        out.append(OutMessage(template="invalid_digits", params={"n": digits_len}))
        return
    task.facts[slot] = Fact(secret_ref=sec["ref"], display=sec["masked"], status="pending_readback",
                            turn=task.turn_no)
    task.current_question = _readback_question(slot, digits_len, f"Is the {slot.replace('_', ' ')} correct?")
    if sec["shape"] == "digits" and not _slot_sensitive(task, slot):
        out.append(OutMessage(kind="question", template="readback_digits", choices=["Yes", "No"],
                              params={"digits": parsers.group_digits(value)},
                              log_params={"digits": sec["masked"]}))
    else:
        out.append(OutMessage(kind="question", template="readback_masked", choices=["Yes", "No"],
                              params={"last4": " ".join(sec["masked"][-4:])}))


_PLACEHOLDER = re.compile(r"\[ID [^\]]*\]")


async def _turn_digits(deps: AgentDeps, text: str, secrets: list[dict]) -> str:
    """All digits the user said this turn, in order: vaulted runs are put back where they were
    ("[ID ***3876]. 195" -> the full number), spoken words count ("double eight")."""
    values = [await deps.vault.resolve(sec["ref"]) for sec in secrets if sec.get("shape") == "digits"]
    it = iter(values)
    restored = _PLACEHOLDER.sub(lambda m: f" {next(it, '')} ", text)
    return parsers.extract_digits(restored)


def _strip_prefix(digits: str, n: int) -> str:
    """A country / trunk prefix in front of a number of the right length: 91XXXXXXXXXX, 0XXXXXXXXXX."""
    if len(digits) == n + 2 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == n + 1 and digits.startswith("0"):
        return digits[1:]
    return digits


async def _collect_number(deps: AgentDeps, task: TaskState, q: Question, text: str, secrets: list[dict],
                          out: list[OutMessage]) -> bool:
    """Answer an open number question, also when the number comes in several pieces.

    Returns True when this turn was handled here (complete, partial or too long)."""
    n = q.digits_len
    said = await _turn_digits(deps, text, secrets)
    have = await deps.vault.resolve(q.partial_ref) if q.partial_ref else ""
    if not said:
        if not have:
            return False  # not a number answer; the normal path handles it
        # "What did you get?" while we hold part of the number: say where we are.
        out.append(OutMessage(template="number_partial",
                              params={"have": len(have), "need": n - len(have), "last": " ".join(have[-4:])}))
        return True
    said = _strip_prefix(said, n)
    digits = said if len(said) >= n else _strip_prefix(have + said, n)  # a full number restarts the count
    if len(digits) < n:
        q.partial_ref = (await deps.vault.put(task.task_id, "partial", digits)).ref
        out.append(OutMessage(template="number_partial",
                              params={"have": len(digits), "need": n - len(digits), "last": " ".join(digits[-4:])}))
        return True
    q.partial_ref = None
    if len(digits) > n:
        q.attempts += 1
        out.append(OutMessage(template="number_too_long", params={"heard": len(digits), "n": n}))
        return True
    ref = await deps.vault.put(task.task_id, "id", digits)
    await _bind_secret(deps, task, q.slot, n, {"ref": ref.ref, "masked": ref.masked, "shape": "digits"}, out)
    return True


def _secret_target(task: TaskState, q: Question | None, und: Understanding, sec: dict) -> tuple[str, int | None] | None:
    """Which slot is this protected value for? The open question first, then the LLM's slot updates."""
    if q and q.slot and (q.purpose == "readback" or (q.purpose == "slot" and (
            q.kind == "number" or _slot_sensitive(task, q.slot)))):
        return q.slot, q.digits_len
    for u in und.slot_updates:
        if "[ID" in u.value or sec["masked"][-4:] in u.value:
            return u.slot, None
    return None


async def update_facts(deps: AgentDeps, s: GraphState) -> dict:
    task, ev, und = s["task"], s["event"], s["understanding"]
    q = task.current_question
    out: list[OutMessage] = []
    text = ev.text or ""

    def done(route: str) -> dict:
        return {"task": task, "outbox": out, "route": route}

    if und.emergency:
        task.status = Status.WAITING_USER
        out.append(OutMessage(kind="info", template="emergency"))
        return done("compose")
    if und.distress:
        helpline = (task.procedure.helpline if task.procedure else None) or deps.config.helpline
        out.append(OutMessage(template="distress", params={"helpline": helpline}) if helpline
                   else OutMessage(template="distress_no_helpline"))

    stt = ev.payload.get("stt_confidence")
    if stt is not None and stt < 0.6:
        task.progress.stt_failures += 1
        buttons = (q.choices or (["Yes", "No"] if q.kind == "yes_no" else [])) if q else []
        out.append(OutMessage(template="noisy", choices=buttons if task.progress.stt_failures >= 2 else []))
        return done("compose")
    task.progress.stt_failures = 0

    if task.pending_approval:
        return done("apply_approval")

    secrets = s.get("secrets_in_turn") or []
    if q and q.purpose == "slot" and q.kind == "number" and q.digits_len:
        if await _collect_number(deps, task, q, text, secrets, out):
            return done("compose")
    if secrets:
        sec = secrets[0]
        if (target := _secret_target(task, q, und, sec)) is not None:
            await _bind_secret(deps, task, target[0], target[1], sec, out)
            return done("compose")
        # Unprompted: keep it (masked, usable later by handle) and tell the user not to say IDs aloud.
        name = "id_number" if "id_number" not in task.facts else f"id_number_{len(task.facts)}"
        task.facts[name] = Fact(secret_ref=sec["ref"], display=sec["masked"], status="confirmed", turn=task.turn_no)
        out.append(OutMessage(kind="info", template="sensitive_spoken"))

    if q and q.purpose == "readback":
        f = task.facts.get(q.slot or "")
        new_digits = [u for u in und.slot_updates if u.slot == q.slot and re.sub(r"\D", "", u.value)]
        if und.answer_kind == "yes" and f and not new_digits:
            f.status = "confirmed"
            task.current_question = None
            _progress_made(task)
            return done("load_context")
        if new_digits and not (f and f.secret_ref):
            orig = Question(slot=q.slot, kind="number", digits_len=q.digits_len, text_en=q.text_en)
            r = _apply_update(task, new_digits[0], orig, text, out)
            return done("compose" if r in ("readback", "invalid") else "progress_check")
        if und.answer_kind == "no" and f:
            task.facts[q.slot] = Fact(status="needed")
            kind = q.ask_kind or "number"
            again = q.text_en if q.ask_kind else f"Please say the {(q.slot or '').replace('_', ' ')} again."
            task.current_question = Question(slot=q.slot, kind=kind, digits_len=q.digits_len, choices=q.choices,
                                             text_en=again)
            out.append(OutMessage(kind="question", say_en=again, choices=q.choices))
            return done("compose")
        out.append(OutMessage(template="approval_unclear", choices=["Yes", "No"]))
        return done("compose")

    if q and q.purpose in ("resume", "budget", "consent"):
        if und.answer_kind == "yes":
            if q.purpose == "budget":
                task.budgets = Budgets()
                task.progress.budget_extensions += 1
            if q.purpose == "consent" and q.pending_memory:
                ok = await deps.memory.users.remember(task.user_id, q.pending_memory["key"],
                                                      q.pending_memory["value"], consented=True)
                if ok:
                    out.append(OutMessage(template="remembered"))
            task.current_question = None
            return done("load_context")
        if und.answer_kind == "no":
            task.current_question = None
            if q.purpose == "consent":
                return done("load_context")
            task.status = Status.WAITING_USER
            out.append(OutMessage(template="stopped"))
            return done("compose")

    if und.answer_kind == "dont_know":
        task.progress.dont_know_count += 1
        return done("progress_check")

    updates = list(und.slot_updates)
    if q and q.slot and not any(u.slot == q.slot for u in updates) and und.answer_kind in ("answer", "yes", "no", "other"):
        if (v := _implied_value(q, text, und)) is not None:
            updates.append(SlotUpdate(slot=q.slot, value=v))

    filled = False
    for u in updates:
        r = _apply_update(task, u, q, text, out)
        if r in ("invalid", "readback"):
            return done("compose")
        filled = True
    if q and q.slot and any(u.slot == q.slot for u in updates):
        task.current_question = None
    if filled:
        _progress_made(task)
    elif q and und.answer_kind not in ("question", "new_goal"):
        task.progress.repeat_question_count += 1
    return done("progress_check")


# ---------------------------------------------------------------------------- approvals


async def apply_approval(deps: AgentDeps, s: GraphState) -> dict:
    """Only a clear yes, bound to a live, unexpired approval for this exact page, approves."""
    task, ev = s["task"], s["event"]
    und: Understanding | None = s.get("understanding")
    appr = task.pending_approval
    if appr is None:
        if ev.kind == "approval":
            return {"task": task, "outbox": [OutMessage(template="no_pending_approval")], "route": "compose"}
        return {"task": task, "route": "load_context"}

    page = task.observation.page_hash if task.observation else ""
    stale_page = appr.kind == "action" and appr.page_hash and page != appr.page_hash
    if deps.now() > appr.expires_at or stale_page:
        task.pending_approval = None
        await deps.store.audit(task.task_id, "approval_expired", {"approval_id": appr.approval_id})
        return {"task": task, "outbox": [OutMessage(template="approval_expired")], "route": "load_context"}

    if ev.kind == "approval":
        yes = bool(ev.payload.get("approved")) and ev.payload.get("approval_id") == appr.approval_id
        no = not yes
    else:
        text = ev.text or ""
        no = parsers.clear_no(text) or bool(und and und.answer_kind == "no")
        yes = not no and (parsers.clear_yes(text) or bool(
            und and und.answer_kind == "yes" and und.confidence >= 0.9 and not parsers.is_hedged(text)))

    if yes:
        appr.approved = True
        if appr.kind == "domain" and appr.host and appr.host not in task.approved_domains:
            task.approved_domains.append(appr.host)
            deps.browser.set_policy(task.task_id, task.approved_domains)
        await deps.store.audit(task.task_id, "approval_granted",
                               {"approval_id": appr.approval_id, "kind": appr.kind, "summary": appr.summary_en})
        deps.emit("approval", task, state="granted", approval_id=appr.approval_id)
        if task.stage == Stage.AWAITING_CONFIRMATION:
            task.set_stage(Stage.BROWSER_STEP)
        from ..proposals import Browser

        return {"task": task, "decision": Decision(proposal=Browser(call=_CALL.validate_python(appr.proposal))),
                "route": "guard"}
    if no:
        task.pending_approval = None
        task.status = Status.WAITING_USER
        await deps.store.audit(task.task_id, "approval_rejected", {"approval_id": appr.approval_id})
        deps.emit("approval", task, state="rejected", approval_id=appr.approval_id)
        if can_transition(task.stage, Stage.COLLECT_INFORMATION):
            task.set_stage(Stage.COLLECT_INFORMATION)
        return {"task": task, "outbox": [OutMessage(template="approval_rejected")], "route": "compose"}
    return {"task": task, "outbox": [OutMessage(template="approval_unclear", choices=["Yes", "No"])],
            "route": "compose"}


# ---------------------------------------------------------------------------- silence / timers / handoff


async def handle_silence(deps: AgentDeps, s: GraphState) -> dict:
    task = s["task"]
    if float(s["event"].payload.get("seconds", 0)) >= 20:
        task.status = Status.WAITING_USER
        await deps.store.schedule_job(task.task_id, deps.clock() + deps.config.reminder_delay_s, "reminder")
        return {"task": task, "outbox": [OutMessage(template="parked")], "route": "compose"}
    return {"task": task, "outbox": [OutMessage(template="silence_prompt")], "route": "compose"}


async def handle_timer(deps: AgentDeps, s: GraphState) -> dict:
    task = s["task"]
    reason = s["event"].payload.get("reason")
    if reason == "follow_up":
        # The agent checks the real status itself; nothing is assumed.
        task.status = Status.RUNNING
        ref = task.reference_id or "the request"
        return {"task": task, "route": "load_context",
                "assist": (f"Follow-up: check the current status of {ref} using the official status page or "
                           "research (purpose=status_check), then tell the user in one short sentence. "
                           "If status cannot be checked online, say how they can check it.")}
    if reason == "reminder":
        if task.status in (Status.DONE, Status.FAILED, Status.NEEDS_HUMAN):
            return {"task": task, "route": "compose"}
        task.current_question = Question(kind="yes_no", purpose="resume", text_en="Shall we continue?")
        goal = task.goal_original if task.lang.user_pref == "ta" else (task.goal_en or task.goal_original)
        return {"task": task, "route": "compose",
                "outbox": [OutMessage(kind="question", template="resume", params={"goal": goal[:80]},
                                      choices=["Yes", "No"])]}
    task.status = Status.RUNNING
    return {"task": task, "route": "load_context"}


async def resume_handoff(deps: AgentDeps, s: GraphState) -> dict:
    """The user says they finished the OTP/captcha step. Resume only if the page really changed."""
    task = s["task"]
    h = task.pending_handoff
    if h is None:
        return {"task": task, "route": "load_context"}
    try:
        obs = await deps.browser.observe(task.task_id)
        from ...tools.registry import ToolResult

        obs = (await deps.scrub_result(task.task_id, ToolResult(ok=True, observation=obs))).observation
    except ToolError:
        obs = None
    # A file put into the page's file input does not always change the page; the attach itself
    # (done by the backend from the user's upload) is the evidence for an upload handoff.
    ev = s.get("event")
    attached = h.kind == "upload" and bool(ev and ev.payload.get("attached_upload"))
    if obs is None or (h.page_hash and obs.page_hash == h.page_hash and not attached):
        return {"task": task, "outbox": [OutMessage(template="handoff_not_done")], "route": "compose"}
    if obs.errors and not success_shown(obs):
        # e.g. "Invalid OTP": the step is not done; say what the page says and keep the user in control.
        task.observation = obs
        h.page_hash = obs.page_hash
        task.checkpoint = {"tool": "handoff", "target": h.kind, "outcome": "error", "url": obs.url,
                           "errors": [e[:120] for e in obs.errors[:3]]}
        deps.emit("checkpoint", task, **task.checkpoint)
        return {"task": task, "outbox": [OutMessage(template="handoff_error", params={"error": obs.errors[0][:100]})],
                "route": "compose"}
    await deps.browser.set_control(task.task_id, "agent")
    task.observation = obs
    task.pending_handoff = None
    task.control = "agent"
    task.status = Status.RUNNING
    if can_transition(task.stage, Stage.BROWSER_STEP):
        task.set_stage(Stage.BROWSER_STEP)
    if task.submitted and (ref := completion_evidence(obs)):
        task.reference_id = ref
        task.facts["reference_id"] = Fact(value=ref, status="confirmed", source="page", turn=task.turn_no)
        task.set_stage(Stage.VERIFY_COMPLETION)
    await deps.store.audit(task.task_id, "handoff_done", {"kind": h.kind})
    deps.emit("handoff", task, state="returned", kind=h.kind)
    return {"task": task, "outbox": [OutMessage(template="handoff_resumed")], "route": "load_context"}
