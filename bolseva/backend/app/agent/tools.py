"""Agent tool catalogue: the one place a tool is declared.

Every tool the LLM can call is a ``ToolDef`` in ``CATALOGUE``. It says what the tool is for,
which ``PlanOut`` fields it takes, which executor runs it and which guard it passes. The rest is
derived from these two sources, so a tool is added or changed in one place:

* ``ActionKind``  - the Literal the LLM's choice is validated against
* ``PlanOut``     - field types/descriptions live here once; tool schemas copy them
* ``AGENT_TOOLS`` - native function declarations handed to the LLM (Gemini / OpenAI-style)

Handover: loop.py passes ``AGENT_TOOLS`` to ``LLMClient.generate_tool_step``; the provider turns
the model's function call into ``{"action": <tool name>, **args}``, which validates as ``PlanOut``;
``tool_for(plan.action)`` then tells the loop which executor runs it:

* ``search``  - official web research (SearchService / Tavily)
* ``browser`` - Playwright Chromium action (BrowserService), behind ``guard``
* ``control`` - no external effect: reply, ask, hand off, complete, remember, switch task
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field, field_validator

from ..browser import Scroll
from .state import HandoffKind, Stage

Executor = Literal["search", "browser", "control"]
Guard = Literal["none", "domain", "commit"]  # domain: navigation policy; commit: approval before submit


@dataclass(frozen=True)
class Param:
    name: str  # a PlanOut field
    required: bool = False
    description: str | None = None  # tool-specific wording; default is the PlanOut field's description
    enum: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    executor: Executor
    params: tuple[Param, ...] = ()
    guard: Guard = "none"
    stage: Stage | None = None  # stage a successful call advances to
    after_done: bool = False  # still allowed once the task is DONE (read-only)


SCROLL_DIRECTIONS: tuple[str, ...] = get_args(Scroll.model_fields["direction"].annotation)
HANDOFF_KINDS: tuple[str, ...] = get_args(HandoffKind)

# Fields every tool carries: the spoken reply plus optional task bookkeeping.
COMMON_PARAMS: tuple[Param, ...] = (
    Param("reply_en", required=True),
    Param("reply_ta", required=True),
    Param("service"),
    Param("goal_en"),
    Param("next_stage"),
)

CATALOGUE: tuple[ToolDef, ...] = (
    ToolDef("search", "Search official .gov.in/.nic.in sources for process, eligibility, or portal URL.", "search",
            (Param("target", True, "Contextual search query combining service, region, and user intent."),),
            stage=Stage.RESEARCH),
    ToolDef("navigate", "Open an official portal URL in the embedded single-instance browser.", "browser",
            (Param("target", True, "Full https:// URL to open."),),
            guard="domain", stage=Stage.BROWSER_STEP),
    ToolDef("read", "Read and inspect the current live browser observation, text, fields, and errors.", "browser",
            stage=Stage.BROWSER_STEP, after_done=True),
    ToolDef("scroll", "Scroll the current page or load lazy-loaded / infinite content.", "browser",
            (Param("target", True, "Scroll direction.", enum=SCROLL_DIRECTIONS),),
            stage=Stage.BROWSER_STEP),
    ToolDef("click", "Click a button, link, or pagination control using element ref like 'e3' or label.", "browser",
            (Param("target", True, "Element ref (e.g. 'e3') or visible label."),),
            guard="commit", stage=Stage.BROWSER_STEP),
    ToolDef("fill", "Fill a form input field. For protected facts, pass the slot name as value.", "browser",
            (Param("target", True, "Element ref or field label."), Param("value", True, "Text value or fact slot name.")),
            stage=Stage.BROWSER_STEP),
    ToolDef("select", "Choose an option from a dropdown/select control.", "browser",
            (Param("target", True, "Element ref or dropdown label."), Param("value", True, "Option label or value.")),
            stage=Stage.BROWSER_STEP),
    ToolDef("press", "Press a keyboard key such as Enter, Tab, Escape, or PageDown.", "browser",
            (Param("target", True, "Key name."),),
            guard="commit"),
    ToolDef("back", "Go back to the previous browser page.", "browser"),
    ToolDef("type", "Type into a field key by key (autocomplete boxes, masked inputs, fields that check as you type). "
            "Use fill for ordinary fields.", "browser",
            (Param("target", True, "Element ref or field label."), Param("value", True, "Text value or fact slot name.")),
            stage=Stage.BROWSER_STEP),
    ToolDef("clear", "Empty a form field before re-entering it.", "browser",
            (Param("target", True, "Element ref or field label."),),
            stage=Stage.BROWSER_STEP),
    ToolDef("check", "Tick a checkbox or choose a radio button.", "browser",
            (Param("target", True, "Element ref or label of the checkbox / radio option."),),
            stage=Stage.BROWSER_STEP),
    ToolDef("uncheck", "Untick a checkbox.", "browser",
            (Param("target", True, "Element ref or checkbox label."),),
            stage=Stage.BROWSER_STEP),
    ToolDef("hover", "Hover over a menu or element to reveal a dropdown menu or tooltip.", "browser",
            (Param("target", True, "Element ref or visible label."),),
            stage=Stage.BROWSER_STEP),
    ToolDef("find", "Scroll through the page, inner lists and lazy-loaded content until the given text is in view.", "browser",
            (Param("target", True, "Visible text to look for (a row, a service name, a button)."),),
            stage=Stage.BROWSER_STEP, after_done=True),
    ToolDef("wait", "Wait for slow content: give text to wait for, or empty to wait until loading spinners finish.", "browser",
            (Param("target", description="Text expected to appear, or empty string."),),
            after_done=True),
    ToolDef("dismiss", "Close a cookie banner, notification or advert popup that covers the page.", "browser"),
    ToolDef("reload", "Reload the current page (safe: never re-sends a submitted form).", "browser"),
    ToolDef("screenshot", "Take a screenshot and LOOK at it on the next step. Use when the page text is unclear: "
            "images, maps, charts, captchas to describe, odd layouts, or when an element cannot be found.", "browser",
            (Param("value", description="'full' for the whole page, else empty string for the visible screen."),),
            after_done=True),
    ToolDef("run_js", "Run READ-ONLY JavaScript on the page to extract data the PAGE text misses (table cells, "
            "attributes, hidden-in-layout text). It must only read and return a value; code that clicks, types, "
            "submits, navigates, uses the network or reads cookies is refused.", "browser",
            (Param("target", True, "A JS expression, or a function body that ends with `return <value>`."),),
            after_done=True),
    ToolDef("ask", "Ask the user for one missing detail needed to proceed.", "control",
            (Param("ask_slot"), Param("ask_digits"), Param("ask_secret"), Param("ask_choices"))),
    ToolDef("handoff", "Pause when OTP, CAPTCHA, login, biometric, upload, or payment requires direct user action on screen.", "control",
            (Param("handoff_kind", True), Param("handoff_reason"))),
    ToolDef("answer", "Reply directly to the user using grounded page observation or verified procedure.", "control",
            after_done=True),
    ToolDef("switch_task", "Switch to an existing task id or start a new goal.", "control",
            (Param("target", description="Existing task id."), Param("value", description="New goal, when starting one.")),
            after_done=True),
    ToolDef("remember", "Ask user permission to remember a preference like district or language.", "control",
            (Param("ask_slot", True), Param("value", True, "Value to remember."))),
    ToolDef("complete", "Propose task completion once evidence is on screen; runtime verifies with user before finishing.", "control",
            (Param("value", description="Reference number visible on page, else empty string."),)),
)

TOOLS: dict[str, ToolDef] = {t.name: t for t in CATALOGUE}

ActionKind = Literal[tuple(TOOLS)]  # type: ignore[valid-type]  # derived from the catalogue


def tool_for(action: str) -> ToolDef:
    try:
        return TOOLS[action]
    except KeyError:
        raise KeyError(f"unknown tool {action!r}") from None


class FactUpdate(BaseModel):
    slot: str
    value: str
    sensitive: bool = False


class PlanOut(BaseModel):
    """One ReAct decision: the chosen tool (``action``) and its arguments."""

    action: ActionKind = "answer"
    target: str = Field("", description="What the action operates on.")
    value: str = Field("", description="Value for the action.")
    reply_en: str = Field("", description="Short, natural spoken English status/reply without URLs or markdown.")
    reply_ta: str = Field("", description="Short, natural colloquial spoken Tamil reply in Tamil script.")
    service: str | None = Field(None, description="Service name if identified.")
    goal_en: str | None = Field(None, description="Short goal summary in English.")
    next_stage: Stage | None = Field(None, description="Optional next stage.")
    ask_slot: str | None = Field(None, description="snake_case name of the detail being asked for.")
    ask_digits: int | None = Field(None, description="Exact digit count when asking for a number.")
    ask_secret: bool = Field(False, description="True when the answer is sensitive (ID numbers).")
    ask_choices: list[str] = Field(default_factory=list, description="Short tap-able choices, if any.")
    handoff_kind: HandoffKind = Field("takeover", description="What the user must do on screen.")
    handoff_reason: str = Field("", description="Why the user must act.")
    facts_extracted: list[FactUpdate] = Field(default_factory=list)

    @field_validator("target", "value", "reply_en", "reply_ta", "handoff_reason", mode="before")
    @classmethod
    def _none_to_str(cls, v: Any) -> str:
        return "" if v is None else str(v)

    @field_validator("ask_choices", "facts_extracted", mode="before")
    @classmethod
    def _none_to_list(cls, v: Any) -> list:
        return [] if v is None else v

    @field_validator("ask_secret", mode="before")
    @classmethod
    def _none_to_bool(cls, v: Any) -> bool:
        return False if v is None else bool(v)

    @field_validator("handoff_kind", mode="before")
    @classmethod
    def _norm_handoff(cls, v: Any) -> str:
        s = str(v or "takeover").lower().strip()
        return s if s in HANDOFF_KINDS else "takeover"


_KEEP = ("type", "description", "enum", "items")


def _field_schemas() -> dict[str, dict[str, Any]]:
    """PlanOut's JSON schema per field, flattened to the subset every provider accepts."""
    full = PlanOut.model_json_schema()
    defs = full.get("$defs", {})

    def flat(s: dict[str, Any]) -> dict[str, Any]:
        if "$ref" in s:
            s = {**defs[s["$ref"].rsplit("/", 1)[-1]], **{k: v for k, v in s.items() if k != "$ref"}}
        if "anyOf" in s:  # Optional[X] -> X
            inner = next(o for o in s["anyOf"] if o.get("type") != "null")
            s = {**flat(inner), **{k: v for k, v in s.items() if k != "anyOf"}}
        out = {k: v for k, v in s.items() if k in _KEEP}
        if "items" in out:
            out["items"] = flat(out["items"])
        return out

    return {name: flat(s) for name, s in full["properties"].items()}


def declarations() -> list[dict[str, Any]]:
    """Native function declarations for the LLM, built from CATALOGUE + PlanOut."""
    fields = _field_schemas()
    decls = []
    for tool in CATALOGUE:
        props: dict[str, Any] = {}
        required: list[str] = []
        for p in (*COMMON_PARAMS, *tool.params):
            schema = dict(fields[p.name])
            if p.description:
                schema["description"] = p.description
            if p.enum:
                schema["enum"] = list(p.enum)
            props[p.name] = schema
            if p.required:
                required.append(p.name)
        decls.append({
            "name": tool.name,
            "description": tool.description,
            "parameters": {"type": "object", "properties": props, "required": required},
        })
    return decls


AGENT_TOOLS: list[dict[str, Any]] = declarations()


def tool_reference() -> str:
    """Markdown reference of every tool, generated from CATALOGUE (the prompt never drifts from it)."""
    fields = _field_schemas()
    rows = ["| `action` | Use it to | Fields |", "|---|---|---|"]
    for tool in CATALOGUE:
        parts = []
        for p in tool.params:
            desc = (p.description or fields[p.name].get("description", "")).replace("|", "/")
            enum = f" ({', '.join(f'`{e}`' for e in p.enum)})" if p.enum else ""
            parts.append(f"`{p.name}`{'' if p.required else ' (optional)'}: {desc}{enum}")
        rows.append(f"| `{tool.name}` | {tool.description.replace('|', '/')} | {'; '.join(parts) or '-'} |")
    return "\n".join(rows)
