"""Deterministic parsers over the merged lexicon (knowledge/lexicon/*.yaml).

They cross-check the LLM and keep slot filling working when the LLM is down. No word lists
live in this file: add words or languages in the YAML files.
"""

from __future__ import annotations

import re
import unicodedata
from functools import cache

from ..knowledge import lexicon

_TOKEN_RE = re.compile(r"[\w஀-௿]+", re.UNICODE)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).lower()


@cache
def _tables():
    lx = lexicon()
    digit_words = {w.lower(): d for d, words in lx.digits.items() for w in words}
    months = {w.lower(): int(n) for n, words in lx.months.items() for w in words}
    return {
        "digits": digit_words,
        "mult": {k.lower(): v for k, v in lx.multipliers.items()},
        "months": months,
        "yes": {w.lower() for w in lx.yes},
        "yes_phrases": [p.lower() for p in lx.yes_phrases],
        "no": {w.lower() for w in lx.no},
        "hedges": [h.lower() for h in lx.hedges],
        "dont_know": [p.lower() for p in lx.dont_know],
        "commands": {k: [p.lower() for p in v] for k, v in lx.commands.items()},
        "emergency": [k.lower() for k in lx.emergency],
    }


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(_norm(text).replace("'", ""))


# -- numbers -------------------------------------------------------------------------


def extract_digits(text: str) -> str:
    """'four five 2 1', 'நாலு அஞ்சு', '௪௫' -> digits in order. 'double eight' -> '88'."""
    tb = _tables()
    out: list[str] = []
    repeat = 1
    for tok in _TOKEN_RE.findall(_norm(text)):
        if tok in tb["mult"]:
            repeat = tb["mult"][tok]
            continue
        if tok.isdigit():  # includes Tamil numerals ௦-௯
            digits = "".join(str(unicodedata.digit(c)) for c in tok)
            out.append(digits[0] * repeat + digits[1:] if repeat > 1 else digits)
        elif tok in tb["digits"]:
            out.append(tb["digits"][tok] * repeat)
        repeat = 1
    return "".join(out)


def group_digits(digits: str, size: int = 4) -> str:
    groups = [digits[i : i + size] for i in range(0, len(digits), size)]
    return ", ".join(" ".join(g) for g in groups)


def parse_month(text: str) -> int | None:
    months = _tables()["months"]
    for tok in _TOKEN_RE.findall(_norm(text)):
        if tok in months:
            return months[tok]
    m = re.fullmatch(r"\s*(\d{1,2})\s*", text)
    if m and 1 <= int(m.group(1)) <= 12:
        return int(m.group(1))
    return None


# -- yes / no / don't know -----------------------------------------------------------------


def is_hedged(text: str) -> bool:
    t = _norm(text)
    return any(re.search(rf"(?<!\w){re.escape(h)}(?!\w)", t) for h in _tables()["hedges"])


def clear_yes(text: str | None) -> bool:
    """A yes that is safe to treat as approval. 'hmm ok' and 'yes but wait' are not."""
    if not text:
        return False
    tb = _tables()
    toks = set(_tokens(text))
    if is_hedged(text) or toks & tb["no"]:
        return False
    t = _norm(text)
    return bool(toks & tb["yes"]) or any(p in t for p in tb["yes_phrases"])


def clear_no(text: str | None) -> bool:
    if not text:
        return False
    tb = _tables()
    toks = set(_tokens(text))
    return bool(toks & tb["no"]) and not (toks & tb["yes"])


def is_dont_know(text: str | None) -> bool:
    return bool(text) and any(p in _norm(text) for p in _tables()["dont_know"])


# -- commands ------------------------------------------------------------------------------


def detect_command(text: str | None) -> str | None:
    if not text:
        return None
    t = _norm(text).strip(" .!?")
    if len(t.split()) > 5:  # "stop my connection from next month" is a request, not a command
        return None
    for name, phrases in _tables()["commands"].items():
        if any(t == p or t.startswith(p + " ") or t.endswith(" " + p) for p in phrases):
            return name
    return None


def is_emergency(text: str | None) -> bool:
    return bool(text) and any(k in _norm(text) for k in _tables()["emergency"])


def slugify(label: str) -> str:
    """'Ration Card No. *' -> 'ration_card_no'. Used to match form fields to facts."""
    s = re.sub(r"[^\w஀-௿]+", "_", _norm(label)).strip("_")
    return re.sub(r"_+", "_", s)
