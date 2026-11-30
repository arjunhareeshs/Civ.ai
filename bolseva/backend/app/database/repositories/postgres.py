"""PostgresStore: the same interface as SqliteStore, on Postgres / Supabase (asyncpg pool).

- One pool per backend process; every call borrows a connection, so requests run in parallel.
- Times are `timestamptz` in the database (readable in the Supabase table editor) and epoch
  seconds in Python (the interface the agent uses); conversion happens in SQL.
- Atomic multi-row work (leases, job claims, folder moves) runs in transactions; job claiming
  uses FOR UPDATE SKIP LOCKED, so several backend instances can share one queue.
- Tables live in their own schema (default "bolseva"), with row-level security on (see the
  migration); Supabase's public REST API cannot read them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

import asyncpg

from ...agent.state import Event, TaskState
from .. import migrations
from .store import ART_COLS, Job, LedgerEntry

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
