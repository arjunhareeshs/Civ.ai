"""Output nodes: compose_reply (render in the user's language, validated) and checkpoint."""

from __future__ import annotations

import json
import re

from ...llm.types import LLMError
from ...memory.privacy import looks_sensitive
from ..language import tamil_ratio
from ..deps import AgentDeps
from ..executor import checkpoints
from ..proposals import ReplyText
from ..state import GraphState, OutMessage, Reply, TaskState, Turn
from ..templates import render

# Voice rule: short SENTENCES (spec < 15 words; slack for Tamil agglutination), and a bounded
# total so an explanation of steps still fits in one spoken reply.
MAX_SENTENCE_WORDS = 20
MAX_TOTAL_WORDS = 60

_TRANSLATE = (
    "Rewrite the English sentence as short, colloquial spoken Tamil in Tamil script, under 15 words. "
    "Do not add numbers, IDs or amounts. Return JSON {\"text\": ...}."
)


def _shorten(text: str) -> str:
    """Fit the voice rule without losing the answer: split long sentences at commas, then keep
    whole pieces up to the total limit."""
    pieces: list[str] = []
    for sent in re.split(r"(?<=[.!?।])\s+", text.strip()):
        words = sent.split()
        if len(words) <= MAX_SENTENCE_WORDS:
            pieces.append(sent)
            continue
        chunk: list[str] = []
        for part in re.split(r"(?<=[,;:])\s+", sent):
            if chunk and len(" ".join(chunk + [part]).split()) > MAX_SENTENCE_WORDS:
                pieces.append(" ".join(chunk).rstrip(",;:") + ".")
                chunk = []
            chunk.append(part)
        if chunk:
            pieces.append(" ".join(chunk))
    out: list[str] = []
    for p in pieces:
        if len(" ".join(out + [p]).split()) > MAX_TOTAL_WORDS:
            break
        out.append(p)
    return " ".join(out)


def _valid(text: str | None, lang: str) -> bool:
    if not text or not text.strip():
        return False
    if looks_sensitive(text):  # free LLM text never speaks an identifier or credential
        return False
    words = text.split()
    sentences = [x for x in re.split(r"(?<=[.!?।])\s+", text.strip()) if x]
    if len(words) > MAX_TOTAL_WORDS or any(len(x.split()) > MAX_SENTENCE_WORDS for x in sentences):
        return False
    if lang == "ta" and tamil_ratio(text) < 0.5:
        return False
    return True


async def _localize(deps: AgentDeps, task: TaskState, m: OutMessage, lang: str) -> str:
    first = m.say_target if lang != "en" else (m.say_en or m.say_target)
    if _valid(first, lang):
        return first
    if first and _valid(short := _shorten(first), lang):  # too long is fixable; never drop the answer
        return short
    if lang != "en" and m.say_en and not looks_sensitive(m.say_en):
        try:
            rt = await deps.llm.generate_json(json.dumps({"english": m.say_en}, ensure_ascii=False), ReplyText,
                                              system=_TRANSLATE, prefer="fast", temperature=0.2)
            task.budgets.llm_calls += 1
            if _valid(rt.text, lang):
                return rt.text
        except LLMError:
            pass
    if _valid(m.say_en, "en"):
        return m.say_en
    if m.say_en and _valid(short := _shorten(m.say_en), "en"):
        return short
    return render("fallback", lang)


async def compose_reply(deps: AgentDeps, s: GraphState) -> dict:
    task = s["task"]
    lang = task.lang.user_pref
    replies: list[Reply] = []
    for m in s.get("outbox", []):
        if m.template:
            logged = {**m.params, **m.log_params}
            text = render(m.template, lang, **m.params)
            log_text, en = render(m.template, lang, **logged), render(m.template, "en", **logged)
        else:
            en = m.say_en or m.say_target or ""
            text = log_text = await _localize(deps, task, m, lang)
        r = Reply(text=text, text_en=en, lang=lang, kind=m.kind, template=m.template, choices=m.choices)
        replies.append(r)
        # Only the masked form is remembered: recent turns feed the LLM packet.
        task.recent_turns.append(Turn(role="agent", text_en=en, text_original=log_text, lang=lang,
                                      turn=task.turn_no))
        await deps.memory.conversation.add(role="agent", text_en=en, text_original=log_text, lang=lang,
                                           session_id=task.session_id, task_id=task.task_id, kind=m.kind,
                                           meta={k: v for k, v in (("template", m.template), ("choices", m.choices))
                                                 if v})
        deps.emit("reply", task, text=log_text, lang=lang, kind=m.kind, choices=m.choices)
    return {"task": task, "replies": replies}


async def checkpoint(deps: AgentDeps, s: GraphState) -> dict:
    """Save state and mark the event processed in one transaction, then audit."""
    task, ev = s["task"], s["event"]
    await checkpoints.save(deps.store, task, deps.config.recent_turns_window, processed_event_id=ev.event_id)
    await deps.store.audit(task.task_id, "turn", {
        "event": ev.kind, "status": task.status, "stage": task.stage,
        "replies": [r.template or "llm" for r in s.get("replies", [])],
    })
    deps.emit("status", task, status=task.status.value, stage=task.stage.value)
    return {"task": task}
