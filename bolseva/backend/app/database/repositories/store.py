"""SqliteStore: every read/write the agent does. One class so a Postgres store can replace it.

Writes that must be atomic across processes (leases, job claims) use BEGIN IMMEDIATE.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from ...agent.state import Event, TaskState
from ..connection import Database


@dataclass
class Job:
    id: str
    task_id: str
    run_at: float
    reason: str
    payload: dict[str, Any]
    status: str
    attempts: int


@dataclass
class LedgerEntry:
    idem_key: str
    status: str
    result: dict[str, Any] | None


_SESSION_COLS = ["session_id", "user_id", "channel", "lang", "active_task_id", "summary", "started_at",
                 "ended_at", "status", "artifacts_dir", "last_activity_at", "voice_room"]
_USER_COLS = ["user_id", "display_name", "preferred_lang", "created_at", "last_seen_at"]
ART_COLS = ["artifact_id", "user_id", "session_id", "task_id", "source", "kind", "title", "file_name", "mime", "path",
            "sha256", "size", "encrypted", "meta_json", "created_at", "expires_at"]
_MESSAGE_COLS = ["message_id", "session_id", "task_id", "role", "text_en", "text_original", "lang", "kind",
                 "meta_json", "created_at"]
_CONVERSATION_COLS = ["session_id", "user_id", "channel", "lang", "status", "summary", "active_task_id",
                      "artifacts_dir", "started_at", "ended_at", "last_activity_at", "message_count",
                      "artifact_count"]


class SqliteStore:
    dialect = "sqlite"

    def __init__(self, database: Database, clock: Callable[[], float] = time.time):
        self.database = database
        self._db: aiosqlite.Connection = database.conn
        # One shared connection: a statement from another coroutine must never land inside
        # someone else's open transaction, so every statement goes through `_x`.
        self._lock = asyncio.Lock()
        self._tx_owner: asyncio.Task | None = None
        self.clock = clock

    @classmethod
    async def open(cls, path: Path | str, clock: Callable[[], float] = time.time) -> "SqliteStore":
        return cls(await Database.open(path), clock)

    async def close(self) -> None:
        async with self._lock:  # let an in-flight statement finish first
            await self.database.close()

    async def ping(self) -> bool:
        async with self._lock:
            return await self.database.ping()

    async def _x(self, sql: str, args: tuple = ()) -> aiosqlite.Cursor:
        if self._tx_owner is not None and self._tx_owner is asyncio.current_task():
            return await self._db.execute(sql, args)  # already inside our own transaction
        async with self._lock:
            return await self._db.execute(sql, args)

    async def _tx(self, fn):
        async with self._lock:
            self._tx_owner = asyncio.current_task()
            try:
                await self._db.execute("BEGIN IMMEDIATE")
                try:
                    out = await fn()
                    await self._db.execute("COMMIT")
                    return out
                except BaseException:
                    await self._db.execute("ROLLBACK")
                    raise
            finally:
                self._tx_owner = None

    # -- users -----------------------------------------------------------------

    async def ensure_user(self, user_id: str, lang: str | None = None, display_name: str | None = None) -> None:
        """Create the user on first contact; refresh last_seen (and language / name when given)."""
        now = self.clock()
        await self._x("INSERT OR IGNORE INTO users (user_id, preferred_lang, created_at, last_seen_at)"
                      " VALUES (?, ?, ?, ?)", (user_id, lang or "en", now, now))
        await self._x("UPDATE users SET last_seen_at = ?, preferred_lang = COALESCE(?, preferred_lang),"
                      " display_name = COALESCE(?, display_name) WHERE user_id = ?",
                      (now, lang, display_name, user_id))

    async def get_user(self, user_id: str) -> dict | None:
        cur = await self._x(f"SELECT {', '.join(_USER_COLS)} FROM users WHERE user_id = ?", (user_id,))
        r = await cur.fetchone()
        return dict(zip(_USER_COLS, r)) if r else None

    # -- tasks -----------------------------------------------------------------

    async def create_task(self, task: TaskState) -> None:
        await self.ensure_user(task.user_id)
        now = self.clock()
        await self._x(
            "INSERT INTO tasks (task_id, user_id, status, stage, state_json, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task.task_id, task.user_id, task.status, task.stage, task.model_dump_json(), now, now),
        )

    async def get_task(self, task_id: str) -> TaskState | None:
        cur = await self._x("SELECT state_json FROM tasks WHERE task_id = ?", (task_id,))
        row = await cur.fetchone()
        return TaskState.model_validate_json(row[0]) if row else None

    async def list_tasks(self, user_id: str) -> list[TaskState]:
        cur = await self._x(
            "SELECT state_json FROM tasks WHERE user_id = ? ORDER BY updated_at DESC", (user_id,)
        )
        return [TaskState.model_validate_json(r[0]) for r in await cur.fetchall()]

    async def save_task(self, task: TaskState, processed_event_id: str | None = None) -> None:
        """Save state; optionally mark the event processed in the same transaction."""

        async def body():
            await self._x(
                "UPDATE tasks SET status = ?, stage = ?, state_json = ?, version = version + 1,"
                " updated_at = ? WHERE task_id = ?",
                (task.status, task.stage, task.model_dump_json(), self.clock(), task.task_id),
            )
            if processed_event_id:
                await self._x(
                    "UPDATE task_events SET processed = 1 WHERE event_id = ?", (processed_event_id,)
                )

        await self._tx(body)

    # -- task lease (one turn per task at a time) ---------------------------------

    async def acquire_lease(self, task_id: str, owner: str, ttl_s: float) -> bool:
        async def body():
            now = self.clock()
            cur = await self._x(
                "UPDATE tasks SET lease_owner = ?, lease_until = ? WHERE task_id = ?"
                " AND (lease_owner IS NULL OR lease_until < ? OR lease_owner = ?)",
                (owner, now + ttl_s, task_id, now, owner),
            )
            return cur.rowcount == 1

        return await self._tx(body)

    async def release_lease(self, task_id: str, owner: str) -> None:
        await self._x(
            "UPDATE tasks SET lease_owner = NULL, lease_until = NULL WHERE task_id = ? AND lease_owner = ?",
            (task_id, owner),
        )

    # -- event log -----------------------------------------------------------------

    async def event_status(self, event_id: str) -> bool | None:
        """None = never seen, False = seen but not finished (crash), True = processed."""
        cur = await self._x("SELECT processed FROM task_events WHERE event_id = ?", (event_id,))
        row = await cur.fetchone()
        return None if row is None else bool(row[0])

    async def append_event(self, event: Event, processed: bool = False) -> bool:
        cur = await self._x(
            "INSERT OR IGNORE INTO task_events (event_id, task_id, kind, payload_json, created_at, processed)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (event.event_id, event.task_id, event.kind, event.model_dump_json(), self.clock(), int(processed)),
        )
        return cur.rowcount == 1

    async def get_event(self, event_id: str) -> Event | None:
        cur = await self._x("SELECT payload_json FROM task_events WHERE event_id = ?", (event_id,))
        row = await cur.fetchone()
        return Event.model_validate_json(row[0]) if row else None

    async def audit(self, task_id: str, kind: str, data: dict[str, Any]) -> None:
        """Append-only audit record (guard verdicts, approvals, actions). Data must be redacted."""
        await self._x(
            "INSERT INTO task_events (event_id, task_id, kind, payload_json, created_at, processed)"
            " VALUES (?, ?, ?, ?, ?, 1)",
            (f"audit:{uuid.uuid4().hex}", task_id, f"audit.{kind}", json.dumps(data, default=str), self.clock()),
        )

    async def events(self, task_id: str, kind_prefix: str = "") -> list[tuple[str, dict]]:
        cur = await self._x(
            "SELECT kind, payload_json FROM task_events WHERE task_id = ? AND kind LIKE ? ORDER BY seq",
            (task_id, kind_prefix + "%"),
        )
        return [(k, json.loads(p)) for k, p in await cur.fetchall()]

    async def unprocessed_events(self, older_than_s: float) -> list[Event]:
        cur = await self._x(
            "SELECT e.payload_json FROM task_events e JOIN tasks t ON t.task_id = e.task_id"
            " WHERE e.processed = 0 AND e.created_at <= ?"
            " AND (t.lease_owner IS NULL OR t.lease_until < ?) ORDER BY e.seq",
            (self.clock() - older_than_s, self.clock()),
        )
        return [Event.model_validate_json(r[0]) for r in await cur.fetchall()]

    # -- action ledger (idempotency) ---------------------------------------------------

    async def ledger_get(self, key: str) -> LedgerEntry | None:
        cur = await self._x("SELECT status, result_json FROM action_ledger WHERE idem_key = ?", (key,))
        row = await cur.fetchone()
        if row is None:
            return None
        return LedgerEntry(key, row[0], json.loads(row[1]) if row[1] else None)

    async def ledger_start(self, key: str, task_id: str, action: dict[str, Any]) -> None:
        now = self.clock()
        await self._x(
            "INSERT OR REPLACE INTO action_ledger (idem_key, task_id, status, action_json, created_at, updated_at)"
            " VALUES (?, ?, 'started', ?, ?, ?)",
            (key, task_id, json.dumps(action, default=str), now, now),
        )

    async def ledger_finish(self, key: str, result: dict[str, Any]) -> None:
        await self._x(
            "UPDATE action_ledger SET status = 'done', result_json = ?, updated_at = ? WHERE idem_key = ?",
            (json.dumps(result, default=str), self.clock(), key),
        )

    # -- scheduled jobs ------------------------------------------------------------------

    async def schedule_job(self, task_id: str, run_at: float, reason: str, payload: dict | None = None) -> str:
        job_id = uuid.uuid4().hex
        await self._x(
            "INSERT INTO scheduled_jobs (id, task_id, run_at, reason, payload_json, status)"
            " VALUES (?, ?, ?, ?, ?, 'pending')",
            (job_id, task_id, run_at, reason, json.dumps(payload or {})),
        )
        return job_id

    async def claim_due_jobs(self, lease_s: float, limit: int = 10) -> list[Job]:
        """Atomically claim due jobs. Running jobs whose lease expired (worker died) are reclaimed."""

        async def body():
            now = self.clock()
            cur = await self._x(
                "SELECT id, task_id, run_at, reason, payload_json, status, attempts FROM scheduled_jobs"
                " WHERE (status = 'pending' AND run_at <= ?) OR (status = 'running' AND lease_until < ?)"
                " ORDER BY run_at LIMIT ?",
                (now, now, limit),
            )
            rows = await cur.fetchall()
            jobs = []
            for r in rows:
                await self._x(
                    "UPDATE scheduled_jobs SET status = 'running', lease_until = ?, attempts = attempts + 1"
                    " WHERE id = ?",
                    (now + lease_s, r[0]),
                )
                jobs.append(Job(r[0], r[1], r[2], r[3], json.loads(r[4]), "running", r[6] + 1))
            return jobs

        return await self._tx(body)

    async def finish_job(self, job_id: str, status: str = "done", error: str | None = None) -> None:
        await self._x(
            "UPDATE scheduled_jobs SET status = ?, lease_until = NULL, last_error = ? WHERE id = ?",
            (status, error, job_id),
        )

    async def retry_job(self, job_id: str, run_at: float, error: str) -> None:
        await self._x(
            "UPDATE scheduled_jobs SET status = 'pending', run_at = ?, lease_until = NULL, last_error = ?"
            " WHERE id = ?",
            (run_at, error, job_id),
        )

    async def cancel_jobs(self, task_id: str, reason: str | None = None) -> None:
        sql = "UPDATE scheduled_jobs SET status = 'cancelled' WHERE task_id = ? AND status = 'pending'"
        args: tuple = (task_id,)
        if reason:
            sql += " AND reason = ?"
            args += (reason,)
        await self._x(sql, args)

    async def jobs(self, task_id: str) -> list[Job]:
        cur = await self._x(
            "SELECT id, task_id, run_at, reason, payload_json, status, attempts FROM scheduled_jobs"
            " WHERE task_id = ? ORDER BY run_at",
            (task_id,),
        )
        return [Job(r[0], r[1], r[2], r[3], json.loads(r[4]), r[5], r[6]) for r in await cur.fetchall()]

    # -- secrets (vault backend) ------------------------------------------------------------

    async def put_secret(self, ref: str, task_id: str, kind: str, ciphertext: bytes) -> None:
        await self._x(
            "INSERT OR REPLACE INTO secrets (ref, task_id, kind, ciphertext, created_at) VALUES (?, ?, ?, ?, ?)",
            (ref, task_id, kind, ciphertext, self.clock()),
        )

    async def get_secret(self, ref: str) -> bytes | None:
        cur = await self._x("SELECT ciphertext FROM secrets WHERE ref = ?", (ref,))
        row = await cur.fetchone()
        return bytes(row[0]) if row else None

    async def count_secrets(self, task_id: str, kind: str) -> int:
        cur = await self._x(
            "SELECT COUNT(*) FROM secrets WHERE task_id = ? AND kind = ?", (task_id, kind)
        )
        return (await cur.fetchone())[0]

    # -- sessions ---------------------------------------------------------------------------

    async def create_session(self, session_id: str, user_id: str, channel: str, lang: str,
                             artifacts_dir: str | None = None) -> None:
        await self.ensure_user(user_id, lang)
        now = self.clock()
        await self._x(
            "INSERT INTO sessions (session_id, user_id, channel, lang, started_at, status, artifacts_dir,"
            " last_activity_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
            (session_id, user_id, channel, lang, now, artifacts_dir, now),
        )

    async def get_session(self, session_id: str) -> dict | None:
        cur = await self._x(f"SELECT {', '.join(_SESSION_COLS)} FROM sessions WHERE session_id = ?", (session_id,))
        r = await cur.fetchone()
        return dict(zip(_SESSION_COLS, r)) if r else None

    async def idle_sessions(self, idle_before: float, limit: int = 50) -> list[str]:
        """Active sessions with no activity since `idle_before` (closed tab, dropped call)."""
        cur = await self._x(
            "SELECT session_id FROM sessions WHERE status = 'active'"
            " AND COALESCE(last_activity_at, started_at) < ? ORDER BY last_activity_at LIMIT ?",
            (idle_before, limit))
        return [r[0] for r in await cur.fetchall()]

    async def conversations(self, user_id: str, limit: int = 50) -> list[dict]:
        cur = await self._x(
            f"SELECT {', '.join(_CONVERSATION_COLS)} FROM conversations WHERE user_id = ?"
            " ORDER BY started_at DESC LIMIT ?", (user_id, limit))
        return [dict(zip(_CONVERSATION_COLS, r)) for r in await cur.fetchall()]

    async def conversation(self, session_id: str) -> dict | None:
        cur = await self._x(
            f"SELECT {', '.join(_CONVERSATION_COLS)} FROM conversations WHERE session_id = ?", (session_id,))
        r = await cur.fetchone()
        return dict(zip(_CONVERSATION_COLS, r)) if r else None

    async def update_session(self, session_id: str, **fields) -> None:
        allowed = {"active_task_id", "summary", "ended_at", "lang", "status", "artifacts_dir", "last_activity_at",
                   "voice_room"}
        sets = [k for k in fields if k in allowed]
        if not sets:
            return
        await self._x(
            f"UPDATE sessions SET {', '.join(f'{k} = ?' for k in sets)} WHERE session_id = ?",
            (*[fields[k] for k in sets], session_id),
        )

    async def last_session(self, user_id: str, exclude: str | None = None) -> dict | None:
        cur = await self._x(
            "SELECT session_id FROM sessions WHERE user_id = ? AND session_id != ? ORDER BY started_at DESC LIMIT 1",
            (user_id, exclude or ""))
        r = await cur.fetchone()
        return await self.get_session(r[0]) if r else None

    # -- conversation -----------------------------------------------------------------------

    async def add_message(self, message_id: str, session_id: str | None, task_id: str | None, role: str,
                          text_en: str, text_original: str | None, lang: str, kind: str,
                          meta: dict[str, Any] | None = None) -> None:
        async def body():
            now = self.clock()
            await self._x(
                "INSERT OR IGNORE INTO messages (message_id, session_id, task_id, role, text_en, text_original,"
                " lang, kind, meta_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (message_id, session_id, task_id, role, text_en, text_original, lang, kind,
                 json.dumps(meta or {}, default=str), now),
            )
            if session_id:
                await self._x("UPDATE sessions SET last_activity_at = ? WHERE session_id = ?", (now, session_id))

        await self._tx(body)

    async def messages(self, *, session_id: str | None = None, task_id: str | None = None,
                       limit: int = 200) -> list[dict]:
        col, val = ("session_id", session_id) if session_id else ("task_id", task_id)
        cur = await self._x(
            f"SELECT {', '.join(_MESSAGE_COLS)} FROM messages WHERE {col} = ? ORDER BY seq DESC LIMIT ?",
            (val, limit))
        rows = [dict(zip(_MESSAGE_COLS, r)) for r in reversed(await cur.fetchall())]
        for r in rows:
            r["meta"] = json.loads(r.pop("meta_json") or "{}")
        return rows

    # -- artifacts ---------------------------------------------------------------------------

    async def add_artifact(self, row: dict) -> None:
        await self.ensure_user(row["user_id"])
        row = {"source": "agent", "file_name": None, **row}
        await self._x(
            f"INSERT INTO artifacts ({', '.join(ART_COLS)}) VALUES ({', '.join('?' * len(ART_COLS))})",
            tuple(row[c] for c in ART_COLS),
        )

    async def get_artifact(self, artifact_id: str) -> dict | None:
        cur = await self._x(f"SELECT {', '.join(ART_COLS)} FROM artifacts WHERE artifact_id = ?", (artifact_id,))
        r = await cur.fetchone()
        return dict(zip(ART_COLS, r)) if r else None

    async def list_artifacts(self, *, task_id: str | None = None, session_id: str | None = None,
                             kind: str | None = None, user_id: str | None = None,
                             source: str | None = None) -> list[dict]:
        where, args = [], []
        for col, val in (("task_id", task_id), ("session_id", session_id), ("kind", kind), ("user_id", user_id),
                         ("source", source)):
            if val:
                where.append(f"{col} = ?")
                args.append(val)
        sql = f"SELECT {', '.join(ART_COLS)} FROM artifacts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        cur = await self._x(sql + " ORDER BY created_at", tuple(args))
        return [dict(zip(ART_COLS, r)) for r in await cur.fetchall()]

    async def expired_artifacts(self) -> list[dict]:
        cur = await self._x(
            f"SELECT {', '.join(ART_COLS)} FROM artifacts WHERE expires_at IS NOT NULL AND expires_at < ?",
            (self.clock(),))
        return [dict(zip(ART_COLS, r)) for r in await cur.fetchall()]

    async def delete_artifact(self, artifact_id: str) -> None:
        await self._x("DELETE FROM artifacts WHERE artifact_id = ?", (artifact_id,))

    async def complete_session_folder(self, session_id: str, old_prefix: str, new_prefix: str) -> None:
        """After the session folder moved: repoint its artifacts and mark the session completed."""
        old, new = old_prefix.rstrip("/") + "/", new_prefix.rstrip("/") + "/"

        async def body():
            await self._x(
                "UPDATE artifacts SET path = ? || substr(path, ?) WHERE substr(path, 1, ?) = ?",
                (new, len(old) + 1, len(old), old))
            await self._x("UPDATE sessions SET artifacts_dir = ?, status = 'completed' WHERE session_id = ?",
                          (new_prefix.rstrip("/"), session_id))

        await self._tx(body)

    # -- user memory --------------------------------------------------------------------------

    async def set_user_memory(self, user_id: str, key: str, value: str, source: str, consented: bool) -> None:
        await self.ensure_user(user_id)
        await self._x(
            "INSERT OR REPLACE INTO user_memories (user_id, key, value, source, consented, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (user_id, key, value, source, int(consented), self.clock()))

    async def user_memories(self, user_id: str) -> dict[str, str]:
        cur = await self._x("SELECT key, value FROM user_memories WHERE user_id = ? AND consented = 1", (user_id,))
        return {k: v for k, v in await cur.fetchall()}

    async def delete_user_memory(self, user_id: str, key: str) -> None:
        await self._x("DELETE FROM user_memories WHERE user_id = ? AND key = ?", (user_id, key))

    # -- knowledge cache ------------------------------------------------------------------------

    async def put_knowledge(self, service_key: str, region: str, procedure_json: str, content_hash: str,
                            ttl_s: float) -> None:
        now = self.clock()
        await self._x(
            "INSERT OR REPLACE INTO knowledge (service_key, region, procedure_json, content_hash, fetched_at,"
            " expires_at) VALUES (?, ?, ?, ?, ?, ?)", (service_key, region, procedure_json, content_hash, now, now + ttl_s))

    async def get_knowledge(self, service_key: str, region: str) -> str | None:
        cur = await self._x(
            "SELECT procedure_json FROM knowledge WHERE service_key = ? AND region = ? AND expires_at > ?",
            (service_key, region, self.clock()))
        r = await cur.fetchone()
        return r[0] if r else None

    async def delete_secrets(self, task_id: str) -> int:
        cur = await self._x("DELETE FROM secrets WHERE task_id = ?", (task_id,))
        return cur.rowcount

    # -- user profile -----------------------------------------------------------------------

    async def get_profile(self, user_id: str) -> dict[str, Any]:
        cur = await self._x("SELECT profile_json FROM user_profiles WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return json.loads(row[0]) if row else {}

    async def save_profile(self, user_id: str, profile: dict[str, Any]) -> None:
        await self._x(
            "INSERT OR REPLACE INTO user_profiles (user_id, profile_json, updated_at) VALUES (?, ?, ?)",
            (user_id, json.dumps(profile), self.clock()),
        )
