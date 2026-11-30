"""Inner-loop caps: when one invocation must yield so it never runs away."""

from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass(frozen=True)
class LoopCaps:
    max_inner_steps: int = 8
    max_wall_s: float = 45.0


def must_yield(inner_steps: int, started: float, caps: LoopCaps) -> str | None:
    if inner_steps >= caps.max_inner_steps:
        return f"{inner_steps} steps this turn"
    if time.monotonic() - started >= caps.max_wall_s:
        return "wall-time cap"
    return None
