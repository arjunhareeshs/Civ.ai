"""In-memory browser over declarative SiteSpecs. Same interface and errors as the real service.

Generic: it knows nothing about any particular service; sites are described in JSON.
"""

from __future__ import annotations

from urllib.parse import urlparse

from ...agent.policies.permissions import navigation_policy
from ...agent.state import BrowserObservation
from ..http.site_spec import FieldSpec, PageSpec, SiteSpec
from ..registry import ToolResult
from .errors import BrowserError, control_error
from .observer import build_observation
from .schemas import LocatorKind, Target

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
            tab.values.setdefault(tab.url, {})[f.name] = value or ""
        elif tool == "touch":
            cur = tab.here
            if call.action == "click":
                tab.click(call.target)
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
            data = {"png": PNG_STUB}
        elif tool == "wait_for_state":
            obs = tab.observation()
            want = call.visible_text or (call.target.value if call.target else "")
            if want.lower() not in (obs.text + " " + " ".join(f.label for f in obs.fields)).lower():
                raise BrowserError("timeout", f"'{want}' did not appear")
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

    async def screenshot(self, task_id: str, full_page: bool = False) -> bytes | None:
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
