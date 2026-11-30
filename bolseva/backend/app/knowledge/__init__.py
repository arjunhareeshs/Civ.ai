"""Generic, editable configuration (YAML next to this file), loaded once and cached:

  lexicon/*.yaml   words the parsers understand (digits, months, yes/no, commands...) per language
  ui_signals.yaml  what pages and buttons mean (commit words, OTP/captcha/payment pages, credentials)
  domains.yaml     which sites count as official

There are no service workflows and no ID-format catalogues here: services are learned at runtime
from official sources (memory/knowledge_cache.py) and privacy is context-driven (memory/privacy.py).
"""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

DIR = Path(__file__).parent

# Connection variable for the knowledge module
connection: Any = None


class Lexicon(BaseModel):
    digits: dict[str, list[str]] = Field(default_factory=dict)
    multipliers: dict[str, int] = Field(default_factory=dict)
    months: dict[int, list[str]] = Field(default_factory=dict)
    yes: list[str] = Field(default_factory=lambda: [
        "yes", "yeah", "yep", "sure", "ok", "okay", "correct", "proceed", "confirm",
        "haan", "sahi", "theek", "aama", "aamam", "sari",
    ])
    yes_phrases: list[str] = Field(default_factory=lambda: [
        "go ahead", "do it", "carry on", "submit", "kar do", "aama", "padunga",
    ])
    no: list[str] = Field(default_factory=lambda: [
        "no", "nope", "cancel", "stop", "dont", "nah", "nahi", "illa", "vendaam",
    ])
    hedges: list[str] = Field(default_factory=lambda: [
        "maybe", "perhaps", "think so", "not sure", "lagta hai", "therila", "paarkalam",
    ])
    dont_know: list[str] = Field(default_factory=lambda: [
        "dont know", "no idea", "not sure", "pata nahi", "theriyadhu", "puriyala",
    ])
    commands: dict[str, list[str]] = Field(default_factory=dict)
    emergency: list[str] = Field(default_factory=list)
    markers: list[str] = Field(default_factory=lambda: [
        "romba", "konjam", "adhigam", "kedaikkala", "venum", "paakanum", "pesu", "pesunga",
    ])

    def merge(self, other: "Lexicon") -> "Lexicon":
        out = self.model_copy(deep=True)
        for name in ("yes", "yes_phrases", "no", "hedges", "dont_know", "emergency", "markers"):
            getattr(out, name).extend(getattr(other, name))
        out.multipliers.update(other.multipliers)
        for k, v in other.digits.items():
            out.digits.setdefault(k, []).extend(v)
        for k, v in other.months.items():
            out.months.setdefault(k, []).extend(v)
        for k, v in other.commands.items():
            out.commands.setdefault(k, []).extend(v)
        return out


class UISignals(BaseModel):
    commit_words: list[str]
    page_flags: dict[str, list[str]]
    success_words: list[str]
    reference_keywords: list[str]
    sensitive_field_words: list[str]
    credential_words: list[str]


class DomainPolicy(BaseModel):
    official_suffixes: list[str]
    trusted: list[str] = Field(default_factory=list)
    blocked: list[str] = Field(default_factory=list)
    strict_subresources: bool = False


def _no_bools(node, where: str) -> None:
    """YAML turns bare yes/no/on/off into booleans; a word list must never contain one."""
    if isinstance(node, bool):
        raise ValueError(f"{where}: a bare yes/no/on/off became a boolean; quote it")
    if isinstance(node, dict):
        for k, v in node.items():
            _no_bools(k, where)
            _no_bools(v, f"{where}.{k}")
    elif isinstance(node, list):
        for v in node:
            _no_bools(v, where)


def _read(path: Path, word_lists: bool = True) -> dict:
    data = yaml.safe_load(path.read_text("utf-8")) or {}
    if word_lists:
        _no_bools(data, path.name)
    return data


def _load(name: str, word_lists: bool = True) -> dict:
    return _read(DIR / name, word_lists)


@cache
def lexicon() -> Lexicon:
    """All languages merged: fallback to default lexicon when files are removed."""
    merged = Lexicon()
    lex_dir = DIR / "lexicon"
    if lex_dir.exists():
        for f in sorted(lex_dir.glob("*.yaml")):
            merged = merged.merge(Lexicon.model_validate(_read(f)))
    return merged


@cache
def lexicon_for(lang: str) -> Lexicon:
    f = DIR / "lexicon" / f"{lang}.yaml"
    return Lexicon.model_validate(_read(f)) if f.exists() else Lexicon()


@cache
def ui_signals() -> UISignals:
    return UISignals.model_validate(_load("ui_signals.yaml"))


@cache
def domain_policy() -> DomainPolicy:
    return DomainPolicy.model_validate(_load("domains.yaml", word_lists=False))
