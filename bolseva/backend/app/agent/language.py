"""Detect English / Tamil / Tanglish per utterance. Dominant language wins; code-mix is normal.

Tanglish markers come from knowledge/lexicon/ta.yaml.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from typing import Literal

from ..knowledge import lexicon_for

_TAMIL = re.compile(r"[஀-௿]")
_LATIN = re.compile(r"[A-Za-z]")
_WORD = re.compile(r"[A-Za-z]+")


@cache
def _markers() -> frozenset[str]:
    return frozenset(w.lower() for w in lexicon_for("ta").markers)


@dataclass(frozen=True)
class LangInfo:
    lang: Literal["en", "ta"]
    script: Literal["tamil", "latin", "mixed"]
    confidence: float
    mixed: bool


def detect_language(text: str) -> LangInfo:
    ta = len(_TAMIL.findall(text))
    la = len(_LATIN.findall(text))
    total = ta + la
    if total == 0:
        return LangInfo("en", "latin", 0.3, False)
    if ta:
        ratio = ta / total
        script = "tamil" if ratio > 0.85 else "mixed"
        return LangInfo("ta", script, 0.6 + 0.4 * ratio, script == "mixed")
    words = [w.lower() for w in _WORD.findall(text)]
    hits = sum(1 for w in words if w in _markers())
    if hits >= 2 or (words and hits / len(words) >= 0.3):
        return LangInfo("ta", "latin", min(0.95, 0.55 + 0.1 * hits), True)
    return LangInfo("en", "latin", 0.9 if len(words) >= 3 else 0.6, False)


def tamil_ratio(text: str) -> float:
    ta = len(_TAMIL.findall(text))
    la = len(_LATIN.findall(text))
    return ta / (ta + la) if ta + la else 0.0
