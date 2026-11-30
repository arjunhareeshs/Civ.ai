"""Fixed stage transition table. Back-edges are explicit; anything else is rejected by `guard`."""

from __future__ import annotations

from .state import Stage

S = Stage

TRANSITIONS: dict[Stage, frozenset[Stage]] = {
    S.UNDERSTAND_REQUEST: frozenset({S.IDENTIFY_TYPE, S.CHECK_ELIGIBILITY, S.COLLECT_INFORMATION, S.RESEARCH}),
    S.IDENTIFY_TYPE: frozenset({S.CHECK_ELIGIBILITY, S.COLLECT_INFORMATION, S.RESEARCH}),
    S.CHECK_ELIGIBILITY: frozenset({S.COLLECT_INFORMATION, S.RESEARCH}),
    S.COLLECT_INFORMATION: frozenset({S.CHECK_ELIGIBILITY, S.RESEARCH, S.BROWSER_STEP}),
    # research-only tasks ("compare two insurance plans") may complete straight from research
    S.RESEARCH: frozenset({S.COLLECT_INFORMATION, S.BROWSER_STEP, S.VERIFY_COMPLETION, S.COMPLETED}),
    S.BROWSER_STEP: frozenset({
        S.AWAITING_USER_INPUT, S.AWAITING_CONFIRMATION, S.COLLECT_INFORMATION,
        S.RESEARCH, S.VERIFY_COMPLETION,
    }),
    S.AWAITING_USER_INPUT: frozenset({S.BROWSER_STEP, S.COLLECT_INFORMATION}),
    S.AWAITING_CONFIRMATION: frozenset({S.BROWSER_STEP, S.COLLECT_INFORMATION, S.VERIFY_COMPLETION}),
    S.VERIFY_COMPLETION: frozenset({S.COMPLETED, S.BROWSER_STEP}),
    S.COMPLETED: frozenset(),
    S.NEEDS_HUMAN_VISIT: frozenset({S.COLLECT_INFORMATION}),
}

# Any live stage may escalate to a human visit.
_TERMINAL = {S.COMPLETED, S.NEEDS_HUMAN_VISIT}


def can_transition(src: Stage, dst: Stage) -> bool:
    if src == dst:
        return True
    if dst == S.NEEDS_HUMAN_VISIT and src not in _TERMINAL:
        return True
    return dst in TRANSITIONS[src]


def allowed_next(src: Stage) -> list[str]:
    nxt = set(TRANSITIONS[src])
    if src not in _TERMINAL:
        nxt.add(S.NEEDS_HUMAN_VISIT)
    return sorted(s.value for s in nxt)
