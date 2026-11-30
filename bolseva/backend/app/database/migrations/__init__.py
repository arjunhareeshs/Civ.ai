"""Versioned schema migrations, one folder per database:

    sqlite/NNNN_<name>.sql     local file database (offline dev, tests); version in PRAGMA user_version
    postgres/NNNN_<name>.sql   Supabase / Postgres; version rows in <schema>.schema_migrations

Each file runs in ONE transaction together with its version bump, so a crash leaves the database
at the previous version, never half-migrated. Postgres migrations also take an advisory lock, so
two backend instances starting together cannot both apply the same file.
Add a change = add the next numbered file. Never edit a file that has shipped.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Literal

log = logging.getLogger("bolseva.db")

_DIR = Path(__file__).parent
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


async def migrate(db) -> int:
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
