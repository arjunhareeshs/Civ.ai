"""Which database the tests use.

Default: a SQLite file in the test's tmp folder (fast, offline).
TEST_DATABASE_URL=postgresql://... : the SAME tests run on Postgres, each test in its own schema
(named after its tmp folder, so a simulated restart re-opens the same data). Schemas are dropped
when the test session ends (see conftest.py).
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from app.database.repositories import PostgresStore, SqliteStore

PG_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
SCHEMAS: set[str] = set()


async def open_test_store(tmp: Path, clock=None, name: str = "agent.sqlite"):
    kw = {"clock": clock} if clock else {}
    if PG_URL:
        schema = "t_" + hashlib.sha1(f"{tmp}/{name}".encode()).hexdigest()[:16]
        SCHEMAS.add(schema)
        return await PostgresStore.open(PG_URL, schema=schema, pool_max=4, **kw)
    return await SqliteStore.open(tmp / name, **kw)


async def drop_test_schemas() -> None:
    if not (PG_URL and SCHEMAS):
        return
    import asyncpg

    conn = await asyncpg.connect(PG_URL)
    try:
        for s in SCHEMAS:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{s}" CASCADE')
    finally:
        await conn.close()
    SCHEMAS.clear()
