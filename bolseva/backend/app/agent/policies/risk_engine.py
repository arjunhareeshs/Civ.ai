"""Scores one browser tool call low / medium / high. High needs a spoken, explicit yes.

Commit words come from knowledge/ui_signals.yaml.
"""

from __future__ import annotations

import re
from functools import cache
from typing import Literal

from ...knowledge import ui_signals
from ..state import BrowserObservation

Risk = Literal["low", "medium", "high"]


@cache
def _commit_rx() -> re.Pattern:
    return re.compile("|".join(f"(?:{w})" for w in ui_signals().commit_words), re.I)


def is_commit_label(text: str | None) -> bool:
    return bool(text and _commit_rx().search(text))


def classify(call, obs: BrowserObservation | None) -> Risk:
    """`call` is a tools.browser.schemas BrowserCall."""
    tool = call.tool
    if tool == "touch" and call.action == "click":
        name = call.target.value
        role = (call.target.role or "").lower()
        if is_commit_label(name):
            # A link like "Register complaint" only navigates; a button commits.
            if role == "link" and obs is not None and name in obs.links:
                return "low"
            return "high"
        return "medium" if obs and "payment" in obs.flags else "low"
    if tool == "press" and (call.key or "").lower() == "enter":
        if obs and obs.fields and any(is_commit_label(b) for b in obs.buttons):
            return "high"
        return "medium"
    if tool in ("write", "touch"):
        return "medium" if obs and "payment" in obs.flags else "low"
    return "low"
