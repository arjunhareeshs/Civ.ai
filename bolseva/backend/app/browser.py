from __future__ import annotations

import contextlib
import mimetypes
import tempfile
from pathlib import Path

from .files import sanitize_filename, sniff_mime, unique_path
from .knowledge import ui_signals
from .live_view import LiveHub, LiveView
from .privacy import looks_sensitive, mask

# --- errors.py ---
"""Typed, recoverable browser errors. The kind tells verify/replan what to do next."""


from .agent.state import ErrorKind, NetworkSummary, ToolError, ToolResult

# kinds: locator | timeout | site_down | blocked | control | bad_args | other


class BrowserError(ToolError):
    pass


def control_error() -> BrowserError:
    return BrowserError("control", "the user is controlling the browser; wait until they hand it back")

# --- schemas.py ---
"""Typed browser tool calls. The LLM fills one of these per step; nothing else reaches Playwright.

`run_script` takes a `script_id` from a reviewed registry. `evaluate` runs agent-written
JavaScript, but only read-only code that passes `js_policy` (no clicks, submits, network,
storage, cookies or DOM writes), so it can never route around the approval guard.
"""


from enum import StrEnum
from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field


class LocatorKind(StrEnum):
    ROLE = "role"
    LABEL = "label"
    TEXT = "text"
    PLACEHOLDER = "placeholder"
    TEST_ID = "test_id"
    REF = "ref"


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
    """Type into a field. Use `fact` for anything the user told us (secrets resolved at fill time).

    mode=fill sets the value at once; mode=type sends real keystrokes (autocomplete, masked
    inputs, sites that validate on keyup); mode=clear empties the field.
    """

    tool: Literal["write"] = "write"
    target: Target
    value: str | None = Field(default=None, max_length=2000)
    fact: str | None = None
    mode: Literal["fill", "type", "clear"] = "fill"


class Touch(BaseModel):
    tool: Literal["touch"] = "touch"
    target: Target
    action: Literal["click", "check", "uncheck", "select", "hover", "double_click"] = "click"
    option: str | None = None  # for select: the visible option text
    fact: str | None = None  # for select: take the option from a fact
    expected: ExpectedState | None = None
    confirm_dialogs: bool = False  # accept a "Are you sure?" dialog (only for user-approved actions)


class Press(BaseModel):
    tool: Literal["press"] = "press"
    key: Literal["Enter", "Tab", "Escape", "ArrowDown", "ArrowUp", "PageDown", "PageUp", "Space"]
    confirm_dialogs: bool = False


class Find(BaseModel):
    """Scroll (page, inner containers, lazy lists) until text or an element is in view."""

    tool: Literal["find"] = "find"
    text: str = Field(min_length=1, max_length=300)
    max_steps: int = Field(default=12, ge=1, le=40)


class Dismiss(BaseModel):
    """Close cookie banners, newsletter / notification popups and other non-task overlays."""

    tool: Literal["dismiss"] = "dismiss"


class Reload(BaseModel):
    """Re-open the current address with GET (never re-posts a submitted form)."""

    tool: Literal["reload"] = "reload"


class Evaluate(BaseModel):
    """Read-only JavaScript: an expression, or a function body that `return`s a value."""

    tool: Literal["evaluate"] = "evaluate"
    script: str = Field(min_length=1, max_length=4000)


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
    """Scroll the page or active scroll container (down|up|top|bottom|auto)."""

    tool: Literal["scroll"] = "scroll"
    direction: Literal["down", "up", "top", "bottom", "auto"] = "down"
    steps: int = Field(default=1, ge=1, le=10)
    max_steps: int = Field(default=8, ge=1, le=30)


class Back(BaseModel):
    tool: Literal["back"] = "back"


BrowserCall = Annotated[
    Union[Navigate, Read, Write, Touch, Press, WaitForState, Screenshot, RunScript, Scroll, Back,
          Find, Dismiss, Reload, Evaluate],
    Field(discriminator="tool"),
]

READ_ONLY_TOOLS = {"read", "wait_for_state", "screenshot", "run_script", "scroll", "find", "evaluate"}
TOOL_NAMES = ["navigate", "read", "write", "touch", "press", "wait_for_state", "screenshot",
              "run_script", "scroll", "back", "find", "dismiss", "reload", "evaluate"]


def fact_of(call) -> str | None:
    return getattr(call, "fact", None)


# --- js_policy.py ---
"""What agent-written JavaScript may do: read the page. Anything that acts, writes, talks to the
network or touches credentials is refused before it reaches Chromium."""

import re as _re

JS_MAX_RESULT = 6000
_JS_DENY: tuple[tuple[str, str], ...] = (
    (r"\.\s*(click|submit|requestSubmit|focus|blur|dispatchEvent|reset|showModal|close|play|pause)\s*\(", "acts on the page"),
    (r"\b(fetch|XMLHttpRequest|WebSocket|EventSource|sendBeacon|importScripts|Worker|SharedWorker)\b", "uses the network"),
    (r"\b(cookie|localStorage|sessionStorage|indexedDB|caches|credentials)\b", "reads stored credentials"),
    (r"\b(eval|Function|setTimeout|setInterval|requestAnimationFrame|import)\s*\(", "runs dynamic code"),
    (r"\bopen\s*\(|\bpostMessage\b|\blocation(\s*\.\s*\w+)?\s*=(?!=)|\blocation\s*\.\s*(assign|replace|reload)\s*\(|"
     r"\bhistory\s*\.\s*(back|forward|go|pushState|replaceState)\b", "navigates"),
    (r"\b(setAttribute|removeAttribute|toggleAttribute|appendChild|removeChild|replaceChild|insertBefore|"
     r"insertAdjacent\w*|replaceWith|remove|append|prepend|before|after|execCommand|setRangeText|"
     r"select|setSelectionRange|attachShadow|write|writeln)\s*\(", "changes the page"),
    (r"(\.\s*(value|checked|selected|selectedIndex|innerHTML|outerHTML|innerText|textContent|src|href|action|"
     r"disabled|hidden|style|className|files|defaultValue|onclick|onsubmit)|\[\s*['\"]\w+['\"]\s*\])\s*"
     r"(=(?!=)|\+=|-=)", "changes the page"),
    (r"\btype\s*===?\s*['\"]password['\"]|\bpassword\b", "reads password fields"),
)


def js_policy(script: str) -> str | None:
    """Why `script` may not run, or None. Deliberately conservative: false refusals are cheap."""
    for rx, why in _JS_DENY:
        if _re.search(rx, script, _re.I):
            return why
    return None


def js_wrap(script: str) -> str:
    """An expression becomes `() => (expr)`; a body with `return` becomes an async function."""
    s = script.strip().rstrip(";")
    if _re.match(r"^(async\s+)?(\(|function\b|\w+\s*=>)", s):
        return s
    if _re.search(r"\breturn\b", s):
        return "async () => {" + s + "\n}"
    return "() => (" + s + ")"

# --- base.py ---
"""The browser interface the agent depends on. Real (Playwright) and fake implementations match it."""


from typing import Literal, Protocol

from .agent.state import BrowserObservation, FieldObs
from .agent.state import ErrorKind, NetworkSummary, ToolError, ToolResult

Controller = Literal["agent", "user"]


class BrowserService(Protocol):
    async def execute(self, task_id: str, call, value: str | None) -> ToolResult:
        """Run ONE typed call (schemas.BrowserCall), wait for real signals, observe again.
        `value` is the resolved fill value (may be a secret; never logged).
        Raises BrowserError(kind=locator|timeout|site_down|blocked|control|bad_args|other)."""
        ...

    async def observe(self, task_id: str) -> BrowserObservation: ...

    async def screenshot(self, task_id: str, full_page: bool = False, fmt: str = "png") -> bytes | None: ...

    def set_policy(self, task_id: str, approved_domains: list[str]) -> None: ...

    async def set_control(self, task_id: str, who: Controller) -> None: ...

    def control(self, task_id: str) -> Controller: ...

    def has_session(self, task_id: str) -> bool: ...

    async def attach_file(self, task_id: str, name: str, mime: str, data: bytes) -> bool:
        """Put a user-uploaded file into the page's file input (upload handoff). False if the
        task has no browser or the page has no file input."""
        ...

    async def close(self, task_id: str) -> None: ...

    async def shutdown(self) -> None: ...

# --- network.py ---
"""Record request failures, HTTP errors and page errors around each action.

A submit can fail at the API even when the button click "worked"; this makes that visible.
"""


from .agent.state import ErrorKind, NetworkSummary, ToolError, ToolResult

_TRACKED = {"document", "xhr", "fetch"}


class NetworkRecorder:
    def __init__(self) -> None:
        self.failed: list[str] = []
        self.http_errors: list[str] = []
        self.page_errors: list[str] = []
        self.blocked: list[str] = []

    def attach(self, page) -> None:
        page.on("requestfailed", self._on_failed)
        page.on("response", self._on_response)
        page.on("pageerror", self._on_pageerror)

    def _on_failed(self, request) -> None:
        if request.resource_type in _TRACKED:
            self.failed.append(f"{request.resource_type} {request.url[:150]} ({request.failure or 'failed'})")

    def _on_response(self, response) -> None:
        try:
            if response.status >= 400 and response.request.resource_type in _TRACKED:
                self.http_errors.append(f"{response.status} {response.url[:150]}")
        except Exception:  # noqa: BLE001
            pass

    def _on_pageerror(self, err) -> None:
        self.page_errors.append(str(err)[:200])

    def reset(self) -> None:
        self.failed.clear()
        self.http_errors.clear()
        self.page_errors.clear()
        self.blocked.clear()

    def summary(self) -> NetworkSummary:
        return NetworkSummary(failed_requests=self.failed[-5:], http_errors=self.http_errors[-5:],
                              page_errors=self.page_errors[-3:])

# --- py ---
"""Masked screenshots: password, OTP and ID inputs are blacked out before pixels leave Chromium."""


from functools import cache



@cache
def mask_selectors() -> list[str]:
    sel = ["input[type=password]", "input[autocomplete=one-time-code]"]
    for w in ui_signals().sensitive_field_words:
        sel += [f"input[name*={w} i]", f"input[id*={w} i]", f"input[aria-label*={w} i]",
                f"input[placeholder*={w} i]"]
    return sel


async def capture(page, full_page: bool = False, *, fmt: str = "png") -> bytes:
    """Masked screenshot. Full-page captures first force lazy images in so they are not blank."""
    if full_page:
        with contextlib.suppress(Exception):
            await load_lazy(page, max_steps=10)
    masks = [page.locator(s) for s in mask_selectors()]
    if fmt == "jpeg":  # ~5x smaller: what the planning model looks at
        return await page.screenshot(full_page=full_page, mask=masks, type="jpeg", quality=70)
    return await page.screenshot(full_page=full_page, mask=masks, type="png")

# --- py ---
"""Reviewed, read-only page  The agent picks one by `script_id`; it can never send JavaScript.

None of these read password/OTP values, hidden inputs, cookies or storage.
"""



_VIS = "const vis = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));"
_LABEL = r"""
const labelFor = el => {
  if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return l.innerText.trim(); }
  const wrap = el.closest('label'); if (wrap) return wrap.innerText.trim();
  const by = el.getAttribute('aria-labelledby');
  if (by) { const l = document.getElementById(by); if (l) return l.innerText.trim(); }
  const direct = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
  if (direct) return direct.trim();
  const prev = el.previousElementSibling;
  if (prev && ['LABEL','SPAN','STRONG','B','P','DIV'].includes(prev.tagName)) {
    const t = (prev.innerText || '').trim();
    if (t && t.length <= 80) return t;
  }
  const td = el.closest('td');
  if (td && td.previousElementSibling) {
    const t = (td.previousElementSibling.innerText || '').trim();
    if (t && t.length <= 80) return t;
  }
  return el.name || el.id || '';
};
const secretType = el => ['password'].includes(el.type) || el.autocomplete === 'one-time-code';
"""

SCRIPTS: dict[ScriptId, str] = {
    ScriptId.EXTRACT_VISIBLE_TEXT: "(args) => {" + _VIS + r"""
  const max = args.max || 4500;
  const skipTag = el => !el || !vis(el) || ['SCRIPT','STYLE','NOSCRIPT','SVG'].includes(el.tagName);
  const collect = (root, limit, skipChrome) => {
    const parts = [];
    let total = 0;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let n;
    while ((n = walker.nextNode()) && total < limit) {
      const p = n.parentElement;
      if (skipTag(p)) continue;
      if (skipChrome && p.closest('header, nav, footer, [role=banner], [role=navigation], [role=contentinfo]')) continue;
      const t = n.textContent.replace(/\s+/g, ' ').trim();
      if (t) { parts.push(t); total += t.length + 1; }
    }
    return parts.join(' ').slice(0, limit);
  };
  const main = document.querySelector('main, [role=main], article, form');
  if (main && vis(main)) {
    const mText = collect(main, max, false);
    if (mText.length >= Math.min(400, max)) return mText;
    const rest = collect(document.body || document, max - mText.length, true);
    return (mText + (rest ? ' ' + rest : '')).trim().slice(0, max);
  }
  const cleanBody = collect(document.body || document, max, true);
  if (cleanBody.length >= 120) return cleanBody;
  return collect(document.body || document, max, false);
}""",
    ScriptId.LIST_FORM_CONTROLS: "() => {" + _VIS + _LABEL + r"""
  return [...document.querySelectorAll('input, select, textarea')]
    .filter(el => vis(el) && !['hidden','submit','button','image','reset'].includes(el.type))
    .slice(0, 60)
    .map(el => ({
      label: labelFor(el).slice(0, 120),
      type: el.tagName === 'SELECT' ? 'select' : el.tagName === 'TEXTAREA' ? 'textarea' : (el.type || 'text'),
      value: secretType(el) ? (el.value ? '****' : '')
           : el.tagName === 'SELECT' ? (el.value ? (el.selectedOptions[0]?.text || '') : '')
           : (['checkbox','radio'].includes(el.type) ? (el.checked ? 'checked' : '') : el.value),
      required: el.required || el.getAttribute('aria-required') === 'true',
      disabled: el.disabled,
      options: el.tagName === 'SELECT' ? [...el.options].map(o => o.text.trim()).filter(Boolean).slice(0, 40) : [],
    }));
}""",
    ScriptId.GET_ACCESSIBILITY_SUMMARY: "() => {" + _VIS + _LABEL + r"""
  const txt = el => {
    const isInput = el.tagName === 'INPUT' && !['submit','button','reset'].includes(el.type);
    if (isInput || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') {
      return (labelFor(el) || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name || '').replace(/\s+/g, ' ').trim().slice(0, 100);
    }
    return (el.innerText || el.value || el.getAttribute('aria-label') || el.title || labelFor(el) || '').replace(/\s+/g, ' ').trim().slice(0, 100);
  };
  const h = document.querySelector('main h1, [role=main] h1, h1') || document.querySelector('h2') || document.querySelector('[role=heading]');
  const inMain = el => !!el.closest('main, [role=main], form, article, dialog[open], [role=dialog]');
  const inView = el => { const r = el.getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight; };
  const score = el => (inMain(el) ? 4 : 0) + (inView(el) ? 2 : 0) + (el.closest('header, nav, footer') ? -3 : 0);

  const rawBtns = [...document.querySelectorAll('button, input[type=submit], input[type=button], [role=button]')].filter(vis);
  const rawLinks = [...document.querySelectorAll('a[href]')].filter(vis);
  rawBtns.sort((a, b) => score(b) - score(a));
  rawLinks.sort((a, b) => score(b) - score(a));

  const interactive = [...document.querySelectorAll(
    'input:not([type=hidden]), select, textarea, button, a[href], [role=button], [role=link], [role=combobox], [role=tab], [role=checkbox], [role=radio], [tabindex]:not([tabindex="-1"])'
  )].filter(el => el !== document.body && vis(el));
  interactive.sort((a, b) => score(b) - score(a));
  for (const prev of document.querySelectorAll('[data-bolseva-ref]')) prev.removeAttribute('data-bolseva-ref');
  const elements = [];
  let idx = 0;
  for (const el of interactive) {
    if (idx >= 50) break;
    const name = txt(el);
    if (!name && !['INPUT','SELECT','TEXTAREA'].includes(el.tagName)) continue;
    idx += 1;
    const ref = 'e' + idx;
    el.setAttribute('data-bolseva-ref', ref);
    const role = el.getAttribute('role') || (
      el.tagName === 'A' ? 'link' : el.tagName === 'SELECT' ? 'combobox' :
      el.tagName === 'BUTTON' || ['submit','button'].includes(el.type) ? 'button' : (el.type || el.tagName.toLowerCase())
    );
    const viewTag = inView(el) ? '' : ' (offscreen)';
    const disTag = (el.disabled || el.getAttribute('aria-disabled') === 'true') ? ' (disabled)' : '';
    elements.push(`[${ref}] ${role} '${name}'${disTag}${viewTag}`);
  }

  const root = document.scrollingElement || document.documentElement;
  let sc = root, bestH = root.scrollHeight - root.clientHeight;
  for (const el of document.querySelectorAll('main, [role=main], div, section')) {
    const s = getComputedStyle(el);
    if (!/(auto|scroll)/.test(s.overflowY)) continue;
    const extra = el.scrollHeight - el.clientHeight;
    if (extra > bestH && el.clientHeight > 200) { sc = el; bestH = extra; }
  }
  const sh = Math.max(sc.scrollHeight || 0, 1), ch = sc.clientHeight || innerHeight || 800, sy = sc.scrollTop || 0;
  const maxScroll = Math.max(0, sh - ch);
  const pct = maxScroll > 0 ? Math.min(100, Math.round((sy / maxScroll) * 100)) : 100;

  return {
    url: location.href, title: document.title, heading: h ? h.innerText.trim().slice(0, 200) : '',
    buttons: rawBtns.map(txt).filter(Boolean).slice(0, 40),
    links: rawLinks.map(txt).filter(Boolean).slice(0, 50),
    dialogs: [...document.querySelectorAll('dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]')]
               .filter(vis).map(txt).filter(Boolean).slice(0, 5),
    elements,
    scroll: { y: Math.round(sy), height: Math.round(sh), viewport: Math.round(ch), pct,
              can_up: sy > 10, can_down: sy + ch < sh - 10 },
  };
}""",
    ScriptId.FIND_VALIDATION_ERRORS: "() => {" + _VIS + r"""
  const sel = '[role=alert], .error, .errors, .invalid-feedback, .field-validation-error, .text-danger, [aria-invalid=true] + *';
  const msgs = [...document.querySelectorAll(sel)].filter(vis).map(e => e.innerText.trim()).filter(Boolean);
  const invalid = [...document.querySelectorAll('input:user-invalid, select:user-invalid, textarea:user-invalid')]
    .filter(vis).map(e => e.validationMessage).filter(Boolean);
  return [...new Set([...msgs, ...invalid])].slice(0, 10);
}""",
    ScriptId.GET_TABLE_ROWS: "(args) => {" + _VIS + r"""
  const maxRows = args.max_rows || 15;
  return [...document.querySelectorAll('table')].filter(vis).slice(0, 3).map(t =>
    [...t.rows].slice(0, maxRows).map(r => [...r.cells].map(c => c.innerText.trim().slice(0, 80))));
}""",
    ScriptId.DETECT_LOGIN_OR_OTP: "() => {" + _VIS + _LABEL + r"""
  const fields = [...document.querySelectorAll('input')].filter(vis);
  return {
    password_field: fields.some(f => f.type === 'password'),
    otp_field: fields.some(f => f.autocomplete === 'one-time-code' || /otp|one.?time/i.test(labelFor(f) + ' ' + f.name)),
    captcha: !!document.querySelector('img[src*=captcha i], [class*=captcha i], iframe[src*=recaptcha], iframe[src*=hcaptcha]'),
    file_input: fields.some(f => f.type === 'file'),
  };
}""",
    ScriptId.DETECT_MODAL_OVERLAY: "() => {" + _VIS + r"""
  const W = innerWidth, H = innerHeight;
  const blockers = [...document.querySelectorAll('body *')].filter(el => {
    const s = getComputedStyle(el);
    if (!['fixed','sticky'].includes(s.position) || s.visibility === 'hidden' || s.display === 'none') return false;
    const r = el.getBoundingClientRect();
    return r.width * r.height > 0.3 * W * H && parseFloat(s.opacity || '1') > 0.1;
  }).slice(0, 3);
  return blockers.map(el => (el.innerText || '').trim().slice(0, 160)).filter(Boolean);
}""",
    ScriptId.DETECT_SCROLL_CONTAINER: r"""() => {
  const root = document.scrollingElement || document.documentElement;
  let best = root, bestH = root.scrollHeight - root.clientHeight;
  for (const el of document.querySelectorAll('main, [role=main], div, section')) {
    const s = getComputedStyle(el);
    if (!/(auto|scroll)/.test(s.overflowY)) continue;
    const extra = el.scrollHeight - el.clientHeight;
    if (extra > bestH && el.clientHeight > 200) { best = el; bestH = extra; }
  }
  return { is_root: best === root, scroll_height: best.scrollHeight, client_height: best.clientHeight,
           scroll_top: best.scrollTop };
}""",
}


async def run(page, script_id: ScriptId, arguments: dict | None = None):
    src = SCRIPTS[ScriptId(script_id)]
    if src.startswith("(args)"):
        return await page.evaluate(src, arguments or {})
    return await page.evaluate(src)

# --- py ---
"""Target -> Playwright locator. Accessibility-aware, ref-aware, frame-aware, never coordinates."""



ROLES = {"button", "link", "checkbox", "radio", "combobox", "textbox", "tab", "menuitem", "option",
         "switch", "listbox", "searchbox", "spinbutton", "heading", "cell", "row"}

# SPA pages can render the target after settle(); wait a bounded moment before "not found".
APPEAR_MS = 1500


def _in(scope, t: Target):
    k = t.kind
    if k == LocatorKind.REF:
        ref = t.value.strip().lstrip("[").rstrip("]").lower()
        return scope.locator(f'[data-bolseva-ref="{ref}"]')
    if k == LocatorKind.ROLE:
        role = (t.role or "button").lower()
        if role not in ROLES:
            raise BrowserError("bad_args", f"unknown role '{role}'")
        return scope.get_by_role(role, name=t.value, exact=t.exact)
    if k == LocatorKind.LABEL:
        return scope.get_by_label(t.value, exact=t.exact)
    if k == LocatorKind.PLACEHOLDER:
        return scope.get_by_placeholder(t.value, exact=t.exact)
    if k == LocatorKind.TEST_ID:
        return scope.get_by_test_id(t.value)
    return scope.get_by_text(t.value, exact=t.exact)


def _visible_first(loc):
    """Prefer the visible match: pages duplicate navs/buttons into hidden layers for mobile."""
    return loc.filter(visible=True).first


async def _find(scope, t: Target, wait_ms: int):
    loc = _in(scope, t)
    try:
        await loc.first.wait_for(state="attached", timeout=wait_ms)
    except Exception:  # noqa: BLE001 - nothing appeared; count() below decides
        pass
    if await loc.count():
        return _visible_first(loc)
    # Label fallback: some portals wrap inputs without `for=` (placeholder / name / adjacent label).
    if t.kind == LocatorKind.LABEL:
        for alt in (
            scope.get_by_placeholder(t.value, exact=t.exact),
            scope.locator(f'input[name*="{t.value}" i], select[name*="{t.value}" i], textarea[name*="{t.value}" i]'),
        ):
            if await alt.count():
                return _visible_first(alt)
    return None


async def resolve(page, t: Target, wait_ms: int = APPEAR_MS):
    """First visible match in the main frame, then in child frames (government sites love iframes)."""
    found = await _find(page, t, wait_ms)
    if found is not None:
        return found
    for frame in page.frames[1:]:
        try:
            found = await _find(frame, t, max(250, wait_ms // 3))
            if found is not None:
                return found
        except Exception:  # noqa: BLE001 - detached frame
            continue
    # Fallback: a role target whose name is visible text (e.g. a styled <div> button).
    if t.kind == LocatorKind.ROLE:
        alt = page.get_by_text(t.value, exact=t.exact)
        if await alt.count():
            return _visible_first(alt)
        try:
            await alt.first.wait_for(state="attached", timeout=wait_ms)
        except Exception:  # noqa: BLE001
            pass
        if await alt.count():
            return _visible_first(alt)
    raise BrowserError("locator", f"no {t.describe()} on the page")

# --- py ---
"""Wait for real signals, never fixed sleeps."""


import asyncio


SETTLE_MS = 900


async def settle(page, timeout_ms: int = 12000, *, network_idle: bool = True) -> None:
    """DOM ready, then a short bounded network-idle wait on navigation/clicks (skipped on typing)."""
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        pass
    if not network_idle:
        return
    try:
        await page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
    except Exception:  # noqa: BLE001
        pass
    # React/Angular SPAs often finish domcontentloaded while <div id="root"> is still empty.
    try:
        await page.wait_for_function(
            "() => !!(document.body && (document.body.innerText.trim().length >= 60 || "
            "document.querySelectorAll('a,button,input,select,textarea').length > 0))",
            timeout=2000,
        )
    except Exception:  # noqa: BLE001
        pass
    await wait_for_loaders(page, 2500)


# Spinners, skeletons and busy regions that mean "content is still coming".
_LOADERS_JS = r"""() => {
  const vis = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const sel = '[aria-busy=true], [role=progressbar], .spinner, .loader, .loading, .skeleton, ' +
              '[class*=spinner i], [class*=skeleton i], [class*=loading i]:not(body):not(html), .blockUI, .pace-running';
  return [...document.querySelectorAll(sel)].filter(el => {
    if (!vis(el)) return false;
    const r = el.getBoundingClientRect();
    return r.width > 8 && r.height > 8 && r.bottom > 0 && r.top < innerHeight;
  }).length;
}"""


async def wait_for_loaders(page, timeout_ms: int = 6000) -> bool:
    """Bounded wait for visible loading indicators to go away. True if the page looks ready."""
    try:
        await page.wait_for_function(f"() => ({_LOADERS_JS})() === 0", timeout=timeout_ms, polling=200)
        return True
    except Exception:  # noqa: BLE001 - a decorative spinner must not block the agent
        return False


async def _expect_url_changed(page, before_url: str, timeout_ms: int) -> str | None:
    try:
        await page.wait_for_url(lambda u: u != before_url, timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        return "expected the page address to change, it did not"
    return None


async def _option_selected(page, text: str) -> bool:
    try:
        return bool(await page.evaluate(
            "t => Array.from(document.querySelectorAll('select')).some(s => {"
            "const o = s.options[s.selectedIndex];"
            "return o && ((o.textContent||'').toLowerCase().includes(t.toLowerCase()) || o.value.toLowerCase().includes(t.toLowerCase()));"
            "})",
            text,
        ))
    except Exception:  # noqa: BLE001
        return False


async def _expect_text(page, text: str, timeout_ms: int) -> str | None:
    if await _option_selected(page, text):
        return None
    try:
        await page.get_by_text(text, exact=False).first.wait_for(state="visible", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        if await _option_selected(page, text):
            return None
        return f"expected text '{text}' did not appear"
    return None


async def _expect_target(page, target, timeout_ms: int) -> str | None:
    try:
        loc = await resolve(page, target)
        await loc.wait_for(state="visible", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        return f"expected {target.describe()} did not appear"
    return None


async def wait_expected(page, before_url: str, exp: ExpectedState | None, timeout_ms: int = 3000) -> list[str]:
    """Returns notes for expectations that were not met (empty = all met).

    Checks run concurrently: the step costs the slowest expectation, not their sum.
    """
    if exp is None or exp.is_empty():
        return []
    checks: list[asyncio.Future] = []
    if exp.url_changes:
        checks.append(asyncio.ensure_future(_expect_url_changed(page, before_url, timeout_ms)))
    for text in exp.visible_text:
        checks.append(asyncio.ensure_future(_expect_text(page, text, timeout_ms)))
    if exp.target_appears is not None:
        checks.append(asyncio.ensure_future(_expect_target(page, exp.target_appears, timeout_ms)))
    notes = await asyncio.gather(*checks)
    return [n for n in notes if n]

# --- py ---
"""Directional, container-aware, and lazy-load scrolling in bounded steps."""



_SCROLL_CONTAINER_JS = """({direction, delta}) => {
  const root = document.scrollingElement || document.documentElement;
  let sc = root, bestH = root.scrollHeight - root.clientHeight;
  for (const el of document.querySelectorAll('main, [role=main], div, section')) {
    const s = getComputedStyle(el);
    if (!/(auto|scroll)/.test(s.overflowY)) continue;
    const extra = el.scrollHeight - el.clientHeight;
    if (extra > bestH && el.clientHeight > 200) { sc = el; bestH = extra; }
  }
  if (direction === 'top') sc.scrollTo({top: 0, behavior: 'instant'});
  else if (direction === 'bottom') sc.scrollTo({top: sc.scrollHeight, behavior: 'instant'});
  else sc.scrollBy({top: delta, behavior: 'instant'});
  const sh = Math.max(sc.scrollHeight || 0, 1), ch = sc.clientHeight || innerHeight || 800, sy = sc.scrollTop || 0;
  return {is_root: sc === root, scroll_height: sh, client_height: ch, scroll_top: sy};
}"""


async def scroll_page(page, direction: str = "down", steps: int = 1, max_steps: int = 8) -> dict:
    """Scroll up/down/top/bottom or auto-scroll lazy feeds; works on inner scroll containers too."""
    if direction == "auto":
        return await scroll_until_stable(page, max_steps=max_steps)

    info = await run(page, ScriptId.DETECT_SCROLL_CONTAINER)
    ch = max(300, int((info or {}).get("client_height") or 800))
    step_px = max(350, int(ch * 0.85))

    if direction in ("top", "bottom"):
        res = await page.evaluate(_SCROLL_CONTAINER_JS, {"direction": direction, "delta": 0})
        await page.wait_for_timeout(150)
        return {"direction": direction, "steps": 1, "scroll_height": res["scroll_height"], "scroll_top": res["scroll_top"]}

    delta = step_px if direction == "down" else -step_px
    res = info or {"scroll_height": ch, "scroll_top": 0}
    for step in range(1, max(1, steps) + 1):
        res = await page.evaluate(_SCROLL_CONTAINER_JS, {"direction": direction, "delta": delta})
        if res.get("is_root"):
            await page.mouse.wheel(0, 1 if direction == "down" else -1)  # wakes intersection observers
        await page.wait_for_timeout(180)
        try:
            await page.wait_for_load_state("networkidle", timeout=700)
        except Exception:  # noqa: BLE001
            pass
    return {"direction": direction, "steps": steps, "scroll_height": res["scroll_height"], "scroll_top": res["scroll_top"]}


_EAGER_JS = r"""() => {
  let n = 0;
  for (const img of document.querySelectorAll('img[loading=lazy], iframe[loading=lazy]')) { img.loading = 'eager'; n++; }
  for (const el of document.querySelectorAll('[data-src], [data-lazy-src], [data-original]')) {
    const src = el.getAttribute('data-src') || el.getAttribute('data-lazy-src') || el.getAttribute('data-original');
    if (src && el.tagName === 'IMG' && !el.getAttribute('src')) { el.setAttribute('src', src); n++; }
  }
  return n;
}"""


async def load_lazy(page, max_steps: int = 12) -> dict:
    """Make lazy content real: eager-load lazy images, walk the page so IntersectionObservers fire,
    wait for new content each step, then return to where the user was."""
    start = await page.evaluate("() => (document.scrollingElement || document.documentElement).scrollTop")
    eager = await page.evaluate(_EAGER_JS)
    res = await scroll_until_stable(page, max_steps=max_steps)
    await page.evaluate(_SCROLL_CONTAINER_JS, {"direction": "top", "delta": 0})
    if start:
        await page.evaluate("(y) => (document.scrollingElement || document.documentElement).scrollTo(0, y)", start)
    await wait_for_loaders(page, 3000)
    return {**res, "eager_loaded": eager}


async def find_by_scrolling(page, text: str, max_steps: int = 12) -> dict:
    """Scroll page / inner container step by step until `text` is in the viewport (lazy lists,
    virtualised tables, infinite feeds). Returns where it was found or raises locator."""
    loc = page.get_by_text(text, exact=False)
    for step in range(max_steps + 1):
        try:
            if await loc.count():
                vis = loc.filter(visible=True)
                if await vis.count():
                    await vis.first.scroll_into_view_if_needed(timeout=3000)
                    return {"found": True, "steps": step}
        except Exception:  # noqa: BLE001 - re-rendered list; try again next step
            pass
        for frame in page.frames[1:]:
            with contextlib.suppress(Exception):
                floc = frame.get_by_text(text, exact=False).filter(visible=True)
                if await floc.count():
                    await floc.first.scroll_into_view_if_needed(timeout=3000)
                    return {"found": True, "steps": step, "frame": True}
        if step == max_steps:
            break
        before = await page.evaluate(_SCROLL_CONTAINER_JS, {"direction": "down", "delta": 0})
        after = await page.evaluate(_SCROLL_CONTAINER_JS, {"direction": "down", "delta": 700})
        await page.mouse.wheel(0, 1)
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=800)
        if after["scroll_top"] + after["client_height"] >= after["scroll_height"] - 5:
            # At the bottom: lazy loaders append a moment later (observer + timer/XHR). Wait for growth.
            with contextlib.suppress(Exception):
                await page.wait_for_function(
                    f"(h) => ({_SCROLL_CONTAINER_JS})({{direction: 'none', delta: 0}}).scroll_height > h",
                    arg=after["scroll_height"], timeout=1500, polling=100)
            after = await page.evaluate(_SCROLL_CONTAINER_JS, {"direction": "down", "delta": 0})
        if after["scroll_top"] == before["scroll_top"] and after["scroll_height"] == before["scroll_height"]:
            # Bottom reached and nothing new loaded: try a "Load more"/"Show more" control once.
            more = page.get_by_role("button", name=_re.compile(r"load more|show more|view more|more results", _re.I))
            if await more.count():
                with contextlib.suppress(Exception):
                    await more.filter(visible=True).first.click(timeout=3000)
                    await wait_for_loaders(page, 3000)
                    continue
            break
    raise BrowserError("locator", f"'{text[:80]}' is not on this page, even after scrolling to the end")


async def scroll_until_stable(page, max_steps: int = 8) -> dict:
    stable, steps = 0, 0
    info = await run(page, ScriptId.DETECT_SCROLL_CONTAINER)
    last_h = info["scroll_height"]
    for steps in range(1, max_steps + 1):
        await page.mouse.wheel(0, max(300, int(info["client_height"] * 0.9)))
        try:  # wait for new content: height grows or network settles; bounded
            await page.wait_for_function(
                "(h) => (document.scrollingElement || document.documentElement).scrollHeight > h",
                arg=last_h, timeout=1200)
        except Exception:  # noqa: BLE001
            pass
        info = await run(page, ScriptId.DETECT_SCROLL_CONTAINER)
        if info["scroll_height"] <= last_h:
            stable += 1
            if stable >= 2:
                break
        else:
            stable = 0
            last_h = info["scroll_height"]
    return {"steps": steps, "scroll_height": last_h}

# --- py ---
"""Perform one typed browser call with Playwright. Auto-waiting locators; no fixed sleeps."""


import calendar
import re
from functools import partial


ACTION_MS = 8000
NAV_MS = 25000

_STALE_RX = re.compile(r"stale|detached|not attached|no longer in the dom|intercepts pointer", re.I)


def _map_error(e: Exception, blocked: list[str]) -> BrowserError:
    from playwright.async_api import TimeoutError as PwTimeout

    if isinstance(e, BrowserError):
        return e
    if isinstance(e, PwTimeout):
        return BrowserError("timeout", str(e).splitlines()[0][:200])
    msg = str(e).splitlines()[0][:200]
    if blocked or "ERR_BLOCKED_BY_CLIENT" in msg:
        return BrowserError("blocked", f"request blocked by policy: {(blocked or [msg])[0]}")
    if _STALE_RX.search(msg):
        return BrowserError("locator", f"{msg} (the page changed while acting; read the page again)")
    if any(k in msg for k in ("ERR_NAME_NOT_RESOLVED", "ERR_CONNECTION", "ERR_TIMED_OUT", "ERR_ADDRESS")):
        return BrowserError("site_down", msg)
    return BrowserError("other", msg)


_INTERCEPT_RX = re.compile(r"intercepts pointer|element is not visible|outside of the viewport|not stable", re.I)

# Overlays that are never part of the task: cookie/consent, newsletter, app-install, chat, survey.
_DISMISS_JS = r"""() => {
  const vis = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const nuisance = /cookie|consent|gdpr|privacy preferences|newsletter|subscribe|notification|download (our|the) app|install (our|the) app|chat with us|feedback|survey|advert|we use cookies/i;
  const closeWords = /^(accept( all)?( cookies)?|allow( all)?|i (agree|understand|accept)|agree|got it|ok(ay)?|close|dismiss|no,? thanks|not now|maybe later|later|skip|continue to site|×|✕|x)$/i;
  const W = innerWidth, H = innerHeight;
  const layers = [...document.querySelectorAll('dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true], body *')]
    .filter(el => {
      if (!vis(el)) return false;
      const s = getComputedStyle(el);
      const fixed = ['fixed', 'sticky'].includes(s.position) || el.matches('dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]');
      if (!fixed) return false;
      const r = el.getBoundingClientRect();
      return r.width * r.height > 0.04 * W * H && nuisance.test((el.innerText || '').slice(0, 1500));
    }).slice(0, 4);
  const closed = [];
  for (const layer of layers) {
    if (layer.querySelector('input:not([type=hidden]):not([type=checkbox]), select, textarea')) continue;  // a real form: leave it
    const btns = [...layer.querySelectorAll('button, [role=button], a, input[type=button]')].filter(vis);
    const named = el => (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '').trim();
    // Least consent first: reject / necessary-only, then a plain close, and only then accept.
    const reject = /^(reject( all)?|decline( all)?|(use )?(only )?(strictly )?necessary( cookies)?( only)?|deny)$/i;
    const btn = btns.find(b => reject.test(named(b))) ||
                btns.find(b => /^(close|dismiss|×|✕|x|no,? thanks|not now|maybe later|later|skip)$/i.test(named(b))) ||
                btns.find(b => /close|dismiss/i.test(b.getAttribute('aria-label') || b.className || '')) ||
                btns.find(b => closeWords.test(named(b)));
    if (btn) { closed.push(named(btn) || 'close'); btn.click(); }
  }
  return closed;
}"""


async def dismiss_overlays(page) -> list[str]:
    """Close nuisance overlays (never one that holds form inputs). Returns what was clicked."""
    closed: list[str] = []
    for scope in [page, *page.frames[1:3]]:
        with contextlib.suppress(Exception):
            closed += await asyncio.wait_for(scope.evaluate(_DISMISS_JS), 4.0) or []
    if closed:
        with contextlib.suppress(Exception):
            await page.wait_for_timeout(250)
    return closed


async def _act_with_retry(page, target, action):
    """Resolve, scroll into view, act; recover from the usual reasons a real page refuses:

    * re-render mid-action (stale)   -> resolve again
    * not found (lazy list, below)   -> scroll-search for the target, then resolve again
    * covered by a banner / overlay  -> dismiss nuisance overlays, retry
    The last failure propagates; `_map_error` turns stale errors into kind=locator so the
    planner re-reads the page instead of repeating a doomed call.
    """
    try:
        loc = await resolve(page, target)
    except BrowserError as e:
        if e.kind != "locator" or target.kind == LocatorKind.REF:
            raise
        await find_by_scrolling(page, target.value, max_steps=8)  # raises locator if truly absent
        loc = await resolve(page, target)
    try:
        await loc.scroll_into_view_if_needed(timeout=ACTION_MS)
        return await action(loc)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if _INTERCEPT_RX.search(msg):
            await dismiss_overlays(page)
        elif not _STALE_RX.search(msg):
            raise
        loc = await resolve(page, target)
        await loc.scroll_into_view_if_needed(timeout=ACTION_MS)
        return await action(loc)


async def _click(loc) -> None:
    """Click like a person. If something covers the element, close nuisance overlays first; if a
    layer still eats the click, deliver it to the element itself (a forced click at the same
    screen point would only hit the covering layer again)."""
    is_disabled = False
    with contextlib.suppress(Exception):
        if await loc.is_disabled(timeout=800):
            await loc.page.wait_for_timeout(400)
            is_disabled = bool(await loc.is_disabled(timeout=500))
    if is_disabled:
        raise BrowserError(
            "other",
            "target control is disabled; check required fields, checkboxes, or re-enter inputs with `type`",
        )
    try:
        await loc.click(trial=True, timeout=1500)  # actionability only: fast "is it covered?"
    except Exception:  # noqa: BLE001
        await dismiss_overlays(loc.page)
    try:
        await loc.click(timeout=ACTION_MS)
    except Exception as e:  # noqa: BLE001
        if not _INTERCEPT_RX.search(str(e)):
            raise
        await loc.dispatch_event("click")


async def _read_loc(loc, max_chars: int) -> dict:
    text = await loc.inner_text(timeout=ACTION_MS)
    return {"text": text[:max_chars]}


_DISPATCH_EVENTS_JS = """(el, doBlur) => {
  for (const name of ['input', 'change']) {
    el.dispatchEvent(new Event(name, { bubbles: true, composed: true }));
  }
  el.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true, composed: true, key: 'Unidentified' }));
  if (doBlur) {
    el.dispatchEvent(new FocusEvent('focusout', { bubbles: true, composed: true }));
    if (typeof el.blur === 'function') el.blur();
  }
}"""

_HAS_DISABLED_SUBMIT_JS = """el => {
  const root = el.form || el.closest('form, main, [role=main], dialog, [role=dialog]') || document;
  return Array.from(root.querySelectorAll('button, input[type=submit], [role=button]'))
    .some(b => b.disabled || b.getAttribute('aria-disabled') === 'true');
}"""


async def _fill_loc(loc, value: str, mode: str = "fill") -> dict:
    if mode == "clear":
        await loc.fill("", timeout=ACTION_MS)
        with contextlib.suppress(Exception):
            await loc.evaluate(_DISPATCH_EVENTS_JS, True)
        return {}
    if mode == "type":  # real keystrokes: autocomplete lists, input masks, keyup validation
        with contextlib.suppress(Exception):
            await loc.focus(timeout=1500)
        await loc.fill("", timeout=ACTION_MS)
        await loc.press_sequentially(value or "", delay=50, timeout=ACTION_MS + 80 * len(value or ""))
        with contextlib.suppress(Exception):
            await loc.evaluate(_DISPATCH_EVENTS_JS, False)
        return {}
    await loc.fill(value or "", timeout=ACTION_MS)
    with contextlib.suppress(Exception):
        await loc.evaluate(_DISPATCH_EVENTS_JS, True)
    # Some masked/framework inputs ignore .fill() or keep submit buttons disabled until real keystrokes fire.
    with contextlib.suppress(Exception):
        empty_after_fill = bool(value) and not (await loc.input_value(timeout=1000))
        has_disabled_btn = bool(value) and bool(await loc.evaluate(_HAS_DISABLED_SUBMIT_JS))
        if empty_after_fill or has_disabled_btn:
            with contextlib.suppress(Exception):
                await loc.focus(timeout=1500)
            await loc.fill("", timeout=ACTION_MS)
            await loc.press_sequentially(value, delay=35, timeout=ACTION_MS + 60 * len(value))
            await loc.evaluate(_DISPATCH_EVENTS_JS, True)
    return {}


async def _select_option(loc, page, option: str) -> None:
    """Select in native <select> OR custom ARIA/JS dropdown (combobox/button -> role=option/text)."""
    tag = await loc.evaluate("el => el.tagName")
    if tag != "SELECT":
        await _click(loc)
        opt_loc = page.get_by_role("option", name=option, exact=False)
        if await opt_loc.count():
            await opt_loc.filter(visible=True).first.click(timeout=ACTION_MS)
            return
        txt_loc = page.get_by_text(option, exact=False)
        if await txt_loc.count():
            await txt_loc.filter(visible=True).first.click(timeout=ACTION_MS)
            return
        raise BrowserError("locator", f"option {option!r} not found in dropdown")
    opts: list[dict] = await loc.evaluate(
        "el => el.tagName === 'SELECT' ? Array.from(el.options).map(o => ({v: o.value, t: (o.textContent||'').trim()})) : []"
    )
    if opts:
        raw = option.strip()
        cands = [raw.lower()]
        if raw.isdigit() and 1 <= int(raw) <= 12:
            m = int(raw)
            cands.extend([calendar.month_name[m].lower(), calendar.month_abbr[m].lower()])
        for o in opts:
            if o["v"] == raw or o["t"] == raw or o["v"].lower() in cands or o["t"].lower() in cands:
                await loc.select_option(value=o["v"], timeout=ACTION_MS)
                return
        subs = [o for o in opts if o["t"] and any(c and c in o["t"].lower() for c in cands)]
        if len(subs) == 1:
            await loc.select_option(value=subs[0]["v"], timeout=ACTION_MS)
            return
        try:
            await loc.select_option(label=option, timeout=1000)
            return
        except Exception:  # noqa: BLE001
            choices = [o["t"] for o in opts if o["t"] and o["v"] != ""] or [o["t"] for o in opts if o["t"]]
            raise BrowserError("locator", f"option {option!r} not in list; choices: {', '.join(choices[:15])}")
    try:
        await loc.select_option(label=option, timeout=1500)
    except Exception:  # noqa: BLE001 - some sites only match by value
        await loc.select_option(value=option, timeout=1500)


async def _touch_loc(loc, call, option: str, page) -> dict:
    if call.action == "click":
        await _click(loc)
    elif call.action == "double_click":
        await loc.dblclick(timeout=ACTION_MS)
    elif call.action == "hover":  # opens hover menus / tooltips
        await loc.hover(timeout=ACTION_MS)
        await page.wait_for_timeout(300)
    elif call.action == "check":
        try:
            await loc.check(timeout=ACTION_MS)
        except Exception:  # noqa: BLE001 - styled checkbox: the real input is hidden behind a label
            await loc.check(timeout=ACTION_MS, force=True)
    elif call.action == "uncheck":
        try:
            await loc.uncheck(timeout=ACTION_MS)
        except Exception:  # noqa: BLE001
            await loc.uncheck(timeout=ACTION_MS, force=True)
    else:
        await _select_option(loc, page, option)
    return {}


_DIALOG_COMMIT_RX = re.compile(r"submit|pay|confirm|delete|cancel|remove|proceed|final|cannot be (undone|changed)", re.I)


def watch_dialogs(tb, accept_commit: bool) -> list[str]:
    """Answer alert/confirm/prompt dialogs raised during one action and record what they said.

    A confirm that asks to submit/pay/delete is only accepted when the action itself was
    approved by the user (`accept_commit`); otherwise it is dismissed and reported, so a
    harmless-looking click can never commit through a native dialog.
    """
    seen: list[str] = []

    async def on_dialog(dialog) -> None:
        msg = (dialog.message or "").strip()[:200]
        try:
            if dialog.type in ("alert", "beforeunload"):
                seen.append(f"page alert: {msg}")
                await dialog.accept()
            elif dialog.type == "confirm" and (accept_commit or not _DIALOG_COMMIT_RX.search(msg)):
                seen.append(f"page asked '{msg}' -> accepted")
                await dialog.accept()
            else:
                seen.append(f"page asked '{msg}' -> declined; this needs the user's approval")
                await dialog.dismiss()
        except Exception:  # noqa: BLE001 - dialog already handled / page closed
            pass

    def handler(dialog) -> None:
        asyncio.ensure_future(on_dialog(dialog))

    tb.page.on("dialog", handler)
    seen_handler = (tb.page, handler)
    tb._dialog_handler = seen_handler  # type: ignore[attr-defined]
    return seen


def unwatch_dialogs(tb) -> None:
    page, handler = getattr(tb, "_dialog_handler", (None, None))
    if page is not None:
        with contextlib.suppress(Exception):
            page.remove_listener("dialog", handler)
    tb._dialog_handler = (None, None)  # type: ignore[attr-defined]


async def _wait_visible(loc, timeout_ms: int) -> dict:
    await loc.wait_for(state="visible", timeout=timeout_ms)
    return {}


def _js_result(result) -> str:
    """JSON text of a script result, bounded, with identifier-shaped values masked."""
    import json as _json

    try:
        text = _json.dumps(result, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        text = str(result)
    text = re.sub(r"[A-Za-z0-9]{6,}", lambda m: mask(m.group(0)) if looks_sensitive(m.group(0)) else m.group(0), text)
    return text[:JS_MAX_RESULT]


async def perform(tb, call, value: str | None) -> dict:
    page = tb.page
    t = call.tool
    try:
        if t == "navigate":
            tb.profile = call.profile
            try:
                resp = await page.goto(call.url, wait_until="domcontentloaded", timeout=NAV_MS)
            except Exception as e:  # noqa: BLE001
                if "Download is starting" in str(e):
                    return {"download_started": True}
                raise
            if resp is not None and resp.status >= 400:
                raise BrowserError("site_down" if resp.status >= 500 else "other", f"HTTP {resp.status} for {call.url}")
            return {}
        if t == "read":
            if call.target:
                return await _act_with_retry(page, call.target, partial(_read_loc, max_chars=call.max_characters))
            text = await run(page, "extract_visible_text", {"max": call.max_characters})
            return {"text": text[: call.max_characters]}
        if t == "write":
            tb.profile = "interactive"
            text = value if value is not None else (call.value or "")  # resolved fact wins over a literal
            return await _act_with_retry(page, call.target, partial(_fill_loc, value=text, mode=call.mode))
        if t == "touch":
            tb.profile = "interactive"
            return await _act_with_retry(page, call.target,
                                         partial(_touch_loc, call=call, option=value or call.option or "", page=page))
        if t == "press":
            await page.keyboard.press(call.key)
            return {}
        if t == "wait_for_state":
            if call.target:
                return await _act_with_retry(page, call.target, partial(_wait_visible, timeout_ms=call.timeout_ms))
            if call.visible_text:
                await page.get_by_text(call.visible_text, exact=False).first.wait_for(
                    state="visible", timeout=call.timeout_ms)
                return {}
            # Nothing specific: wait for the page itself (network quiet, spinners gone).
            await settle(page)
            return {"ready": await wait_for_loaders(page, call.timeout_ms)}
        if t == "screenshot":
            return {"png": await capture(page, call.full_page, fmt="jpeg"), "mime": "image/jpeg"}
        if t == "run_script":
            result = await run(page, call.script_id, call.arguments)
            return {"result": result}
        if t == "scroll":
            if call.direction == "auto":  # load everything lazy, not just "scroll a bit"
                return await load_lazy(page, max_steps=call.max_steps)
            return await scroll_page(page, direction=call.direction, steps=call.steps,
                                               max_steps=call.max_steps)
        if t == "back":
            await page.go_back(wait_until="domcontentloaded", timeout=NAV_MS)
            return {}
        if t == "find":
            return await find_by_scrolling(page, call.text, max_steps=call.max_steps)
        if t == "dismiss":
            closed = await dismiss_overlays(page)
            if not closed:
                with contextlib.suppress(Exception):
                    await page.keyboard.press("Escape")
            return {"closed": closed}
        if t == "reload":
            if not page.url.startswith(("http://", "https://")):
                raise BrowserError("bad_args", "no page to reload")
            resp = await page.goto(page.url, wait_until="domcontentloaded", timeout=NAV_MS)  # GET: never re-posts
            if resp is not None and resp.status >= 400:
                raise BrowserError("site_down" if resp.status >= 500 else "other", f"HTTP {resp.status}")
            return {}
        if t == "evaluate":
            if why := js_policy(call.script):
                raise BrowserError("bad_args", f"script refused: it {why}. Only read-only JavaScript is allowed")
            result = await asyncio.wait_for(page.evaluate(js_wrap(call.script)), SCRIPT_TIMEOUT_S)
            return {"result": _js_result(result)}
        raise BrowserError("bad_args", f"unknown tool {t}")
    except Exception as e:  # noqa: BLE001
        raise _map_error(e, tb.network.blocked) from e

# --- py ---
"""Turn a page into a text observation the LLM can read: text first, screenshots are the exception.

Flags (otp, captcha, payment, face_auth, login, upload) and masked fields come from
knowledge/ui_signals.yaml; nothing site-specific lives here.
"""


import asyncio
import hashlib
import json
import logging
import re
from functools import cache

from .agent.state import BrowserObservation, FieldObs

TEXT_LIMIT = 4500
SCRIPT_TIMEOUT_S = 8.0

log = logging.getLogger("bolseva.browser")


@cache
def _flag_rx() -> dict[str, re.Pattern]:
    return {k: re.compile("|".join(f"(?:{p})" for p in v), re.I) for k, v in ui_signals().page_flags.items()}


@cache
def _sensitive_rx() -> re.Pattern:
    return re.compile("|".join(re.escape(w) for w in ui_signals().sensitive_field_words), re.I)


def _is_feedback_captcha(fields: list[FieldObs], flags: list[str]) -> bool:
    """True when 'captcha' is only part of a page-level 'Was this helpful?' feedback widget."""
    if "captcha" not in flags or any(f in flags for f in ("otp", "login", "payment", "upload")):
        return False
    has_feedback_radio = any(
        f.type == "radio" and any(w in (f.label or "").lower() for w in ("helpful", "beneficial", "useful"))
        for f in fields
    )
    if not has_feedback_radio:
        return False
    other_inputs = [
        f for f in fields
        if f.type in ("text", "number", "tel", "email", "password")
        and not any(w in (f.label or "").lower() for w in ("search", "captcha", "code"))
    ]
    return not other_inputs


def detect_flags(text: str, fields: list[FieldObs], probe: dict | None = None) -> list[str]:
    blob = text + " " + " ".join(f"{f.label} {f.type}" for f in fields)
    flags = [name for name, rx in _flag_rx().items() if rx.search(blob)]
    probe = probe or {}
    if probe.get("otp_field") and "otp" not in flags:
        flags.append("otp")
    if probe.get("captcha") and "captcha" not in flags:
        flags.append("captcha")
    if probe.get("password_field") and "login" not in flags:
        flags.append("login")
    if (probe.get("file_input") or any(f.type == "file" for f in fields)) and "upload" not in flags:
        flags.append("upload")
    if _is_feedback_captcha(fields, flags):
        flags = [f for f in flags if f != "captcha"]
    return flags


def mask_field_value(label: str, ftype: str, value: str) -> str:
    if not value or value == "****":
        return value
    if ftype == "password" or _sensitive_rx().search(label):
        return mask(value) if any(c.isdigit() for c in value) else "****"
    if looks_sensitive(value):  # an identifier-shaped value, whatever the field is called
        return mask(value)
    return value  # known secrets are also scrubbed by the caller (AgentDeps)


def page_hash(obs: BrowserObservation) -> str:
    blob = json.dumps(
        [obs.url, obs.heading, obs.scroll_y, [(f.label, f.value) for f in obs.fields], obs.buttons, obs.errors, obs.text[:500]],
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def build_observation(raw: dict) -> BrowserObservation:
    """raw: {url, title, heading, fields, buttons, links, errors, dialogs, tables, text, tabs, probe}"""
    fields = [
        FieldObs(
            label=(f.get("label") or f.get("name") or "(unlabelled)")[:120],
            type=f.get("type", "text"),
            value=mask_field_value(f.get("label", ""), f.get("type", "text"), f.get("value", "")),
            required=bool(f.get("required")),
            options=f.get("options", [])[:40],
        )
        for f in raw.get("fields", [])
    ]
    text = re.sub(r"\s+", " ", raw.get("text", "")).strip()[:TEXT_LIMIT]
    sc = raw.get("scroll") or {}
    obs = BrowserObservation(
        url=raw.get("url", ""),
        title=raw.get("title", "")[:200],
        heading=raw.get("heading", "")[:200],
        fields=fields,
        buttons=[b for b in raw.get("buttons", []) if b][:40],
        links=[a for a in raw.get("links", []) if a][:50],
        errors=list(raw.get("errors", []))[:10],
        dialogs=[d[:160] for d in raw.get("dialogs", [])][:5],
        tables=[[[c for c in row] for row in t] for t in raw.get("tables", [])][:3],
        text=text,
        tabs=raw.get("tabs", 1),
        scroll_y=int(sc.get("y", 0) or 0),
        scroll_height=int(sc.get("height", 0) or 0),
        viewport_height=int(sc.get("viewport", 0) or 0),
        scroll_pct=int(sc.get("pct", 0) or 0),
        can_scroll_up=bool(sc.get("can_up", False)),
        can_scroll_down=bool(sc.get("can_down", False)),
        elements=list(raw.get("elements") or [])[:50],
    )
    obs.flags = detect_flags(obs.text, obs.fields, raw.get("probe"))
    obs.page_hash = page_hash(obs)
    return obs


async def _run_script(page, script_id: ScriptId, args=None, default=None):
    """One page.evaluate, bounded: a busy page can hang a script, but never the observation."""
    try:
        return await asyncio.wait_for(run(page, script_id, args), SCRIPT_TIMEOUT_S)
    except Exception:  # noqa: BLE001
        log.warning("browser script %s failed", script_id, exc_info=True)
        return default


async def observe_page(page, tabs: int = 1) -> BrowserObservation:
    """Run the reviewed scripts concurrently and assemble one observation (including child iframes)."""
    summary, fields, errors, text, probe, tables, overlay = await asyncio.gather(
        _run_script(page, ScriptId.GET_ACCESSIBILITY_SUMMARY, default={}),
        _run_script(page, ScriptId.LIST_FORM_CONTROLS, default=[]),
        _run_script(page, ScriptId.FIND_VALIDATION_ERRORS, default=[]),
        _run_script(page, ScriptId.EXTRACT_VISIBLE_TEXT, {"max": TEXT_LIMIT}, default=""),
        _run_script(page, ScriptId.DETECT_LOGIN_OR_OTP, default={}),
        _run_script(page, ScriptId.GET_TABLE_ROWS, {"max_rows": 10}, default=[]),
        _run_script(page, ScriptId.DETECT_MODAL_OVERLAY, default=[]),
    )
    summary = summary or {}
    fields = list(fields or [])
    errors = list(errors or [])
    probe = dict(probe or {})
    buttons = list(summary.get("buttons") or [])
    links = list(summary.get("links") or [])
    text = text or ""

    # Many government portals render forms, OTP prompts, and receipts inside child iframes.
    for frame in getattr(page, "frames", [])[1:4]:
        try:
            f_fields, f_sum, f_err, f_probe, f_text = await asyncio.gather(
                _run_script(frame, ScriptId.LIST_FORM_CONTROLS, default=[]),
                _run_script(frame, ScriptId.GET_ACCESSIBILITY_SUMMARY, default={}),
                _run_script(frame, ScriptId.FIND_VALIDATION_ERRORS, default=[]),
                _run_script(frame, ScriptId.DETECT_LOGIN_OR_OTP, default={}),
                _run_script(frame, ScriptId.EXTRACT_VISIBLE_TEXT, {"max": TEXT_LIMIT // 2}, default=""),
            )
            if f_fields:
                fields.extend(f_fields)
            if f_sum:
                buttons.extend(f_sum.get("buttons") or [])
                links.extend(f_sum.get("links") or [])
            if f_err:
                errors.extend(f_err)
            if f_probe:
                for k, v in f_probe.items():
                    if v:
                        probe[k] = True
            if f_text and len(text) < TEXT_LIMIT:
                text = f"{text} {f_text}".strip()[:TEXT_LIMIT]
        except Exception:  # noqa: BLE001 - detached/cross-origin frame
            continue

    raw = {
        **summary,
        "buttons": buttons[:40],
        "links": links[:50],
        "fields": fields[:60],
        "errors": errors[:10],
        "text": text,
        "probe": probe,
        "tables": tables or [],
        "tabs": tabs,
    }
    raw["dialogs"] = (summary.get("dialogs") or []) + (overlay or [])
    return build_observation(raw)

# --- session_manager.py ---
"""One Chromium process, one isolated context per task. Never shares cookies between tasks/users.

Profiles:  fast_read   -> images, media and fonts blocked (reading official guidance)
           interactive -> everything an official form needs
Every request passes the domain guard; main-frame navigations are strict, sub-resources only
refuse private/blocked hosts (unless strict_subresources is set in domains.yaml).
"""


import asyncio
import logging
from dataclasses import dataclass, field

from .agent.guard import host_of, navigation_policy, subresource_allowed

log = logging.getLogger("bolseva.browser")

HEAVY = {"image", "media", "font"}

# Speed boost: ads, analytics and trackers never help a task and often delay "network idle".
_TRACKER_RX = re.compile(
    r"(^|\.)(doubleclick\.net|googlesyndication\.com|google-analytics\.com|googletagmanager\.com|"
    r"googleadservices\.com|adservice\.google\.\w+|facebook\.net|connect\.facebook\.com|hotjar\.com|"
    r"clarity\.ms|scorecardresearch\.com|quantserve\.com|taboola\.com|outbrain\.com|criteo\.(com|net)|"
    r"adnxs\.com|amazon-adsystem\.com|moatads\.com|newrelic\.com|nr-data\.net|segment\.(io|com)|"
    r"mixpanel\.com|amplitude\.com|branch\.io|onesignal\.com|pushengage\.com|izooto\.com)$",
    re.I,
)


@dataclass
class TaskBrowser:
    task_id: str
    context: object
    page: object
    network: NetworkRecorder
    approved: set[str] = field(default_factory=set)
    profile: str = "interactive"
    control: str = "user"  # co-pilot default: user maintains primary manual control
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    listeners: list = field(default_factory=list)  # live-view hooks (page swapped, etc.)
    downloads: list[dict[str, Any]] = field(default_factory=list)
    _download_tasks: list[asyncio.Task] = field(default_factory=list)


class BrowserSessionManager:
    def __init__(self, *, headless: bool = True, slow_mo_ms: int = 0, dev_hosts: list[str] | None = None,
                 viewport: tuple[int, int] = (1280, 800), downloads_dir: Path | None = None):
        self.headless = headless
        self.slow_mo_ms = slow_mo_ms
        self.dev_hosts = list(dev_hosts or [])
        self.viewport = viewport
        self.downloads_dir = Path(downloads_dir) if downloads_dir else None
        self._pw = None
        self._browser = None
        self._shared_context = None
        self._shared_page = None
        self._active_task_id: str | None = None
        self._tasks: dict[str, TaskBrowser] = {}
        self._lock = asyncio.Lock()

    def _downloads_root(self) -> Path:
        root = self.downloads_dir or (Path(tempfile.gettempdir()) / "bolseva-downloads")
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _wire_download(self, tb: TaskBrowser, page) -> None:
        if getattr(page, "_bolseva_dl_wired", False):
            return
        page._bolseva_dl_wired = True

        async def _save_download(download) -> None:
            active_tb = self._tasks.get(self._active_task_id or "") or tb
            suggested = getattr(download, "suggested_filename", None) or "download"
            task_dir = self._downloads_root() / sanitize_filename(active_tb.task_id, fallback="task")
            dest = unique_path(task_dir, suggested, fallback="download")
            try:
                await download.save_as(str(dest))
                err = await download.failure() if hasattr(download, "failure") else None
                if err:
                    active_tb.downloads.append({
                        "file_name": dest.name, "path": str(dest), "size": 0,
                        "url": getattr(download, "url", "") or "", "saved": False, "error": str(err),
                    })
                    return
                head = dest.read_bytes()[:1024] if dest.exists() else b""
                size = dest.stat().st_size if dest.exists() else 0
                mime = sniff_mime(head) or mimetypes.guess_type(dest.name)[0] or "application/octet-stream"
                active_tb.downloads.append({
                    "file_name": dest.name, "path": str(dest), "size": size, "mime": mime,
                    "url": getattr(download, "url", "") or "", "saved": size > 0,
                })
            except Exception as exc:  # noqa: BLE001
                log.warning("download save failed (%s): %s", suggested, exc)
                active_tb.downloads.append({
                    "file_name": sanitize_filename(suggested, fallback="download"),
                    "path": str(dest), "size": 0, "url": getattr(download, "url", "") or "",
                    "saved": False, "error": str(exc),
                })

        def _on_download(download) -> None:
            t = asyncio.ensure_future(_save_download(download))
            active_tb = self._tasks.get(self._active_task_id or "") or tb
            active_tb._download_tasks.append(t)

        page.on("download", _on_download)

    async def wait_downloads(self, tb: TaskBrowser, timeout_s: float = 15.0) -> None:
        # Give Chromium a brief event-loop tick to emit any pending download events after click/navigate.
        await asyncio.sleep(0.05)
        pending = [t for t in tb._download_tasks if not t.done()]
        if pending:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout_s)
        tb._download_tasks = [t for t in tb._download_tasks if not t.done()]

    async def start(self) -> None:
        if self._browser is None:
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
            dl_root = self._downloads_root()
            self._browser = await self._pw.chromium.launch(
                headless=self.headless,
                slow_mo=self.slow_mo_ms,
                downloads_path=str(dl_root),
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                    "--disable-background-timer-throttling",
                ],
            )

    def has(self, task_id: str) -> bool:
        return task_id in self._tasks

    def peek(self, task_id: str) -> TaskBrowser | None:
        return self._tasks.get(task_id)

    async def get(self, task_id: str, storage_state: dict | None = None) -> TaskBrowser:
        async with self._lock:
            if task_id in self._tasks:
                tb = self._tasks[task_id]
                self._active_task_id = task_id
                return tb
            await self.start()
            w, h = self.viewport
            # Single-instance: reuse the single BrowserContext and Page so no extra taskbar windows/tabs open.
            if self._shared_context is None:
                self._shared_context = await self._browser.new_context(
                    accept_downloads=True,
                    service_workers="block", viewport={"width": w, "height": h},
                    storage_state=storage_state, locale="en-IN", timezone_id="Asia/Kolkata",
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                )
                self._shared_page = await self._shared_context.new_page()
            elif self._shared_page is None or self._shared_page.is_closed():
                pages = [p for p in self._shared_context.pages if not p.is_closed()]
                self._shared_page = pages[0] if pages else await self._shared_context.new_page()

            tb = TaskBrowser(task_id, self._shared_context, self._shared_page, NetworkRecorder())
            tb.network.attach(self._shared_page)
            self._wire_download(tb, self._shared_page)
            self._active_task_id = task_id
            # Register context route / page handler once
            if not getattr(self._shared_context, "_bolseva_wired", False):
                self._shared_context._bolseva_wired = True
                await self._shared_context.route("**/*", self._active_guard())
                self._shared_context.on("page", self._on_popup)
            self._tasks[task_id] = tb
            return tb

    def _active_guard(self):
        async def guard(route, request):
            tb = self._tasks.get(self._active_task_id or "") or (next(iter(self._tasks.values()), None))
            if tb is None:
                await route.continue_()
                return
            await self._guard(tb)(route, request)

        return guard

    def _on_popup(self, page) -> None:
        tb = self._tasks.get(self._active_task_id or "") or (next(iter(self._tasks.values()), None))
        if tb is not None:
            self._adopt(tb, page)

    def _adopt(self, tb: TaskBrowser, page) -> None:
        """Single-tab enforcement: redirect any popup/new-tab URL into the primary page and close the extra tab."""
        self._wire_download(tb, page)
        if tb.page is not None and not tb.page.is_closed() and page is not tb.page:
            async def _redirect_and_close():
                try:
                    with contextlib.suppress(Exception):
                        await page.wait_for_load_state("domcontentloaded", timeout=2000)
                    await self.wait_downloads(tb, timeout_s=10.0)
                    url = page.url or ""
                    await page.close()
                    if url.startswith(("http://", "https://")) and url != tb.page.url:
                        outcome, _ = navigation_policy(url, tb.approved, self.dev_hosts)
                        if outcome == "allow":
                            with contextlib.suppress(Exception):
                                await tb.page.goto(url, wait_until="domcontentloaded", timeout=NAV_MS)
                            await self.wait_downloads(tb, timeout_s=10.0)
                except Exception:  # noqa: BLE001
                    log.debug("popup single-tab redirect failed", exc_info=True)
            asyncio.ensure_future(_redirect_and_close())
            return
        tb.page = page
        self._shared_page = page
        tb.network.attach(page)
        for cb in tb.listeners:
            try:
                cb(page)
            except Exception:  # noqa: BLE001
                log.exception("page listener failed")

    def _guard(self, tb: TaskBrowser):
        async def guard(route, request):
            url = request.url
            if tb.profile == "fast_read" and request.resource_type in HEAVY:
                await route.abort("blockedbyclient")
                return
            if request.resource_type != "document" and _TRACKER_RX.search(host_of(url) or ""):
                await route.abort("blockedbyclient")  # not counted as a policy block
                return
            try:
                main = request.is_navigation_request() and request.frame.parent_frame is None
            except Exception:  # noqa: BLE001
                main = False
            if main:
                outcome, why = navigation_policy(url, tb.approved, self.dev_hosts)
                ok = outcome == "allow"
            else:
                ok, why = subresource_allowed(url, tb.approved, self.dev_hosts), "sub-resource blocked"
            if ok:
                await route.continue_()
            else:
                tb.network.blocked.append(url[:150])
                log.warning("blocked %s: %s", url[:120], why)
                await route.abort("blockedbyclient")

        return guard

    def set_approved(self, task_id: str, domains: list[str]) -> None:
        if task_id in self._tasks:
            self._tasks[task_id].approved = set(domains)

    async def storage_state(self, task_id: str) -> dict | None:
        tb = self._tasks.get(task_id)
        return await tb.context.storage_state() if tb else None

    async def close(self, task_id: str) -> None:
        self._tasks.pop(task_id, None)
        if not self._tasks and self._shared_context is not None:
            with contextlib.suppress(Exception):
                await self._shared_context.close()
            self._shared_context = None
            self._shared_page = None

    async def shutdown(self) -> None:
        self._tasks.clear()
        if self._shared_context is not None:
            with contextlib.suppress(Exception):
                await self._shared_context.close()
            self._shared_context = None
            self._shared_page = None
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        self._browser = self._pw = None

# --- service.py ---
"""PlaywrightBrowserService: observe -> one action -> wait for real signals -> observe again.

Serialises actions per task (one lock per task) and refuses agent actions while the user
holds control in live mode.
"""


from .agent.state import ErrorKind, NetworkSummary, ToolError, ToolResult


class PlaywrightBrowserService:
    def __init__(self, manager: BrowserSessionManager):
        self.manager = manager

    async def execute(self, task_id: str, call, value: str | None) -> ToolResult:
        tb = await self.manager.get(task_id)
        async with tb.lock:
            prev_control = tb.control
            tb.control = "agent"
            dialogs = watch_dialogs(tb, accept_commit=bool(getattr(call, "confirm_dialogs", False)))
            try:
                tb.network.reset()
                before_url = tb.page.url
                dl_start = len(tb.downloads)
                data = await perform(tb, call, value)
                notes: list[str] = []
                if call.tool not in READ_ONLY_TOOLS:
                    navigated = call.tool in ("navigate", "back", "reload")
                    await settle(tb.page, network_idle=navigated or (
                        call.tool == "touch" and call.action in ("click", "double_click")))
                    await self.manager.wait_downloads(tb)
                    if navigated or tb.page.url != before_url:
                        # New page: clear cookie/consent banners before anyone reads or clicks it.
                        if closed := await dismiss_overlays(tb.page):
                            notes.append(f"closed popup: {', '.join(closed)[:120]}")
                elif call.tool == "read":
                    await wait_for_loaders(tb.page, 3000)
                notes += await wait_expected(tb.page, before_url, getattr(call, "expected", None))
                new_dls = tb.downloads[dl_start:]
                if new_dls:
                    data["downloads"] = new_dls
                    for d in new_dls:
                        if d.get("saved"):
                            notes.append(f"saved download: {d['file_name']} ({d['size']} bytes)")
                        else:
                            notes.append(f"download failed: {d.get('file_name')}: {d.get('error', 'unknown')}")
                obs = await observe_page(tb.page, tabs=len(tb.context.pages))
                if tb.network.blocked:
                    notes.append(f"{len(tb.network.blocked)} request(s) blocked by the domain policy")
                notes += dialogs
                if dialogs:
                    obs.dialogs = (dialogs + obs.dialogs)[:5]
                return ToolResult(ok=True, observation=obs, network=tb.network.summary(),
                                  verification_notes=notes, data=data)
            finally:
                unwatch_dialogs(tb)
                tb.control = prev_control if prev_control == "user" else "user"

    async def observe(self, task_id: str):
        tb = await self.manager.get(task_id)
        return await observe_page(tb.page, tabs=len(tb.context.pages))

    async def screenshot(self, task_id: str, full_page: bool = False, fmt: str = "png") -> bytes | None:
        tb = self.manager.peek(task_id)
        if tb is None:
            return None
        return await capture(tb.page, full_page, fmt=fmt)

    def set_policy(self, task_id: str, approved_domains: list[str]) -> None:
        self.manager.set_approved(task_id, approved_domains)

    async def set_control(self, task_id: str, who: str) -> None:
        tb = await self.manager.get(task_id)
        tb.control = who

    def control(self, task_id: str) -> str:
        tb = self.manager.peek(task_id)
        return tb.control if tb else "user"

    def has_session(self, task_id: str) -> bool:
        return self.manager.has(task_id)

    async def attach_file(self, task_id: str, name: str, mime: str, data: bytes) -> bool:
        tb = self.manager.peek(task_id)
        if tb is None:
            return False
        async with tb.lock:
            inputs = tb.page.locator("input[type=file]")
            if await inputs.count() == 0:
                return False
            # Bytes go straight to Chromium: the decrypted file never touches the disk.
            await inputs.first.set_input_files(files=[{"name": name, "mimeType": mime, "buffer": data}])
            await settle(tb.page)
            return True

    async def close(self, task_id: str) -> None:
        await self.manager.close(task_id)

    async def shutdown(self) -> None:
        await self.manager.shutdown()

# --- fake.py ---
"""In-memory browser over declarative SiteSpecs. Same interface and errors as the real service.

Generic: it knows nothing about any particular service; sites are described in JSON.
"""


from urllib.parse import urlparse

from .agent.guard import host_of, navigation_policy, subresource_allowed
from .agent.state import BrowserObservation, FieldObs
from .agent.state import ErrorKind, NetworkSummary, ToolError, ToolResult

PNG_STUB = b"\x89PNG\r\n\x1a\n" + b"fake-screenshot"


def _match(names: list[str], wanted: str, exact: bool = False) -> str | None:
    w = wanted.strip().lower()
    for n in names:
        if n.lower() == w:
            return n
    if exact:
        return None
    for n in names:
        if w and (w in n.lower() or n.lower() in w):
            return n
    return None


class FakeTab:
    def __init__(self, sites: dict[str, SiteSpec], dev_hosts: list[str]):
        self.sites = sites
        self.dev_hosts = dev_hosts
        self.approved: set[str] = set()
        self.url = ""
        self.history: list[str] = []
        self.values: dict[str, dict[str, str]] = {}
        self.errors: list[str] = []
        self.control = "agent"
        self.log: list[tuple[str, str]] = []
        self.ref_counter = 4520

    # -- page model ----------------------------------------------------------------
    def _site_page(self, url: str) -> tuple[SiteSpec, PageSpec] | None:
        p = urlparse(url)
        site = self.sites.get(p.hostname or "")
        if site is None:
            return None
        page = site.page(p.path or "/")
        return (site, page) if page else None

    @property
    def here(self) -> tuple[SiteSpec, PageSpec] | None:
        return self._site_page(self.url) if self.url else None

    def observation(self) -> BrowserObservation:
        cur = self.here
        if cur is None:
            return build_observation({"url": self.url})
        site, page = cur
        vals = self.values.get(self.url, {})
        fields = []
        if page.form:
            for f in page.form.fields:
                fields.append({"label": f.label, "type": f.type, "required": f.required,
                               "options": f.options, "value": vals.get(f.name, "")})
        text = page.text.replace("{ref}", vals.get("__ref__", self._last_ref(site)))
        return build_observation({
            "url": self.url, "title": page.title, "heading": page.heading,
            "fields": fields, "buttons": [page.form.submit] if page.form else [],
            "links": [l.text for l in page.links], "errors": self.errors, "text": f"{page.heading}. {text}",
        })

    def _last_ref(self, site: SiteSpec) -> str:
        return f"{site.reference_prefix}-{self.ref_counter}"

    # -- actions ----------------------------------------------------------------------
    def goto(self, url: str) -> None:
        outcome, why = navigation_policy(url, self.approved, self.dev_hosts)
        if outcome != "allow":
            raise BrowserError("blocked", why)
        if self._site_page(url) is None:
            raise BrowserError("site_down", f"HTTP 404 for {url}")
        if self.url:
            self.history.append(self.url)
        self.url = url
        self.errors = []

    def _field(self, page: PageSpec, target: Target) -> FieldSpec:
        if not page.form:
            raise BrowserError("locator", f"no {target.describe()} on the page")
        labels = [f.label for f in page.form.fields]
        name = _match(labels, target.value, target.exact)
        if name is None:
            raise BrowserError("locator", f"no {target.describe()} on the page")
        return next(f for f in page.form.fields if f.label == name)

    def click(self, target: Target) -> None:
        cur = self.here
        if cur is None:
            raise BrowserError("locator", "no page open")
        site, page = cur
        if (link := _match([l.text for l in page.links], target.value, target.exact)) is not None \
                and (target.kind != LocatorKind.ROLE or (target.role or "link") in ("link", "button")):
            to = next(l.to for l in page.links if l.text == link)
            self.goto(to if to.startswith("http") else site.base + to)
            return
        if page.form and _match([page.form.submit], target.value, target.exact):
            self.submit(site, page)
            return
        raise BrowserError("locator", f"no {target.describe()} on the page")

    def submit(self, site: SiteSpec, page: PageSpec) -> None:
        vals = self.values.get(self.url, {})
        errs = site.validate_form(page.form, {k: v for k, v in vals.items() if not k.startswith("__")})
        if errs:
            self.errors = errs
            return
        self.ref_counter += 1
        nxt = site.base + page.form.next
        self.goto(nxt)
        self.values.setdefault(nxt, {})["__ref__"] = self._last_ref(site)
        site_subs = self.submissions.setdefault(site.host, [])
        site_subs.append({k: v for k, v in vals.items() if not k.startswith("__")})

    submissions: dict[str, list[dict]]


class FakeBrowserService:
    def __init__(self, sites: list[SiteSpec], dev_hosts: list[str] | None = None):
        self.sites = {s.host: s for s in sites}
        self.dev_hosts = list(dev_hosts or [])
        self.tabs: dict[str, FakeTab] = {}
        self.submissions: dict[str, list[dict]] = {}
        self.attachments: dict[str, list[dict]] = {}

    def tab(self, task_id: str) -> FakeTab:
        if task_id not in self.tabs:
            t = FakeTab(self.sites, self.dev_hosts)
            t.submissions = self.submissions
            self.tabs[task_id] = t
        return self.tabs[task_id]

    async def execute(self, task_id: str, call, value: str | None) -> ToolResult:
        tab = self.tab(task_id)
        if tab.control == "user":
            raise control_error()
        tool = call.tool
        before = tab.url
        detail = getattr(call, "url", None) or (call.target.value if getattr(call, "target", None) else tool)
        tab.log.append((tool if tool != "touch" else f"touch:{call.action}", detail))
        data: dict = {}
        if tool == "navigate":
            tab.goto(call.url)
        elif tool == "write":
            cur = tab.here
            if cur is None:
                raise BrowserError("locator", "no page open")
            f = tab._field(cur[1], call.target)
            tab.values.setdefault(tab.url, {})[f.name] = "" if call.mode == "clear" else (value or "")
        elif tool == "touch":
            cur = tab.here
            if call.action in ("click", "double_click"):
                tab.click(call.target)
            elif call.action == "hover":
                if cur is None:
                    raise BrowserError("locator", "no page open")
            else:
                if cur is None:
                    raise BrowserError("locator", "no page open")
                f = tab._field(cur[1], call.target)
                v = value or call.option or ""
                if call.action == "select":
                    opt = _match(f.options, v)
                    if opt is None:
                        raise BrowserError("locator", f"'{v}' is not an option of {f.label}")
                    v = opt
                elif call.action == "check":
                    v = "checked"
                else:
                    v = ""
                tab.values.setdefault(tab.url, {})[f.name] = v
        elif tool == "press":
            cur = tab.here
            if cur and call.key == "Enter" and cur[1].form:
                tab.submit(*cur)
        elif tool == "back":
            if tab.history:
                tab.url = tab.history.pop()
        elif tool == "read":
            data = {"text": tab.observation().text}
        elif tool == "screenshot":
            data = {"png": PNG_STUB, "mime": "image/png"}
        elif tool == "wait_for_state":
            obs = tab.observation()
            want = call.visible_text or (call.target.value if call.target else "")
            if want.lower() not in (obs.text + " " + " ".join(f.label for f in obs.fields)).lower():
                raise BrowserError("timeout", f"'{want}' did not appear")
        elif tool == "find":
            obs = tab.observation()
            hay = " ".join([obs.text, *obs.links, *obs.buttons, *(f.label for f in obs.fields)]).lower()
            if call.text.lower() not in hay:
                raise BrowserError("locator", f"'{call.text[:80]}' is not on this page, even after scrolling to the end")
            data = {"found": True, "steps": 0}
        elif tool == "dismiss":
            data = {"closed": []}
        elif tool == "reload":
            if not tab.url:
                raise BrowserError("bad_args", "no page to reload")
        elif tool == "evaluate":
            if why := js_policy(call.script):
                raise BrowserError("bad_args", f"script refused: it {why}. Only read-only JavaScript is allowed")
            data = {"result": "null"}
        elif tool in ("run_script", "scroll"):
            data = {"result": "ok"}
        obs = tab.observation()
        notes = []
        exp = getattr(call, "expected", None)
        if exp is not None:
            if exp.url_changes and tab.url == before:
                notes.append("expected the page address to change, it did not")
            for t in exp.visible_text:
                if t.lower() not in obs.text.lower():
                    notes.append(f"expected text '{t}' did not appear")
        return ToolResult(ok=True, observation=obs, verification_notes=notes, data=data)

    async def observe(self, task_id: str) -> BrowserObservation:
        return self.tab(task_id).observation()

    async def screenshot(self, task_id: str, full_page: bool = False, fmt: str = "png") -> bytes | None:
        return PNG_STUB if task_id in self.tabs else None

    def set_policy(self, task_id: str, approved_domains: list[str]) -> None:
        self.tab(task_id).approved = set(approved_domains)

    async def set_control(self, task_id: str, who: str) -> None:
        self.tab(task_id).control = who

    def control(self, task_id: str) -> str:
        return self.tabs[task_id].control if task_id in self.tabs else "agent"

    def has_session(self, task_id: str) -> bool:
        return task_id in self.tabs

    async def attach_file(self, task_id: str, name: str, mime: str, data: bytes) -> bool:
        if task_id not in self.tabs:
            return False
        obs = self.tabs[task_id].observation()
        if "upload" not in obs.flags and not any(f.type == "file" for f in obs.fields):
            return False
        self.attachments.setdefault(task_id, []).append({"name": name, "mime": mime, "size": len(data)})
        return True

    async def close(self, task_id: str) -> None:
        self.tabs.pop(task_id, None)

    async def shutdown(self) -> None:
        self.tabs.clear()

    # Test/live helper: the USER acting in live mode (bypasses the agent's control lock).
    async def user_action(self, task_id: str, call, value: str | None = None) -> None:
        tab = self.tab(task_id)
        saved, tab.control = tab.control, "agent"
        try:
            await self.execute(task_id, call, value)
        finally:
            tab.control = saved

# --- __init__.py ---

