"""Reliable file path, atomic I/O, MIME sniffing, and PDF parsing helpers."""

from __future__ import annotations

import os
import re
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from .privacy import protect

_WIN_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_STREAM_RE = re.compile(rb"stream(?:\r\n|\n|\r)(.*?)(?:\r\n|\n|\r)?endstream", re.DOTALL)
_PAGE_RE = re.compile(rb"/Type\s*/Page(?![a-zA-Z0-9_])")


def sanitize_filename(name: str, *, fallback: str = "file", max_len: int = 120) -> str:
    """Return a clean single-component filename safe across Windows and POSIX."""
    raw = (name or "").replace("\x00", "").strip()
    leaf = PurePosixPath(PureWindowsPath(raw).name).name
    cleaned = _WIN_BAD_CHARS.sub("_", leaf).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback
    stem, dot, ext = cleaned.rpartition(".")
    if not dot:
        stem, ext = cleaned, ""
    if stem.upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    if ext and len(ext) <= 12:
        keep_stem = max(1, max_len - len(ext) - 1)
        out = f"{stem[:keep_stem]}.{ext}"
    else:
        out = cleaned[:max_len]
    return out or fallback


def unique_path(directory: Path, file_name: str, *, fallback: str = "file") -> Path:
    """Resolve a collision-free destination path safely confined inside `directory`."""
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    safe = sanitize_filename(file_name, fallback=fallback)
    p = Path(safe)
    stem, suffix = p.stem or fallback, p.suffix
    candidate = (root / safe).resolve()
    idx = 1
    while candidate.exists() or candidate.parent != root:
        candidate = (root / f"{stem}-{idx}{suffix}").resolve()
        idx += 1
    if candidate.parent != root:
        raise ValueError(f"Unsafe path outside download directory: {file_name!r}")
    return candidate


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write bytes via temp file + atomic replace so partial writes never hit disk."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def sniff_mime(data: bytes) -> str | None:
    """Detect supported upload/download MIME types by magic bytes (not filename)."""
    if not data:
        return None
    if b"%PDF-" in data[:1024]:
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _decode_pdf_bytes(raw: bytes) -> str:
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    return raw.decode("latin-1", errors="replace")


def _parse_pdf_literal(buf: bytes, pos: int) -> tuple[str, int]:
    """Read a PDF literal string starting after '(' and return (decoded_text, next_pos)."""
    out = bytearray()
    depth = 1
    n = len(buf)
    escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12,
               ord("("): 40, ord(")"): 41, ord("\\"): 92}
    while pos < n and depth > 0:
        b = buf[pos]
        if b == ord("\\") and pos + 1 < n:
            nxt = buf[pos + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                pos += 2
            elif nxt in (10, 13):  # line continuation
                pos += 3 if nxt == 13 and pos + 2 < n and buf[pos + 2] == 10 else 2
            elif 48 <= nxt <= 55:  # octal \ddd
                oct_digits = bytes([nxt])
                pos += 2
                for _ in range(2):
                    if pos < n and 48 <= buf[pos] <= 55:
                        oct_digits += bytes([buf[pos]])
                        pos += 1
                    else:
                        break
                out.append(int(oct_digits, 8) & 0xFF)
            else:
                out.append(nxt)
                pos += 2
        elif b == ord("("):
            depth += 1
            out.append(b)
            pos += 1
        elif b == ord(")"):
            depth -= 1
            pos += 1
            if depth > 0:
                out.append(b)
        else:
            out.append(b)
            pos += 1
    return _decode_pdf_bytes(bytes(out)), pos


def _parse_pdf_hex(buf: bytes, pos: int) -> tuple[str, int]:
    """Read a PDF hex string starting after '<' and return (decoded_text, next_pos)."""
    end = buf.find(b">", pos)
    if end == -1:
        return "", len(buf)
    hex_bytes = re.sub(rb"\s+", b"", buf[pos:end])
    if len(hex_bytes) % 2 == 1:
        hex_bytes += b"0"
    try:
        raw = bytes.fromhex(hex_bytes.decode("ascii"))
    except ValueError:
        return "", end + 1
    return _decode_pdf_bytes(raw), end + 1


def _extract_stream_text(stream: bytes) -> list[str]:
    """Extract text strings from a decoded PDF content stream."""
    chunks: list[str] = []
    # Only scan BT..ET blocks when present; fall back to full stream if malformed.
    blocks = re.findall(rb"\bBT\b(.*?)\bET\b", stream, flags=re.DOTALL) or [stream]
    for blk in blocks:
        i, n = 0, len(blk)
        pending: list[str] = []
        in_array = False
        while i < n:
            b = blk[i]
            if b == ord("("):
                txt, i = _parse_pdf_literal(blk, i + 1)
                if txt:
                    pending.append(txt)
            elif b == ord("<") and (i + 1 >= n or blk[i + 1] != ord("<")):
                txt, i = _parse_pdf_hex(blk, i + 1)
                if txt:
                    pending.append(txt)
            elif b == ord("["):
                in_array = True
                i += 1
            elif b == ord("]"):
                in_array = False
                i += 1
            elif blk[i : i + 2] in (b"Tj", b"TJ") and (i + 2 == n or blk[i + 2 : i + 3] in (b" ", b"\n", b"\r", b"\t", b"")):
                if pending:
                    chunks.append("".join(pending))
                    pending.clear()
                i += 2
            elif b in (ord("'"), ord('"')) and not in_array:
                if pending:
                    chunks.append("".join(pending))
                    pending.clear()
                i += 1
            elif blk[i : i + 2] in (b"Td", b"TD", b"T*") and pending:
                chunks.append("".join(pending))
                pending.clear()
                i += 2
            else:
                i += 1
        if pending:
            chunks.append("".join(pending))
    return chunks


def _decompress_stream(raw_stream: bytes) -> bytes:
    for wbits in (15, -15, 47):
        try:
            return zlib.decompress(raw_stream, wbits)
        except zlib.error:
            continue
    return raw_stream


@dataclass(frozen=True)
class PdfParseResult:
    ok: bool
    page_count: int
    text: str
    scanned: bool = False
    error: str | None = None


def extract_pdf_text(data: bytes, *, max_chars: int = 12000) -> PdfParseResult:
    """Deterministically extract readable text and page count from PDF bytes."""
    if b"%PDF-" not in data[:1024]:
        return PdfParseResult(ok=False, page_count=0, text="", error="not a valid PDF header")
    page_count = max(1, len(_PAGE_RE.findall(data)))
    parts: list[str] = []
    for m in _STREAM_RE.finditer(data):
        raw = m.group(1)
        decoded = _decompress_stream(raw)
        if b"BT" in decoded or b"Tj" in decoded or b"TJ" in decoded:
            parts.extend(_extract_stream_text(decoded))
        if sum(len(p) for p in parts) >= max_chars * 2:
            break
    joined = re.sub(r"[ \t\f\v]+", " ", " ".join(parts))
    joined = re.sub(r"\s*\n\s*", "\n", joined).strip()
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip() + "..."
    scanned = not bool(joined)
    return PdfParseResult(ok=True, page_count=page_count, text=joined, scanned=scanned)


@dataclass(frozen=True)
class ParsedFile:
    file_name: str
    mime: str
    size: int
    page_count: int | None
    text: str
    text_preview: str
    scanned: bool
    ok: bool
    error: str | None = None


def parse_uploaded_file(data: bytes, mime: str, file_name: str) -> ParsedFile:
    """Normalize filename and extract safe, masked text/metadata from an upload."""
    safe_name = sanitize_filename(protect(file_name or "document").text, fallback="document")
    if mime == "application/pdf":
        res = extract_pdf_text(data)
        safe_text = protect(res.text).text if res.text else ""
        preview = safe_text[:800]
        return ParsedFile(
            file_name=safe_name,
            mime=mime,
            size=len(data),
            page_count=res.page_count,
            text=safe_text,
            text_preview=preview,
            scanned=res.scanned,
            ok=res.ok,
            error=res.error,
        )
    return ParsedFile(
        file_name=safe_name,
        mime=mime,
        size=len(data),
        page_count=None,
        text="",
        text_preview="",
        scanned=mime.startswith("image/"),
        ok=True,
    )
