"""Unit and Playwright integration tests for file I/O, PDF parsing, and browser downloads."""

from __future__ import annotations

import threading
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from app.agent.session import App
from app.api import create_api
from app.browser import BrowserSessionManager, Navigate, PlaywrightBrowserService, Target, Touch
from app.files import (
    atomic_write_bytes,
    extract_pdf_text,
    parse_uploaded_file,
    sanitize_filename,
    sniff_mime,
    unique_path,
)
from app.memory_store import build_packet, gather

from ..agent.fakes import make_env


def _make_pdf(text_stream: bytes, *, compress: bool = False, leading: bytes = b"") -> bytes:
    payload = zlib.compress(text_stream) if compress else text_stream
    filt = b"/Filter /FlateDecode " if compress else b""
    return (
        leading
        + b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        + b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        + b"3 0 obj\n<< /Type /Page /Parent 2 0 R >>\nendobj\n"
        + b"4 0 obj\n<< " + filt + f"/Length {len(payload)} >>\nstream\n".encode()
        + payload
        + b"\nendstream\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )


def test_sanitize_and_unique_path(tmp_path):
    assert sanitize_filename(r"C:\fakepath\my<bill>?.pdf") == "my_bill__.pdf"
    assert sanitize_filename("../../secret/CON.pdf") == "_CON.pdf"
    assert sanitize_filename("   ") == "file"

    p1 = unique_path(tmp_path, "receipt.pdf")
    p1.write_bytes(b"a")
    p2 = unique_path(tmp_path, "receipt.pdf")
    assert p1.name == "receipt.pdf" and p2.name == "receipt-1.pdf"
    assert p1.parent == tmp_path.resolve() and p2.parent == tmp_path.resolve()


def test_atomic_write_and_mime_sniffing(tmp_path):
    target = tmp_path / "nested" / "out.bin"
    atomic_write_bytes(target, b"hello")
    atomic_write_bytes(target, b"world")
    assert target.read_bytes() == b"world"
    assert [p.name for p in target.parent.iterdir()] == ["out.bin"]

    assert sniff_mime(b"\xef\xbb\xbf  %PDF-1.7\n...") == "application/pdf"
    assert sniff_mime(b"not a pdf") is None


def test_pdf_text_extraction_uncompressed_and_flate():
    raw_pdf = _make_pdf(b"BT /F1 12 Tf 72 720 Td (Hello \\(BolSeva\\)) Tj [(Bill ) 10 (Amount)] TJ ET")
    r1 = extract_pdf_text(raw_pdf)
    assert r1.ok and r1.page_count == 1 and not r1.scanned
    assert "Hello (BolSeva)" in r1.text and "Bill Amount" in r1.text

    comp_pdf = _make_pdf(b"BT /F1 12 Tf <feff00540061006d0069006c> Tj ET", compress=True)
    r2 = extract_pdf_text(comp_pdf)
    assert r2.ok and "Tamil" in r2.text

    scanned_pdf = _make_pdf(b"q 100 0 0 100 0 0 cm /Im0 Do Q")
    r3 = extract_pdf_text(scanned_pdf)
    assert r3.ok and r3.scanned and r3.text == ""


def test_parse_uploaded_file_masks_sensitive_numbers():
    pdf = _make_pdf(b"BT (Customer Aadhaar 2345 6789 0124 Bill 500) Tj ET", compress=True)
    parsed = parse_uploaded_file(pdf, "application/pdf", "bill 2345 6789 0124.pdf")
    assert parsed.ok and "2345 6789 0124" not in parsed.file_name
    assert "2345 6789 0124" not in parsed.text
    assert "Bill 500" in parsed.text


async def test_upload_pdf_is_parsed_and_included_in_working_packet(tmp_path):
    env = await make_env(tmp_path)
    app = App(env.runtime, env.sessions, env.deps, None, upload_max_bytes=1024 * 1024)
    api = create_api(app, run_worker=False)
    pdf = _make_pdf(b"BT (Income Certificate Ref 9988) Tj ET", compress=True, leading=b"  ")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as c:
        sid = (await c.post("/api/sessions", json={"user_id": "u1"})).json()["session_id"]
        r = await c.post(f"/api/sessions/{sid}/messages", json={"text": "Check my uploaded PDF"})
        tid = r.json()["task_id"]

        up = (await c.post(f"/api/sessions/{sid}/uploads",
                           files={"file": ("doc.pdf", pdf, "application/pdf")})).json()
        assert up["mime"] == "application/pdf"
        assert up["parsed"]["ok"] is True
        assert "Income Certificate Ref 9988" in up["parsed"]["text_preview"]

        # ArtifactStore.get_text extracts PDF text rather than crashing on UTF-8 decode.
        assert "Income Certificate Ref 9988" in await env.deps.memory.artifacts.get_text(up["artifact_id"])

        # WorkingPacket exposes parsed upload content to the LLM planner.
        task = await env.store.get_task(tid)
        mem_ctx = await gather(env.deps.memory, task)
        pkt = build_packet(task, 2000, {"turns": 10}, memory=mem_ctx)
        assert "## UPLOADED_FILES" in pkt.text
        assert "Income Certificate Ref 9988" in pkt.text

        # Artifact endpoint supports explicit attachment downloads.
        dl_resp = await c.get(f"/api/artifacts/{up['artifact_id']}?download=true")
        assert dl_resp.status_code == 200
        assert dl_resp.headers["content-disposition"].startswith("attachment;")
    await env.close()


async def test_browser_triggered_download_saves_to_designated_directory(tmp_path):
    pdf_bytes = _make_pdf(b"BT (Official Receipt 42) Tj ET", compress=True)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: D401
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/receipt":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="receipt:42?.pdf"')
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)
                return
            html = (
                b"<!doctype html><html><body>"
                b"<h1>Receipt Portal</h1>"
                b"<a href='/receipt' download='receipt:42?.pdf'>Download Receipt</a>"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_port
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    dl_dir = tmp_path / "downloads"
    mgr = BrowserSessionManager(headless=True, dev_hosts=["127.0.0.1"], downloads_dir=dl_dir)
    svc = PlaywrightBrowserService(mgr)
    try:
        nav = await svc.execute("task-dl", Navigate(url=f"http://127.0.0.1:{port}/"), None)
        assert nav.ok
        res = await svc.execute("task-dl", Touch(action="click", target=Target(kind="role", role="link", value="Download Receipt")), None)
        assert res.ok
        dls = res.data.get("downloads") or []
        assert len(dls) == 1
        assert dls[0]["saved"] is True
        assert dls[0]["file_name"] == "receipt_42_.pdf"
        saved_path = dl_dir / "task-dl" / "receipt_42_.pdf"
        assert saved_path.exists()
        assert saved_path.read_bytes() == pdf_bytes
    finally:
        await mgr.shutdown()
        srv.shutdown()
        srv.server_close()
