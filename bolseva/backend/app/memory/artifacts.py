"""Session-wise artifact storage: screenshots, page snapshots, research extracts, procedures,
receipts and the conversation transcript.

One folder per user, under the storage root (DATA_DIR/users):

    <user_id>/
      uploads/<artifact_id>                         images and PDFs the user uploaded (source = user)
      sessions/active/<session_id>/                 while the conversation runs
          <task_id>/<artifact_id>                     files produced for a task
          _session/<artifact_id>                      files that belong to no task
      sessions/completed/<YYYY-MM-DD>/<session_id>/ after the session completes (moved, not copied)
          manifest.json                               index of the folder: ids, kinds, hashes (no content)
          _session/<artifact_id>                      includes the encrypted transcript
      tasks/<task_id>/<artifact_id>                 tasks run outside a session (CLI, worker-only)

Metadata lives in the `artifacts` table with the path RELATIVE to the root, so a completed folder
can move (or the whole root can, e.g. into a Docker volume) without breaking anything.
Content is encrypted at rest (Fernet) by default and verified by sha256 on read.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

from .privacy import protect

SESSION_LEVEL, MANIFEST = "_session", "manifest.json"


def session_folder(user_id: str, session_id: str) -> str:
    """Where a new session's files go (relative to the storage root)."""
    return f"{_safe(user_id)}/sessions/active/{_safe(session_id)}"


def _completed(folder: str) -> bool:
    return folder.startswith("completed/") or "/sessions/completed/" in folder


@dataclass(frozen=True)
class ArtifactRef:
    artifact_id: str
    kind: str
    title: str
    mime: str
    sha256: str
    size: int


class ArtifactStore:
    def __init__(self, store, root: Path, key: bytes, default_ttl_days: int = 90):
        self._store = store
        self.root = Path(root)
        self._fernet = Fernet(key)
        self._ttl_s = default_ttl_days * 86400
        # Completing a session moves its folder; a write must never land in a folder mid-move.
        self._move_lock = asyncio.Lock()

    # -- writing ----------------------------------------------------------------------------

    async def put(
        self, *, user_id: str, kind: str, data: bytes | str, mime: str, title: str,
        session_id: str | None = None, task_id: str | None = None, meta: dict[str, Any] | None = None,
        encrypt: bool = True, ttl_days: int | None = None,
    ) -> ArtifactRef:
        # Callers pass text that is already safe (protected user input, or page/research text
        # scrubbed of the task's known secrets); artifacts are also encrypted at rest.
        raw = data.encode("utf-8") if isinstance(data, str) else data
        digest = hashlib.sha256(raw).hexdigest()
        artifact_id = uuid.uuid4().hex
        async with self._move_lock:
            session = await self._store.get_session(session_id) if session_id else None
            base = self._session_dir(session_id, session, user_id)
            rel = f"{base}/{_safe(task_id) if task_id else SESSION_LEVEL}/{artifact_id}"
            path = self._abs(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self._fernet.encrypt(raw) if encrypt else raw)
            now = self._store.clock()
            ttl = (ttl_days * 86400) if ttl_days is not None else self._ttl_s
            await self._store.add_artifact({
                "artifact_id": artifact_id, "user_id": user_id, "session_id": session_id, "task_id": task_id,
                "kind": kind, "title": protect(title).text[:200], "mime": mime, "path": rel, "sha256": digest,
                "size": len(raw), "encrypted": int(encrypt), "meta_json": json.dumps(meta or {}, default=str),
                "created_at": now, "expires_at": now + ttl if ttl else None,
            })
            if session and session.get("status") == "completed":
                await self._write_manifest(session_id)  # a late file (background task) joins the index
        return ArtifactRef(artifact_id, kind, title, mime, digest, len(raw))

    async def complete_session(self, session_id: str, transcript: list[dict] | None = None) -> str | None:
        """Close the session's folder: save the transcript, move active/ -> completed/<date>/,
        repoint the rows, write manifest.json. Idempotent. Returns the folder (relative)."""
        session = await self._store.get_session(session_id)
        if session is None:
            return None
        if transcript is not None and not await self._store.list_artifacts(session_id=session_id, kind="transcript"):
            await self.put(user_id=session["user_id"], kind="transcript", session_id=session_id, mime="application/json",
                           title="Conversation transcript",
                           data=json.dumps(transcript, ensure_ascii=False, default=str, indent=1))
        async with self._move_lock:
            session = await self._store.get_session(session_id)
            current = self._session_dir(session_id, session, session["user_id"])
            if _completed(current):
                await self._write_manifest(session_id)
                return current
            day = time.strftime("%Y-%m-%d", time.gmtime(session.get("ended_at") or self._store.clock()))
            target = f"{_safe(session['user_id'])}/sessions/completed/{day}/{_safe(session_id)}"
            src, dst = self._abs(current), self._abs(target)
            moved = False
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(shutil.move, str(src), str(dst))
                moved = True
            try:
                await self._store.complete_session_folder(session_id, current, target)
            except BaseException:
                if moved:  # keep files and rows consistent
                    await asyncio.to_thread(shutil.move, str(dst), str(src))
                raise
            await self._write_manifest(session_id)
            return target

    # -- reading ------------------------------------------------------------------------------

    async def get(self, artifact_id: str) -> tuple[dict, bytes]:
        row = await self._store.get_artifact(artifact_id)
        if row is None:
            raise KeyError(artifact_id)
        blob = self._abs(row["path"]).read_bytes()
        raw = self._fernet.decrypt(blob) if row["encrypted"] else blob
        if hashlib.sha256(raw).hexdigest() != row["sha256"]:
            raise ValueError(f"artifact {artifact_id} failed its integrity check")
        row["meta"] = json.loads(row.pop("meta_json"))
        return row, raw

    async def get_text(self, artifact_id: str) -> str:
        return (await self.get(artifact_id))[1].decode("utf-8")

    async def list(self, *, task_id: str | None = None, session_id: str | None = None,
                   kind: str | None = None, user_id: str | None = None, source: str | None = None) -> list[dict]:
        rows = await self._store.list_artifacts(task_id=task_id, session_id=session_id, kind=kind,
                                                user_id=user_id, source=source)
        for r in rows:
            r["meta"] = json.loads(r.pop("meta_json"))
            r.pop("path", None)
        return rows

    def folder(self, session_id: str, session: dict | None) -> Path:
        """Absolute folder of a session (for operators; the API never exposes paths)."""
        return self._abs(self._session_dir(session_id, session, session["user_id"] if session else "_"))

    # -- user uploads -----------------------------------------------------------------------------

    async def put_upload(self, *, user_id: str, data: bytes, file_name: str, mime: str,
                         session_id: str | None = None, task_id: str | None = None,
                         meta: dict[str, Any] | None = None) -> ArtifactRef:
        """A file the user gave us (bill photo, certificate PDF): encrypted into <user>/uploads/."""
        digest = hashlib.sha256(data).hexdigest()
        artifact_id = uuid.uuid4().hex
        rel = f"{_safe(user_id)}/uploads/{artifact_id}"
        path = self._abs(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self._fernet.encrypt(data))
        name = protect(file_name).text[:200]  # a file name can carry an ID number
        now = self._store.clock()
        await self._store.add_artifact({
            "artifact_id": artifact_id, "user_id": user_id, "session_id": session_id, "task_id": task_id,
            "source": "user", "kind": "upload", "title": name, "file_name": name, "mime": mime, "path": rel,
            "sha256": digest, "size": len(data), "encrypted": 1, "meta_json": json.dumps(meta or {}, default=str),
            "created_at": now, "expires_at": now + self._ttl_s if self._ttl_s else None,
        })
        return ArtifactRef(artifact_id, "upload", name, mime, digest, len(data))

    async def delete(self, artifact_id: str) -> None:
        row = await self._store.get_artifact(artifact_id)
        if row is None:
            raise KeyError(artifact_id)
        self._abs(row["path"]).unlink(missing_ok=True)
        await self._store.delete_artifact(artifact_id)

    def local_path(self, row: dict) -> Path:
        return self._abs(row["path"])

    async def purge_expired(self) -> int:
        rows = await self._store.expired_artifacts()
        for r in rows:
            self._abs(r["path"]).unlink(missing_ok=True)
            await self._store.delete_artifact(r["artifact_id"])
        return len(rows)

    # -- internals ------------------------------------------------------------------------------

    def _session_dir(self, session_id: str | None, session: dict | None, user_id: str) -> str:
        if not session_id:
            return f"{_safe(user_id)}/tasks"
        if session and session.get("artifacts_dir"):
            return session["artifacts_dir"]
        return f"active/{_safe(session_id)}"  # sessions created before per-user folders

    def _abs(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else self.root / p

    async def _write_manifest(self, session_id: str) -> None:
        session = await self._store.get_session(session_id)
        rows = await self._store.list_artifacts(session_id=session_id)
        base = self._session_dir(session_id, session, session["user_id"])
        manifest = {
            "session_id": session_id, "user_id": session["user_id"], "channel": session["channel"],
            "lang": session["lang"], "status": session["status"], "started_at": session["started_at"],
            "ended_at": session["ended_at"],
            # Titles are privacy-protected at write; content stays encrypted in the files.
            "artifacts": [{
                "artifact_id": r["artifact_id"], "task_id": r["task_id"], "kind": r["kind"], "title": r["title"],
                "mime": r["mime"], "size": r["size"], "sha256": r["sha256"], "encrypted": bool(r["encrypted"]),
                "file": r["path"][len(base) + 1:] if r["path"].startswith(base + "/") else r["path"],
                "created_at": r["created_at"],
            } for r in rows],
        }
        path = self._abs(base) / MANIFEST
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)  # atomic: a reader never sees half a manifest


def _safe(part: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in part)[:64]
