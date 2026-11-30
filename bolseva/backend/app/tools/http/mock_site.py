"""Local mock website served from a SiteSpec JSON (stdlib only). For real-browser tests and demos.

    with MockSite(SiteSpec.load(path)) as site: print(site.base_url)   # http://127.0.0.1:<port>

Generic: every page, form and validation rule comes from the spec. Never touches real sites.
"""

from __future__ import annotations

import html
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .site_spec import FormSpec, PageSpec, SiteSpec


def _render_form(form: FormSpec, action: str, values: dict, errors: list[str]) -> str:
    out = [f"<p role='alert' class='error'>{html.escape(e)}</p>" for e in errors]
    out.append(f"<form method='post' action='{html.escape(action)}'>")
    for f in form.fields:
        fid = f"f_{f.name}"
        req = " required" if f.required else ""
        out.append(f"<label for='{fid}'>{html.escape(f.label)}</label>")
        v = html.escape(values.get(f.name, ""))
        if f.type == "select":
            opts = ["<option value=''>Choose</option>"] + [
                f"<option{' selected' if o == values.get(f.name) else ''}>{html.escape(o)}</option>" for o in f.options]
            out.append(f"<select id='{fid}' name='{f.name}'{req}>{''.join(opts)}</select>")
        elif f.type == "checkbox":
            out.append(f"<input type='checkbox' id='{fid}' name='{f.name}' value='checked'>")
        else:
            out.append(f"<input type='{f.type}' id='{fid}' name='{f.name}' value='{v}'>")
    out.append(f"<button type='submit'>{html.escape(form.submit)}</button></form>")
    return "".join(out)


def _page_html(spec: SiteSpec, page: PageSpec, ref: str, values: dict, errors: list[str]) -> bytes:
    links = " ".join(f"<a href='{html.escape(l.to)}'>{html.escape(l.text)}</a>" for l in page.links)
    form = _render_form(page.form, page.path, values, errors) if page.form else ""
    body = (f"<h1>{html.escape(page.heading)}</h1><p>{html.escape(page.text.replace('{ref}', ref))}</p>"
            f"{form}<nav>{links}</nav>"
            "<img src='https://tracker.example/pixel.gif' alt=''>")  # off-domain request for guard tests
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(page.title)}</title>"
            f"</head><body>{body}</body></html>").encode()


class MockSite:
    def __init__(self, spec: SiteSpec):
        self.spec = spec
        self.submissions: list[dict] = []
        self._ref_n = 4520
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body: bytes, status: int = 200):
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                page = site.spec.page(urlparse(self.path).path)
                if page is None:
                    self._send(b"<h1>Not found</h1>", 404)
                    return
                self._send(_page_html(site.spec, page, site.ref, {}, []))

            def do_POST(self):
                page = site.spec.page(urlparse(self.path).path)
                if page is None or page.form is None:
                    self._send(b"<h1>Not found</h1>", 404)
                    return
                n = int(self.headers.get("Content-Length", 0))
                data = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
                errors = site.spec.validate_form(page.form, data)
                if errors:
                    self._send(_page_html(site.spec, page, site.ref, data, errors), 400)
                    return
                site._ref_n += 1
                site.submissions.append(data)
                self.send_response(303)
                self.send_header("Location", page.form.next)
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def ref(self) -> str:
        return f"{self.spec.reference_prefix}-{self._ref_n}"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "MockSite":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
