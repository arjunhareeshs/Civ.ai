from .postgres import PostgresStore
from .store import Job, LedgerEntry, SqliteStore

Store = SqliteStore | PostgresStore


async def open_store(settings, clock=None) -> Store:
    """Postgres (Supabase) when DATABASE_URL is set, otherwise the local SQLite file."""
    kw = {"clock": clock} if clock else {}
    if dsn := settings.database_dsn():
        return await PostgresStore.open(dsn, schema=settings.database_schema, pool_max=settings.database_pool_max, **kw)
    return await SqliteStore.open(settings.agent_db_path, **kw)


__all__ = ["Job", "LedgerEntry", "PostgresStore", "SqliteStore", "Store", "open_store"]
