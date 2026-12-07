"""Removable top-layer observability plugin for inspecting STT, TTS, agent events, and tool logs.

To remove completely: delete the `backend/app/observability/` folder and remove the
`mount_trace_layer(...)` try/except block in `backend/app/api/server.py`.
It never touches the LangGraph agent flow or task state.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, Field


class VoiceTraceIn(BaseModel):
    session_id: str
    kind: str  # "stt" | "tts"
    text: str = ""
    lang: str = ""
    confidence: float | None = None
    voice_id: str | None = None
    mode: str | None = None  # "filler" | "narration" | "reply" | "final"
    extra: dict[str, Any] = Field(default_factory=dict)


def mount_trace_layer(app: FastAPI, *, store, bus) -> None:
    """Attach read-only trace endpoints + passive voice trace buffer on top of the app."""
    router = APIRouter(prefix="/api/trace", tags=["trace"])
    voice_buf: dict[str, deque[dict[str, Any]]] = defaultdict(lambda: deque(maxlen=250))

    async def _fetchall(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        if getattr(store, "dialect", "") != "sqlite":
            return []
        async with store._lock:
            cur = await store._db.execute(sql, params)
            cols = [c[0] for c in cur.description] if cur.description else []
            rows = await cur.fetchall()
        return [dict(zip(cols, r)) for r in rows]

    @router.post("/voice")
    async def record_voice_trace(body: VoiceTraceIn):
        voice_buf[body.session_id].append({
            "kind": body.kind,
            "text": body.text,
            "lang": body.lang,
            "confidence": body.confidence,
            "voice_id": body.voice_id,
            "mode": body.mode,
            "extra": body.extra,
            "at": time.time(),
        })
        return {"ok": True}

    @router.get("/sessions")
    async def list_trace_sessions(limit: int = 30):
        rows = await _fetchall(
            """
            SELECT s.session_id, s.user_id, s.channel, s.lang, s.active_task_id,
                   s.status, s.started_at, s.ended_at, s.last_activity_at,
                   COUNT(m.seq) AS message_count
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.session_id
            GROUP BY s.session_id
            ORDER BY COALESCE(s.last_activity_at, s.started_at) DESC
            LIMIT ?
            """,
            (max(1, min(limit, 100)),),
        )
        return {"sessions": rows}

    @router.get("/sessions/{sid}")
    async def get_session_trace(sid: str):
        sessions = await _fetchall("SELECT * FROM sessions WHERE session_id = ?", (sid,))
        if not sessions:
            raise HTTPException(404, "session not found")
        session = sessions[0]

        msgs_raw = await _fetchall(
            "SELECT seq, message_id, session_id, task_id, role, text_en, text_original, lang, kind, created_at, meta_json "
            "FROM messages WHERE session_id = ? ORDER BY seq ASC",
            (sid,),
        )
        messages: list[dict[str, Any]] = []
        task_ids: set[str] = set()
        if session.get("active_task_id"):
            task_ids.add(session["active_task_id"])
        for m in msgs_raw:
            if m.get("task_id"):
                task_ids.add(m["task_id"])
            try:
                meta = json.loads(m.pop("meta_json", None) or "{}")
            except ValueError:
                meta = {}
            messages.append({**m, "meta": meta})

        tools: list[dict[str, Any]] = []
        audits: list[dict[str, Any]] = []
        task_snapshot: dict[str, Any] | None = None
        if task_ids:
            placeholders = ",".join("?" for _ in task_ids)
            t_params = tuple(task_ids)
            ledger_rows = await _fetchall(
                f"SELECT idem_key, task_id, status, action_json, result_json, created_at, updated_at "
                f"FROM action_ledger WHERE task_id IN ({placeholders}) ORDER BY created_at ASC",
                t_params,
            )
            for r in ledger_rows:
                try:
                    action = json.loads(r.pop("action_json") or "{}")
                except ValueError:
                    action = {}
                try:
                    result = json.loads(r.pop("result_json") or "{}") if r.get("result_json") else None
                except ValueError:
                    result = None
                obs = (result or {}).get("observation") or {}
                tools.append({
                    **r,
                    "tool": action.get("tool") or ("web_search" if "service" in action else "unknown"),
                    "action": action,
                    "ok": (result or {}).get("ok"),
                    "error_kind": (result or {}).get("error_kind"),
                    "error": (result or {}).get("error"),
                    "replayed": (result or {}).get("replayed"),
                    "verification_notes": (result or {}).get("verification_notes") or [],
                    "url": obs.get("url"),
                    "page_title": obs.get("title"),
                    "flags": obs.get("flags") or [],
                })

            try:
                audit_rows = await _fetchall(
                    f"SELECT seq AS id, task_id, kind, payload_json AS data_json, created_at "
                    f"FROM task_events WHERE task_id IN ({placeholders}) AND kind LIKE 'audit.%' ORDER BY seq ASC",
                    t_params,
                )
                for a in audit_rows:
                    try:
                        data = json.loads(a.pop("data_json") or "{}")
                    except ValueError:
                        data = {}
                    audits.append({**a, "data": data})
            except Exception:  # noqa: BLE001
                audits = []

            active_tid = session.get("active_task_id") or next(iter(task_ids))
            t_rows = await _fetchall("SELECT state_json FROM tasks WHERE task_id = ?", (active_tid,))
            if t_rows:
                try:
                    ts = json.loads(t_rows[0]["state_json"])
                    obs = ts.get("observation") or {}
                    task_snapshot = {
                        "task_id": ts.get("task_id"),
                        "status": ts.get("status"),
                        "stage": ts.get("stage"),
                        "control": ts.get("control"),
                        "pending_handoff": ts.get("pending_handoff"),
                        "pending_approval": ts.get("pending_approval"),
                        "current_question": ts.get("current_question"),
                        "last_error": ts.get("last_error"),
                        "service": ts.get("service"),
                        "region": ts.get("region"),
                        "budgets": ts.get("budgets"),
                        "observation": {
                            "url": obs.get("url"),
                            "title": obs.get("title"),
                            "flags": obs.get("flags") or [],
                            "errors": obs.get("errors") or [],
                            "fields": [{"label": f.get("label"), "type": f.get("type"), "value": f.get("value")}
                                       for f in (obs.get("fields") or [])[:20]],
                            "buttons": (obs.get("buttons") or [])[:15],
                        } if obs else None,
                    }
                except ValueError:
                    task_snapshot = None

        bus_events = [
            ev.model_dump() for ev in getattr(bus, "history", [])
            if ev.session_id == sid or (ev.task_id and ev.task_id in task_ids)
        ]
        active_tool: dict[str, Any] | None = None
        for ev in bus_events:
            if ev.get("type") == "tool_start":
                active_tool = {**ev.get("data", {}), "at": ev.get("at")}
            elif ev.get("type") == "tool_end":
                active_tool = None

        llm_plans: list[dict[str, Any]] = []
        for a in audits:
            if a.get("kind") == "audit.llm_plan":
                d = a.get("data") or {}
                llm_plans.append({
                    "id": a.get("id"),
                    "task_id": a.get("task_id"),
                    "created_at": a.get("created_at"),
                    **d,
                })
            elif a.get("kind") == "audit.tool_call":
                d = a.get("data") or {}
                tools.append({
                    "idem_key": f"audit-{a.get('id')}",
                    "task_id": a.get("task_id"),
                    "tool": d.get("tool") or "tool",
                    "status": "done" if d.get("ok") else "error",
                    "ok": d.get("ok"),
                    "error": d.get("error"),
                    "error_kind": None if d.get("ok") else "error",
                    "url": (d.get("sources") or [None])[0],
                    "verification_notes": [d["detail"]] if d.get("detail") else [],
                    "action": d,
                    "created_at": a.get("created_at"),
                })
        tools.sort(key=lambda item: float(item.get("created_at") or 0))
        voice_events = list(voice_buf.get(sid, ()))

        timeline: list[dict[str, Any]] = []
        for m in messages:
            timeline.append({
                "ts": m["created_at"],
                "category": "stt" if m["role"] == "user" else "tts",
                "title": f"{'User (STT)' if m['role'] == 'user' else 'Agent (TTS/Reply)'} [{m['lang']}]",
                "detail": m.get("text_original") or m["text_en"],
                "subdetail": m["text_en"] if (m.get("text_original") and m["text_original"] != m["text_en"]) else "",
                "data": m,
            })
        for lp in llm_plans:
            dec = lp.get("decision") or {}
            act = dec.get("action") or ("error" if lp.get("error") else "plan")
            tgt = dec.get("target") or ""
            timeline.append({
                "ts": lp.get("created_at"),
                "category": "llm",
                "title": f"LLM Plan ({lp.get('model')}, {lp.get('latency_ms', '?')}ms) -> {act}",
                "detail": dec.get("reply_en") or lp.get("error") or tgt,
                "subdetail": f"target={tgt}" if tgt else "",
                "data": lp,
            })
        for t in tools:
            timeline.append({
                "ts": t["created_at"],
                "category": "tool",
                "title": f"Tool: {t['tool']} ({'OK' if t['ok'] else t['error_kind'] or t['status']})",
                "detail": t.get("url") or t["action"].get("service") or t["action"].get("target") or t["action"].get("url") or "",
                "subdetail": t.get("error") or "; ".join(t.get("verification_notes") or []),
                "data": t,
            })
        for v in voice_events:
            timeline.append({
                "ts": v["at"],
                "category": f"voice_{v['kind']}",
                "title": f"Voice {v['kind'].upper()} [{v.get('lang') or ''}] {v.get('mode') or ''}".strip(),
                "detail": v["text"],
                "subdetail": f"conf={v['confidence']}" if v.get("confidence") is not None else "",
                "data": v,
            })
        timeline.sort(key=lambda item: float(item.get("ts") or 0))

        summary = {
            "user_turns": sum(1 for m in messages if m["role"] == "user"),
            "agent_turns": sum(1 for m in messages if m["role"] == "agent"),
            "llm_calls": len(llm_plans),
            "tool_calls": len(tools),
            "tool_errors": sum(1 for t in tools if t.get("ok") is False),
            "handoffs": sum(1 for m in messages if m.get("kind") == "handoff"),
            "voice_stt_events": sum(1 for v in voice_events if v["kind"] == "stt"),
            "voice_tts_events": sum(1 for v in voice_events if v["kind"] == "tts"),
        }

        return {
            "session": session,
            "summary": summary,
            "active_tool": active_tool,
            "task": task_snapshot,
            "messages": messages,
            "llm_plans": llm_plans,
            "tools": tools,
            "audits": audits,
            "voice_events": voice_events,
            "bus_events": bus_events,
            "timeline": timeline,
        }

    app.include_router(router)
