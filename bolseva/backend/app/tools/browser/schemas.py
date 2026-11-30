"""Typed browser tool calls. The LLM fills one of these per step; nothing else reaches Playwright.

There is no free-JavaScript tool: `run_script` takes a `script_id` from a reviewed registry.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field


class LocatorKind(StrEnum):
    ROLE = "role"
    LABEL = "label"
    TEXT = "text"
    PLACEHOLDER = "placeholder"
    TEST_ID = "test_id"


class Target(BaseModel):
    """How to find an element: accessibility first (role + name, label), never coordinates."""

    kind: LocatorKind
    value: str = Field(min_length=1, max_length=300)  # accessible name, label text, visible text...
    role: str | None = None  # for kind=role: button, link, checkbox, radio, combobox, tab...
    exact: bool = False

    def describe(self) -> str:
        return f"{self.role or self.kind.value} '{self.value}'"


class ExpectedState(BaseModel):
    url_changes: bool = False
    visible_text: list[str] = Field(default_factory=list, max_length=5)
    target_appears: Target | None = None

    def is_empty(self) -> bool:
        return not (self.url_changes or self.visible_text or self.target_appears)


class ScriptId(StrEnum):
    EXTRACT_VISIBLE_TEXT = "extract_visible_text"
    LIST_FORM_CONTROLS = "list_form_controls"
    GET_ACCESSIBILITY_SUMMARY = "get_accessibility_summary"
    FIND_VALIDATION_ERRORS = "find_validation_errors"
    GET_TABLE_ROWS = "get_table_rows"
    DETECT_LOGIN_OR_OTP = "detect_login_or_otp"
    DETECT_MODAL_OVERLAY = "detect_modal_overlay"
    DETECT_SCROLL_CONTAINER = "detect_scroll_container"


class Navigate(BaseModel):
    tool: Literal["navigate"] = "navigate"
    url: str = Field(min_length=8, max_length=2000)
    profile: Literal["interactive", "fast_read"] = "interactive"  # fast_read blocks images/fonts/media


class Read(BaseModel):
    tool: Literal["read"] = "read"
    target: Target | None = None
    max_characters: int = Field(default=4000, ge=100, le=20000)


class Write(BaseModel):
    """Type into a field. Use `fact` for anything the user told us (secrets resolved at fill time)."""

    tool: Literal["write"] = "write"
    target: Target
    value: str | None = Field(default=None, max_length=2000)
    fact: str | None = None


class Touch(BaseModel):
    tool: Literal["touch"] = "touch"
    target: Target
    action: Literal["click", "check", "uncheck", "select"] = "click"
    option: str | None = None  # for select: the visible option text
    fact: str | None = None  # for select: take the option from a fact
    expected: ExpectedState | None = None


class Press(BaseModel):
    tool: Literal["press"] = "press"
    key: Literal["Enter", "Tab", "Escape", "ArrowDown", "ArrowUp", "PageDown", "PageUp", "Space"]


class WaitForState(BaseModel):
    tool: Literal["wait_for_state"] = "wait_for_state"
    target: Target | None = None
    visible_text: str | None = None
    timeout_ms: int = Field(default=7000, ge=500, le=20000)


class Screenshot(BaseModel):
    tool: Literal["screenshot"] = "screenshot"
    reason: Literal["user_review", "error", "visual_verification"] = "user_review"
    full_page: bool = False


class RunScript(BaseModel):
    tool: Literal["run_script"] = "run_script"
    script_id: ScriptId
    arguments: dict[str, str | int | bool] = Field(default_factory=dict)


class Scroll(BaseModel):
    """Load lazy content: scroll in bounded steps until the page stops growing."""

    tool: Literal["scroll"] = "scroll"
    max_steps: int = Field(default=8, ge=1, le=30)


class Back(BaseModel):
    tool: Literal["back"] = "back"


BrowserCall = Annotated[
    Union[Navigate, Read, Write, Touch, Press, WaitForState, Screenshot, RunScript, Scroll, Back],
    Field(discriminator="tool"),
]

READ_ONLY_TOOLS = {"read", "wait_for_state", "screenshot", "run_script", "scroll"}
TOOL_NAMES = ["navigate", "read", "write", "touch", "press", "wait_for_state", "screenshot",
              "run_script", "scroll", "back"]


def fact_of(call) -> str | None:
    return getattr(call, "fact", None)
