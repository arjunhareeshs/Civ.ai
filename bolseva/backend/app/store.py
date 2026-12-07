from __future__ import annotations

# --- migrations/__init__.py ---
"""Versioned schema migrations, one folder per database:

    sqlite/NNNN_<name>.sql     local file database (offline dev, tests); version in PRAGMA user_version
    postgres/NNNN_<name>.sql   Supabase / Postgres; version rows in <schema>.schema_migrations

Each file runs in ONE transaction together with its version bump, so a crash leaves the database
at the previous version, never half-migrated. Postgres migrations also take an advisory lock, so
two backend instances starting together cannot both apply the same file.
Add a change = add the next numbered file. Never edit a file that has shipped.
"""


import logging
import re
from pathlib import Path
from typing import Literal

log = logging.getLogger("bolseva.db")

_DIR = Path(__file__).parent / "migrations"
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
Dialect = Literal["sqlite", "postgres"]
_LOCK_KEY = 7_316_402_311  # pg_advisory_xact_lock key for "bolseva migrations"


def available(dialect: Dialect) -> list[tuple[int, Path]]:
    found = sorted((int(m.group(1)), p) for p in (_DIR / dialect).glob("*.sql") if (m := _NAME.match(p.name)))
    versions = [v for v, _ in found]
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(f"{dialect} migration numbers must be 1..N without gaps, found {versions}")
    return found


def latest(dialect: Dialect = "sqlite") -> int:
    return len(available(dialect))


# -- SQLite ------------------------------------------------------------------------------------


async def current_version(db) -> int:
    async with db.execute("PRAGMA user_version") as cur:
        return (await cur.fetchone())[0]


async def _migrate(db) -> int:
    """Bring a SQLite database (aiosqlite connection) up to date. Returns the final version."""
    version = await current_version(db)
    target = latest("sqlite")
    if version > target:
        raise RuntimeError(f"database schema v{version} is newer than this code (v{target}); upgrade the app")
    for number, path in available("sqlite"):
        if number <= version:
            continue
        log.info("applying sqlite migration %s", path.name)
        try:
            await db.executescript(
                f"BEGIN;\n{path.read_text(encoding='utf-8')}\nPRAGMA user_version = {number};\nCOMMIT;")
        except Exception as e:
            if db.in_transaction:
                await db.execute("ROLLBACK")
            raise RuntimeError(f"migration {path.name} failed; the database is still at v{version}") from e
        version = number
    return version


# -- Postgres ----------------------------------------------------------------------------------


async def migrate_postgres(conn, schema: str) -> int:
    """Bring a Postgres schema (asyncpg connection) up to date. Returns the final version."""
    target = latest("postgres")
    await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    await conn.execute(f'CREATE TABLE IF NOT EXISTS "{schema}".schema_migrations ('
                       "version integer PRIMARY KEY, name text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
    version = 0
    for number, path in available("postgres"):
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _LOCK_KEY)
            done = await conn.fetchval(f'SELECT 1 FROM "{schema}".schema_migrations WHERE version = $1', number)
            if not done:
                log.info("applying postgres migration %s", path.name)
                await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
                await conn.execute(path.read_text(encoding="utf-8"))
                await conn.execute(f'INSERT INTO "{schema}".schema_migrations (version, name) VALUES ($1, $2)',
                                   number, path.name)
        version = number
    newest = await conn.fetchval(f'SELECT max(version) FROM "{schema}".schema_migrations')
    if newest and newest > target:
        raise RuntimeError(f"database schema v{newest} is newer than this code (v{target}); upgrade the app")
    return version

# --- connection.py ---
"""Database connection lifecycle for the backend.

    db = await Database.open(settings.agent_db_path)   # connect + pragmas + migrations
    await db.ping()                                     # health check (/api/health)
    await db.close()                                    # checkpoint WAL, close (idempotent)

SQLite in WAL mode: one writer, many readers, crash-safe. The backend opens ONE connection at
startup (app/agent/factory.py) and closes it on shutdown (app/main.py lifespan); SqliteStore
serialises statements on it. Postgres later implements the same SqliteStore interface.
"""


import asyncio
import logging
from pathlib import Path

import aiosqlite


log = logging.getLogger("bolseva.db")

PRAGMAS = (
    "PRAGMA journal_mode=WAL",       # readers never block the writer
    "PRAGMA synchronous=NORMAL",     # durable at checkpoints; safe with WAL
    "PRAGMA busy_timeout=5000",      # wait for another process's write lock instead of failing
    "PRAGMA foreign_keys=ON",
)


class Database:
    def __init__(self, conn: aiosqlite.Connection, path: str, schema_version: int):
        self.conn = conn
        self.path = path
        self.schema_version = schema_version
        self._closed = False

    @classmethod
    async def open(cls, path: Path | str) -> "Database":
        path = str(path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        pending = aiosqlite.connect(path, isolation_level=None)  # autocommit; explicit BEGIN
        # A forgotten close() must not keep the whole process alive at exit.
        pending._thread.daemon = True
        conn = await pending
        try:
            for p in PRAGMAS:
                await conn.execute(p)
            version = await _migrate(conn)
        except BaseException:
            await conn.close()
            raise
        log.info("database ready: %s (schema v%d)", path, version)
        return cls(conn, path, version)

    @property
    def closed(self) -> bool:
        return self._closed

    async def ping(self, timeout_s: float = 2.0) -> bool:
        if self._closed:
            return False
        try:
            async with asyncio.timeout(timeout_s):
                async with self.conn.execute("SELECT 1") as cur:
                    return (await cur.fetchone())[0] == 1
        except Exception:  # noqa: BLE001 - a health check reports, it does not raise
            return False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.conn.execute("PRAGMA optimize")
            await self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # fold the WAL back into the file
        except Exception:  # noqa: BLE001 - closing must still happen
            log.warning("database checkpoint on close failed", exc_info=True)
        await self.conn.close()

# --- repositories/store.py ---
"""SqliteStore: every read/write the agent does. One class so a Postgres store can replace it.

Writes that must be atomic across processes (leases, job claims) use BEGIN IMMEDIATE.
"""


import asyncio
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from .agent.state import Event, TaskState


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

# --- repositories/postgres.py ---
"""PostgresStore: the same interface as SqliteStore, on Postgres / Supabase (asyncpg pool).

- One pool per backend process; every call borrows a connection, so requests run in parallel.
- Times are `timestamptz` in the database (readable in the Supabase table editor) and epoch
  seconds in Python (the interface the agent uses); conversion happens in SQL.
- Atomic multi-row work (leases, job claims, folder moves) runs in transactions; job claiming
  uses FOR UPDATE SKIP LOCKED, so several backend instances can share one queue.
- Tables live in their own schema (default "bolseva"), with row-level security on (see the
  migration); Supabase's public REST API cannot read them.
"""


import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

import asyncpg

from .agent.state import Event, TaskState

log = logging.getLogger("bolseva.db")


def _ts(col: str, alias: str | None = None) -> str:
    return f"extract(epoch from {col})::float8 AS {alias or col.split('.')[-1]}"


def _v(x) -> str:
    return str(getattr(x, "value", x))


def _count(status: str) -> int:
    """'UPDATE 3' / 'INSERT 0 1' -> 3 / 1."""
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (ValueError, AttributeError):
        return 0


_SESSION_SELECT = ("session_id, user_id, channel, lang, active_task_id, summary, "
                   f"{_ts('started_at')}, {_ts('ended_at')}, status, artifacts_dir, {_ts('last_activity_at')}, "
                   "voice_room")
_ART_SELECT = ", ".join(
    "meta::text AS meta_json" if c == "meta_json" else
    _ts(c) if c in ("created_at", "expires_at") else c for c in ART_COLS)
_CONV_SELECT = ("session_id, user_id, channel, lang, status, summary, active_task_id, artifacts_dir, "
                f"{_ts('started_at')}, {_ts('ended_at')}, {_ts('last_activity_at')}, "
                "message_count::int AS message_count, artifact_count::int AS artifact_count")
_TIME_FIELDS = {"ended_at", "last_activity_at"}


class _Connection(asyncpg.Connection):
    """Keep the schema search_path across pool checkouts.

    asyncpg resets a connection on release with RESET ALL, which would drop the search_path set
    once per connection in `init`; setting it again on every checkout would cost a round trip
    per query. Everything else in the standard reset is kept."""

    def get_reset_query(self) -> str:
        return "\n".join(q for q in super().get_reset_query().splitlines() if q.strip().upper() != "RESET ALL;")


class PostgresDatabase:
    """Pool lifecycle: open (connect + migrate), ping, close. Mirrors connection.Database."""

    def __init__(self, pool: asyncpg.Pool, schema: str, schema_version: int):
        self.pool = pool
        self.schema = schema
        self.schema_version = schema_version
        self._closed = False

    @classmethod
    async def open(cls, dsn: str, *, schema: str = "bolseva", pool_max: int = 10) -> "PostgresDatabase":
        if not schema.replace("_", "").isalnum():
            raise ValueError("schema name must be letters, digits and _")

        async def init(conn: asyncpg.Connection) -> None:
            await conn.execute(f'SET search_path TO "{schema}", public')

        pool = await asyncpg.create_pool(
            dsn, min_size=1, max_size=pool_max, init=init, command_timeout=30, connection_class=_Connection,
            # Supabase's pooler (Supavisor) does not keep prepared statements across clients.
            statement_cache_size=0, server_settings={"application_name": "bolseva-backend"})
        try:
            async with pool.acquire() as conn:
                version = await migrations.migrate_postgres(conn, schema)
        except BaseException:
            await pool.close()
            raise
        log.info("postgres ready: schema %s v%d (pool max %d)", schema, version, pool_max)
        return cls(pool, schema, version)

    @property
    def closed(self) -> bool:
        return self._closed

    async def ping(self, timeout_s: float = 3.0) -> bool:
        if self._closed:
            return False
        try:
            async with asyncio.timeout(timeout_s):
                return await self.pool.fetchval("SELECT 1") == 1
        except Exception:  # noqa: BLE001 - a health check reports, it does not raise
            return False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            async with asyncio.timeout(10):
                await self.pool.close()
        except TimeoutError:
            self.pool.terminate()


class PostgresStore:
    dialect = "postgres"

    def __init__(self, database: PostgresDatabase, clock: Callable[[], float] = time.time):
        self.database = database
        self.pool = database.pool
        self.clock = clock

    @classmethod
    async def open(cls, dsn: str, clock: Callable[[], float] = time.time, *, schema: str = "bolseva",
                   pool_max: int = 10) -> "PostgresStore":
        return cls(await PostgresDatabase.open(dsn, schema=schema, pool_max=pool_max), clock)

    async def close(self) -> None:
        await self.database.close()

    async def ping(self) -> bool:
        return await self.database.ping()

    # -- users -----------------------------------------------------------------

    async def ensure_user(self, user_id: str, lang: str | None = None, display_name: str | None = None,
                          conn=None) -> None:
        await (conn or self.pool).execute(
            "INSERT INTO users (user_id, preferred_lang, display_name, created_at, last_seen_at)"
            " VALUES ($1, COALESCE($2, 'en'), $3, to_timestamp($4), to_timestamp($4))"
            " ON CONFLICT (user_id) DO UPDATE SET last_seen_at = EXCLUDED.last_seen_at,"
            " preferred_lang = COALESCE($2, users.preferred_lang), display_name = COALESCE($3, users.display_name)",
            user_id, lang, display_name, self.clock())

    async def get_user(self, user_id: str) -> dict | None:
        r = await self.pool.fetchrow(
            f"SELECT user_id, display_name, preferred_lang, {_ts('created_at')}, {_ts('last_seen_at')}"
            " FROM users WHERE user_id = $1", user_id)
        return dict(r) if r else None

    # -- tasks -----------------------------------------------------------------

    async def create_task(self, task: TaskState) -> None:
        async with self.pool.acquire() as c, c.transaction():
            await self.ensure_user(task.user_id, conn=c)
            await c.execute(
                "INSERT INTO tasks (task_id, user_id, status, stage, state, created_at, updated_at)"
                " VALUES ($1, $2, $3, $4, $5::jsonb, to_timestamp($6), to_timestamp($6))",
                task.task_id, task.user_id, _v(task.status), _v(task.stage), task.model_dump_json(), self.clock())

    async def get_task(self, task_id: str) -> TaskState | None:
        s = await self.pool.fetchval("SELECT state::text FROM tasks WHERE task_id = $1", task_id)
        return TaskState.model_validate_json(s) if s else None

    async def list_tasks(self, user_id: str) -> list[TaskState]:
        rows = await self.pool.fetch(
            "SELECT state::text AS s FROM tasks WHERE user_id = $1 ORDER BY updated_at DESC", user_id)
        return [TaskState.model_validate_json(r["s"]) for r in rows]

    async def save_task(self, task: TaskState, processed_event_id: str | None = None) -> None:
        async with self.pool.acquire() as c, c.transaction():
            await c.execute(
                "UPDATE tasks SET status = $1, stage = $2, state = $3::jsonb, version = version + 1,"
                " updated_at = to_timestamp($4) WHERE task_id = $5",
                _v(task.status), _v(task.stage), task.model_dump_json(), self.clock(), task.task_id)
            if processed_event_id:
                await c.execute("UPDATE task_events SET processed = true WHERE event_id = $1", processed_event_id)

    async def acquire_lease(self, task_id: str, owner: str, ttl_s: float) -> bool:
        now = self.clock()
        st = await self.pool.execute(
            "UPDATE tasks SET lease_owner = $1, lease_until = to_timestamp($2) WHERE task_id = $3"
            " AND (lease_owner IS NULL OR lease_until < to_timestamp($4) OR lease_owner = $1)",
            owner, now + ttl_s, task_id, now)
        return _count(st) == 1

    async def release_lease(self, task_id: str, owner: str) -> None:
        await self.pool.execute(
            "UPDATE tasks SET lease_owner = NULL, lease_until = NULL WHERE task_id = $1 AND lease_owner = $2",
            task_id, owner)

    # -- event log -----------------------------------------------------------------

    async def event_status(self, event_id: str) -> bool | None:
        r = await self.pool.fetchrow("SELECT processed FROM task_events WHERE event_id = $1", event_id)
        return None if r is None else bool(r["processed"])

    async def append_event(self, event: Event, processed: bool = False) -> bool:
        st = await self.pool.execute(
            "INSERT INTO task_events (event_id, task_id, kind, payload, created_at, processed)"
            " VALUES ($1, $2, $3, $4::jsonb, to_timestamp($5), $6) ON CONFLICT (event_id) DO NOTHING",
            event.event_id, event.task_id, event.kind, event.model_dump_json(), self.clock(), processed)
        return _count(st) == 1

    async def get_event(self, event_id: str) -> Event | None:
        s = await self.pool.fetchval("SELECT payload::text FROM task_events WHERE event_id = $1", event_id)
        return Event.model_validate_json(s) if s else None

    async def audit(self, task_id: str, kind: str, data: dict[str, Any]) -> None:
        await self.pool.execute(
            "INSERT INTO task_events (event_id, task_id, kind, payload, created_at, processed)"
            " VALUES ($1, $2, $3, $4::jsonb, to_timestamp($5), true)",
            f"audit:{uuid.uuid4().hex}", task_id, f"audit.{kind}", json.dumps(data, default=str), self.clock())

    async def events(self, task_id: str, kind_prefix: str = "") -> list[tuple[str, dict]]:
        rows = await self.pool.fetch(
            "SELECT kind, payload::text AS p FROM task_events WHERE task_id = $1 AND kind LIKE $2 ORDER BY seq",
            task_id, kind_prefix + "%")
        return [(r["kind"], json.loads(r["p"])) for r in rows]

    async def unprocessed_events(self, older_than_s: float) -> list[Event]:
        now = self.clock()
        rows = await self.pool.fetch(
            "SELECT e.payload::text AS p FROM task_events e JOIN tasks t ON t.task_id = e.task_id"
            " WHERE NOT e.processed AND e.created_at <= to_timestamp($1)"
            " AND (t.lease_owner IS NULL OR t.lease_until < to_timestamp($2)) ORDER BY e.seq",
            now - older_than_s, now)
        return [Event.model_validate_json(r["p"]) for r in rows]

    # -- action ledger (idempotency) ---------------------------------------------------

    async def ledger_get(self, key: str) -> LedgerEntry | None:
        r = await self.pool.fetchrow("SELECT status, result::text AS r FROM action_ledger WHERE idem_key = $1", key)
        if r is None:
            return None
        return LedgerEntry(key, r["status"], json.loads(r["r"]) if r["r"] else None)

    async def ledger_start(self, key: str, task_id: str, action: dict[str, Any]) -> None:
        await self.pool.execute(
            "INSERT INTO action_ledger (idem_key, task_id, status, action, created_at, updated_at)"
            " VALUES ($1, $2, 'started', $3::jsonb, to_timestamp($4), to_timestamp($4))"
            " ON CONFLICT (idem_key) DO UPDATE SET task_id = EXCLUDED.task_id, status = 'started',"
            " action = EXCLUDED.action, result = NULL, created_at = EXCLUDED.created_at,"
            " updated_at = EXCLUDED.updated_at",
            key, task_id, json.dumps(action, default=str), self.clock())

    async def ledger_finish(self, key: str, result: dict[str, Any]) -> None:
        await self.pool.execute(
            "UPDATE action_ledger SET status = 'done', result = $1::jsonb, updated_at = to_timestamp($2)"
            " WHERE idem_key = $3", json.dumps(result, default=str), self.clock(), key)

    # -- scheduled jobs ------------------------------------------------------------------

    _JOB_SELECT = (f"id, task_id, {_ts('run_at')}, reason, payload::text AS payload, status, attempts")

    async def schedule_job(self, task_id: str, run_at: float, reason: str, payload: dict | None = None) -> str:
        job_id = uuid.uuid4().hex
        await self.pool.execute(
            "INSERT INTO scheduled_jobs (id, task_id, run_at, reason, payload, status)"
            " VALUES ($1, $2, to_timestamp($3), $4, $5::jsonb, 'pending')",
            job_id, task_id, run_at, reason, json.dumps(payload or {}))
        return job_id

    async def claim_due_jobs(self, lease_s: float, limit: int = 10) -> list[Job]:
        """Atomically claim due jobs; SKIP LOCKED lets several workers share the queue."""
        now = self.clock()
        rows = await self.pool.fetch(
            "WITH due AS (SELECT id FROM scheduled_jobs WHERE (status = 'pending' AND run_at <= to_timestamp($1))"
            " OR (status = 'running' AND lease_until < to_timestamp($1)) ORDER BY run_at LIMIT $3"
            " FOR UPDATE SKIP LOCKED)"
            " UPDATE scheduled_jobs j SET status = 'running', lease_until = to_timestamp($2),"
            " attempts = j.attempts + 1 FROM due WHERE j.id = due.id"
            f" RETURNING j.id, j.task_id, {_ts('j.run_at', 'run_at')}, j.reason, j.payload::text AS payload,"
            " j.attempts", now, now + lease_s, limit)
        rows = sorted(rows, key=lambda r: r["run_at"])
        return [Job(r["id"], r["task_id"], r["run_at"], r["reason"], json.loads(r["payload"]), "running",
                    r["attempts"]) for r in rows]

    async def finish_job(self, job_id: str, status: str = "done", error: str | None = None) -> None:
        await self.pool.execute(
            "UPDATE scheduled_jobs SET status = $1, lease_until = NULL, last_error = $2 WHERE id = $3",
            status, error, job_id)

    async def retry_job(self, job_id: str, run_at: float, error: str) -> None:
        await self.pool.execute(
            "UPDATE scheduled_jobs SET status = 'pending', run_at = to_timestamp($1), lease_until = NULL,"
            " last_error = $2 WHERE id = $3", run_at, error, job_id)

    async def cancel_jobs(self, task_id: str, reason: str | None = None) -> None:
        if reason:
            await self.pool.execute("UPDATE scheduled_jobs SET status = 'cancelled' WHERE task_id = $1"
                                    " AND status = 'pending' AND reason = $2", task_id, reason)
        else:
            await self.pool.execute("UPDATE scheduled_jobs SET status = 'cancelled' WHERE task_id = $1"
                                    " AND status = 'pending'", task_id)

    async def jobs(self, task_id: str) -> list[Job]:
        rows = await self.pool.fetch(
            f"SELECT {self._JOB_SELECT} FROM scheduled_jobs WHERE task_id = $1 ORDER BY run_at", task_id)
        return [Job(r["id"], r["task_id"], r["run_at"], r["reason"], json.loads(r["payload"]), r["status"],
                    r["attempts"]) for r in rows]

    # -- secrets (vault backend) ------------------------------------------------------------

    async def put_secret(self, ref: str, task_id: str, kind: str, ciphertext: bytes) -> None:
        await self.pool.execute(
            "INSERT INTO secrets (ref, task_id, kind, ciphertext, created_at) VALUES ($1, $2, $3, $4, to_timestamp($5))"
            " ON CONFLICT (ref) DO UPDATE SET task_id = EXCLUDED.task_id, kind = EXCLUDED.kind,"
            " ciphertext = EXCLUDED.ciphertext, created_at = EXCLUDED.created_at",
            ref, task_id, kind, ciphertext, self.clock())

    async def get_secret(self, ref: str) -> bytes | None:
        v = await self.pool.fetchval("SELECT ciphertext FROM secrets WHERE ref = $1", ref)
        return bytes(v) if v is not None else None

    async def count_secrets(self, task_id: str, kind: str) -> int:
        return await self.pool.fetchval("SELECT count(*) FROM secrets WHERE task_id = $1 AND kind = $2", task_id, kind)

    async def delete_secrets(self, task_id: str) -> int:
        return _count(await self.pool.execute("DELETE FROM secrets WHERE task_id = $1", task_id))

    # -- sessions ---------------------------------------------------------------------------

    async def create_session(self, session_id: str, user_id: str, channel: str, lang: str,
                             artifacts_dir: str | None = None) -> None:
        async with self.pool.acquire() as c, c.transaction():
            await self.ensure_user(user_id, lang, conn=c)
            await c.execute(
                "INSERT INTO sessions (session_id, user_id, channel, lang, started_at, status, artifacts_dir,"
                " last_activity_at) VALUES ($1, $2, $3, $4, to_timestamp($5), 'active', $6, to_timestamp($5))",
                session_id, user_id, channel, lang, self.clock(), artifacts_dir)

    async def get_session(self, session_id: str) -> dict | None:
        r = await self.pool.fetchrow(f"SELECT {_SESSION_SELECT} FROM sessions WHERE session_id = $1", session_id)
        return dict(r) if r else None

    async def update_session(self, session_id: str, **fields) -> None:
        allowed = {"active_task_id", "summary", "ended_at", "lang", "status", "artifacts_dir", "last_activity_at",
                   "voice_room"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        sets = ", ".join(f"{k} = to_timestamp(${i})" if k in _TIME_FIELDS else f"{k} = ${i}"
                         for i, k in enumerate(keys, 1))
        await self.pool.execute(f"UPDATE sessions SET {sets} WHERE session_id = ${len(keys) + 1}",
                                *[fields[k] for k in keys], session_id)

    async def last_session(self, user_id: str, exclude: str | None = None) -> dict | None:
        sid = await self.pool.fetchval(
            "SELECT session_id FROM sessions WHERE user_id = $1 AND session_id <> $2"
            " ORDER BY started_at DESC LIMIT 1", user_id, exclude or "")
        return await self.get_session(sid) if sid else None

    async def idle_sessions(self, idle_before: float, limit: int = 50) -> list[str]:
        rows = await self.pool.fetch(
            "SELECT session_id FROM sessions WHERE status = 'active' AND last_activity_at < to_timestamp($1)"
            " ORDER BY last_activity_at LIMIT $2", idle_before, limit)
        return [r["session_id"] for r in rows]

    async def conversations(self, user_id: str, limit: int = 50) -> list[dict]:
        rows = await self.pool.fetch(
            f"SELECT {_CONV_SELECT} FROM conversations WHERE user_id = $1 ORDER BY started_at DESC LIMIT $2",
            user_id, limit)
        return [dict(r) for r in rows]

    async def conversation(self, session_id: str) -> dict | None:
        r = await self.pool.fetchrow(f"SELECT {_CONV_SELECT} FROM conversations WHERE session_id = $1", session_id)
        return dict(r) if r else None

    # -- conversation -----------------------------------------------------------------------

    async def add_message(self, message_id: str, session_id: str | None, task_id: str | None, role: str,
                          text_en: str, text_original: str | None, lang: str, kind: str,
                          meta: dict[str, Any] | None = None) -> None:
        now = self.clock()
        async with self.pool.acquire() as c, c.transaction():
            await c.execute(
                "INSERT INTO messages (message_id, session_id, task_id, role, text_en, text_original, lang, kind,"
                " meta, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, to_timestamp($10))"
                " ON CONFLICT (message_id) DO NOTHING",
                message_id, session_id, task_id, role, text_en, text_original, lang, kind,
                json.dumps(meta or {}, default=str), now)
            if session_id:
                await c.execute("UPDATE sessions SET last_activity_at = to_timestamp($1) WHERE session_id = $2",
                                now, session_id)

    async def messages(self, *, session_id: str | None = None, task_id: str | None = None,
                       limit: int = 200) -> list[dict]:
        col, val = ("session_id", session_id) if session_id else ("task_id", task_id)
        rows = await self.pool.fetch(
            "SELECT message_id, session_id, task_id, role, text_en, text_original, lang, kind, meta::text AS meta,"
            f" {_ts('created_at')} FROM messages WHERE {col} = $1 ORDER BY seq DESC LIMIT $2", val, limit)
        out = []
        for r in reversed(rows):
            d = dict(r)
            d["meta"] = json.loads(d["meta"] or "{}")
            out.append(d)
        return out

    # -- artifacts ---------------------------------------------------------------------------

    async def add_artifact(self, row: dict) -> None:
        row = {"source": "agent", "file_name": None, **row}
        async with self.pool.acquire() as c, c.transaction():
            await self.ensure_user(row["user_id"], conn=c)
            await c.execute(
                "INSERT INTO artifacts (artifact_id, user_id, session_id, task_id, source, kind, title, file_name,"
                " mime, path, sha256, size, encrypted, meta, created_at, expires_at) VALUES ($1, $2, $3, $4, $5,"
                " $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb, to_timestamp($15), to_timestamp($16))",
                row["artifact_id"], row["user_id"], row["session_id"], row["task_id"], row["source"], row["kind"],
                row["title"], row["file_name"], row["mime"], row["path"], row["sha256"], row["size"],
                bool(row["encrypted"]), row["meta_json"], row["created_at"], row["expires_at"])

    async def get_artifact(self, artifact_id: str) -> dict | None:
        r = await self.pool.fetchrow(f"SELECT {_ART_SELECT} FROM artifacts WHERE artifact_id = $1", artifact_id)
        return dict(r) if r else None

    async def list_artifacts(self, *, task_id: str | None = None, session_id: str | None = None,
                             kind: str | None = None, user_id: str | None = None,
                             source: str | None = None) -> list[dict]:
        where, args = [], []
        for col, val in (("task_id", task_id), ("session_id", session_id), ("kind", kind), ("user_id", user_id),
                         ("source", source)):
            if val:
                args.append(val)
                where.append(f"{col} = ${len(args)}")
        sql = f"SELECT {_ART_SELECT} FROM artifacts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [dict(r) for r in await self.pool.fetch(sql + " ORDER BY created_at", *args)]

    async def expired_artifacts(self) -> list[dict]:
        rows = await self.pool.fetch(
            f"SELECT {_ART_SELECT} FROM artifacts WHERE expires_at IS NOT NULL AND expires_at < to_timestamp($1)",
            self.clock())
        return [dict(r) for r in rows]

    async def delete_artifact(self, artifact_id: str) -> None:
        await self.pool.execute("DELETE FROM artifacts WHERE artifact_id = $1", artifact_id)

    async def complete_session_folder(self, session_id: str, old_prefix: str, new_prefix: str) -> None:
        old, new = old_prefix.rstrip("/") + "/", new_prefix.rstrip("/") + "/"
        async with self.pool.acquire() as c, c.transaction():
            await c.execute("UPDATE artifacts SET path = $1 || substr(path, $2) WHERE substr(path, 1, $3) = $4",
                            new, len(old) + 1, len(old), old)
            await c.execute("UPDATE sessions SET artifacts_dir = $1, status = 'completed' WHERE session_id = $2",
                            new_prefix.rstrip("/"), session_id)

    # -- user memory --------------------------------------------------------------------------

    async def set_user_memory(self, user_id: str, key: str, value: str, source: str, consented: bool) -> None:
        async with self.pool.acquire() as c, c.transaction():
            await self.ensure_user(user_id, conn=c)
            await c.execute(
                "INSERT INTO user_memories (user_id, key, value, source, consented, updated_at)"
                " VALUES ($1, $2, $3, $4, $5, to_timestamp($6)) ON CONFLICT (user_id, key) DO UPDATE SET"
                " value = EXCLUDED.value, source = EXCLUDED.source, consented = EXCLUDED.consented,"
                " updated_at = EXCLUDED.updated_at", user_id, key, value, source, consented, self.clock())

    async def user_memories(self, user_id: str) -> dict[str, str]:
        rows = await self.pool.fetch("SELECT key, value FROM user_memories WHERE user_id = $1 AND consented",
                                     user_id)
        return {r["key"]: r["value"] for r in rows}

    async def delete_user_memory(self, user_id: str, key: str) -> None:
        await self.pool.execute("DELETE FROM user_memories WHERE user_id = $1 AND key = $2", user_id, key)

    # -- knowledge cache ------------------------------------------------------------------------

    async def put_knowledge(self, service_key: str, region: str, procedure_json: str, content_hash: str,
                            ttl_s: float) -> None:
        now = self.clock()
        await self.pool.execute(
            "INSERT INTO knowledge (service_key, region, procedure, content_hash, fetched_at, expires_at)"
            " VALUES ($1, $2, $3::jsonb, $4, to_timestamp($5), to_timestamp($6)) ON CONFLICT (service_key, region)"
            " DO UPDATE SET procedure = EXCLUDED.procedure, content_hash = EXCLUDED.content_hash,"
            " fetched_at = EXCLUDED.fetched_at, expires_at = EXCLUDED.expires_at",
            service_key, region, procedure_json, content_hash, now, now + ttl_s)

    async def get_knowledge(self, service_key: str, region: str) -> str | None:
        return await self.pool.fetchval(
            "SELECT procedure::text FROM knowledge WHERE service_key = $1 AND region = $2"
            " AND expires_at > to_timestamp($3)", service_key, region, self.clock())

    # -- user profile -----------------------------------------------------------------------

    async def get_profile(self, user_id: str) -> dict[str, Any]:
        s = await self.pool.fetchval("SELECT profile::text FROM users WHERE user_id = $1", user_id)
        return json.loads(s) if s else {}

    async def save_profile(self, user_id: str, profile: dict[str, Any]) -> None:
        async with self.pool.acquire() as c, c.transaction():
            await self.ensure_user(user_id, conn=c)
            await c.execute("UPDATE users SET profile = $1::jsonb WHERE user_id = $2", json.dumps(profile), user_id)

# --- __init__.py ---
class migrations:
    _DIR = Path(__file__).parent / "migrations"
    migrate = staticmethod(_migrate)
    latest = staticmethod(latest)


async def open_store(database_url: str | None = None, sqlite_path: Path | str = ":memory:",
                     clock: Callable[[], float] = time.time):
    if database_url:
        return await PostgresStore.open(database_url, clock=clock)
    return await SqliteStore.open(sqlite_path, clock=clock)

