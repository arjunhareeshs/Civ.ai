"""Database connection lifecycle for the backend.

    db = await Database.open(settings.agent_db_path)   # connect + pragmas + migrations
    await db.ping()                                     # health check (/api/health)
    await db.close()                                    # checkpoint WAL, close (idempotent)

SQLite in WAL mode: one writer, many readers, crash-safe. The backend opens ONE connection at
startup (app/agent/factory.py) and closes it on shutdown (app/main.py lifespan); SqliteStore
serialises statements on it. Postgres later implements the same SqliteStore interface.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import aiosqlite

from . import migrations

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
            version = await migrations.migrate(conn)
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
