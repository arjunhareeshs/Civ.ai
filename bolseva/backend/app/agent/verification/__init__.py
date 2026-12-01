"""Did the step do what it should? Pure functions over before/after observations.

Success words and reference keywords come from knowledge/ui_signals.yaml.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cache

from ...knowledge import ui_signals
from ..state import BrowserObservation


@cache
def _success_rx() -> re.Pattern:
    return re.compile("|".join(f"(?:{w})" for w in ui_signals().success_words), re.I)


@cache
def _ref_rx() -> re.Pattern:
    kw = "|".join(re.escape(k) for k in ui_signals().reference_keywords)
    return re.compile(
        rf"\b(?:{kw})\s*(?:no\.?|number|id|#)?\s*(?:is\s*)?[:#-]?\s*([A-Z0-9][A-Z0-9/-]{{3,}})", re.I)


@dataclass(frozen=True)
class Check:
    ok: bool
    changed: bool
    reference_id: str | None = None
    notes: list[str] = field(default_factory=list)


def find_reference(text: str) -> str | None:
    for m in _ref_rx().finditer(text):
        cand = m.group(1).rstrip(".")
        if any(c.isdigit() for c in cand):
            return cand
    return None


def success_shown(obs: BrowserObservation | None) -> bool:
    return bool(obs and _success_rx().search(obs.text + " " + obs.heading))


def completion_evidence(obs: BrowserObservation) -> str | None:
    """A reference id shown together with a success message, or None."""
    if _success_rx().search(obs.text + " " + obs.heading):
        return find_reference(obs.text)
    return None


def check_step(call, before: BrowserObservation | None, after: BrowserObservation,
               expected_notes: list[str] | None = None) -> Check:
    tool = call.tool
    changed = before is None or before.page_hash != after.page_hash
    notes = list(expected_notes or [])
    if after.errors and tool in ("touch", "press"):
        notes.append("page shows errors: " + "; ".join(after.errors[:3]))
    if tool in ("navigate", "back", "press") and not changed:
        notes.append("the action had no visible effect on the page")
    if tool == "touch" and call.action == "click" and not changed:
        notes.append("the click had no visible effect on the page")
    return Check(not notes, changed, completion_evidence(after), notes)
