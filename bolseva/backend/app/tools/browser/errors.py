"""Typed, recoverable browser errors. The kind tells verify/replan what to do next."""

from __future__ import annotations

from ..registry import ToolError

# kinds: locator | timeout | site_down | blocked | control | bad_args | other


class BrowserError(ToolError):
    pass


def control_error() -> BrowserError:
    return BrowserError("control", "the user is controlling the browser; wait until they hand it back")
