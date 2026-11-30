"""render(template_id, lang, **params). Every template must exist in every language.

A param may have a per-language variant: `label@ta` is used instead of `label` when lang is ta.
"""

from __future__ import annotations

from . import en, ta

_BY_LANG = {"en": en.T, "ta": ta.T}

missing = set(en.T) ^ set(ta.T)
if missing:  # fail at import, not in front of a user
    raise RuntimeError(f"templates missing in one language: {sorted(missing)}")


class _Safe(dict):
    def __missing__(self, key: str) -> str:
        return ""


def render(template_id: str, lang: str, **params: object) -> str:
    table = _BY_LANG.get(lang, en.T)
    resolved = {}
    for k, v in params.items():
        if "@" in k:
            continue
        resolved[k] = str(params.get(f"{k}@{lang}", v))
    return table[template_id].format_map(_Safe(resolved))


def exists(template_id: str) -> bool:
    return template_id in en.T
