"""Turn a page into a text observation the LLM can read: text first, screenshots are the exception.

Flags (otp, captcha, payment, face_auth, login, upload) and masked fields come from
knowledge/ui_signals.yaml; nothing site-specific lives here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from functools import cache

from ...agent.state import BrowserObservation, FieldObs
from ...knowledge import ui_signals
from ...memory.privacy import looks_sensitive, mask
from . import scripts
from .schemas import ScriptId

TEXT_LIMIT = 2500
SCRIPT_TIMEOUT_S = 8.0

log = logging.getLogger("bolseva.browser")


@cache
def _flag_rx() -> dict[str, re.Pattern]:
    return {k: re.compile("|".join(f"(?:{p})" for p in v), re.I) for k, v in ui_signals().page_flags.items()}


@cache
def _sensitive_rx() -> re.Pattern:
    return re.compile("|".join(re.escape(w) for w in ui_signals().sensitive_field_words), re.I)


def detect_flags(text: str, fields: list[FieldObs], probe: dict | None = None) -> list[str]:
    blob = text + " " + " ".join(f"{f.label} {f.type}" for f in fields)
    flags = [name for name, rx in _flag_rx().items() if rx.search(blob)]
    probe = probe or {}
    if probe.get("otp_field") and "otp" not in flags:
        flags.append("otp")
    if probe.get("captcha") and "captcha" not in flags:
        flags.append("captcha")
    if probe.get("password_field") and "login" not in flags:
        flags.append("login")
    if (probe.get("file_input") or any(f.type == "file" for f in fields)) and "upload" not in flags:
        flags.append("upload")
    return flags


def mask_field_value(label: str, ftype: str, value: str) -> str:
    if not value or value == "****":
        return value
    if ftype == "password" or _sensitive_rx().search(label):
        return mask(value) if any(c.isdigit() for c in value) else "****"
    if looks_sensitive(value):  # an identifier-shaped value, whatever the field is called
        return mask(value)
    return value  # known secrets are also scrubbed by the caller (AgentDeps)


def page_hash(obs: BrowserObservation) -> str:
    blob = json.dumps(
        [obs.url, obs.heading, [(f.label, f.value) for f in obs.fields], obs.buttons, obs.errors, obs.text[:500]],
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def build_observation(raw: dict) -> BrowserObservation:
    """raw: {url, title, heading, fields, buttons, links, errors, dialogs, tables, text, tabs, probe}"""
    fields = [
        FieldObs(
            label=(f.get("label") or f.get("name") or "(unlabelled)")[:120],
            type=f.get("type", "text"),
            value=mask_field_value(f.get("label", ""), f.get("type", "text"), f.get("value", "")),
            required=bool(f.get("required")),
            options=f.get("options", [])[:40],
        )
        for f in raw.get("fields", [])
    ]
    text = re.sub(r"\s+", " ", raw.get("text", "")).strip()[:TEXT_LIMIT]
    obs = BrowserObservation(
        url=raw.get("url", ""),
        title=raw.get("title", "")[:200],
        heading=raw.get("heading", "")[:200],
        fields=fields,
        buttons=[b for b in raw.get("buttons", []) if b][:30],
        links=[a for a in raw.get("links", []) if a][:40],
        errors=list(raw.get("errors", []))[:10],
        dialogs=[d[:160] for d in raw.get("dialogs", [])][:5],
        tables=[[[c for c in row] for row in t] for t in raw.get("tables", [])][:3],
        text=text,
        tabs=raw.get("tabs", 1),
    )
    obs.flags = detect_flags(obs.text, obs.fields, raw.get("probe"))
    obs.page_hash = page_hash(obs)
    return obs


async def _run_script(page, script_id: ScriptId, args=None, default=None):
    """One page.evaluate, bounded: a busy page can hang a script, but never the observation."""
    try:
        return await asyncio.wait_for(scripts.run(page, script_id, args), SCRIPT_TIMEOUT_S)
    except Exception:  # noqa: BLE001
        log.warning("browser script %s failed", script_id, exc_info=True)
        return default


async def observe_page(page, tabs: int = 1) -> BrowserObservation:
    """Run the reviewed scripts concurrently and assemble one observation."""
    summary, fields, errors, text, probe, tables, overlay = await asyncio.gather(
        _run_script(page, ScriptId.GET_ACCESSIBILITY_SUMMARY, default={}),
        _run_script(page, ScriptId.LIST_FORM_CONTROLS, default=[]),
        _run_script(page, ScriptId.FIND_VALIDATION_ERRORS, default=[]),
        _run_script(page, ScriptId.EXTRACT_VISIBLE_TEXT, {"max": TEXT_LIMIT}, default=""),
        _run_script(page, ScriptId.DETECT_LOGIN_OR_OTP, default={}),
        _run_script(page, ScriptId.GET_TABLE_ROWS, {"max_rows": 10}, default=[]),
        _run_script(page, ScriptId.DETECT_MODAL_OVERLAY, default=[]),
    )
    raw = {
        **summary,
        "fields": fields,
        "errors": errors,
        "text": text,
        "probe": probe,
        "tables": tables,
        "tabs": tabs,
    }
    raw["dialogs"] = (summary.get("dialogs") or []) + overlay
    return build_observation(raw)
