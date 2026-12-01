"""Postgres access: one asyncpg pool per process, migrations, transactions.

    db = Database(settings.database_url)
    await db.connect()            # startup (service lifespan / worker main)
    async with db.transaction() as conn:
        await conn.execute(...)
    await db.close()              # shutdown

    python -m ijoms_agent.db migrate    # apply agent/migrations/*.sql in order (needs DATABASE_URL)

DATABASE_URL must be a DIRECT or session-mode connection (Supabase: port 5432, not the 6543
transaction pooler): session locks use pg advisory locks, which a transaction pooler breaks.
The URL is a secret: never logged, never repr'd.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
import asyncpg

from .config import AGENT_ROOT, load_settings
from .logging_setup import get_logger, log_event

logger = get_logger("ijoms_agent.db")

MIGRATIONS_DIR = AGENT_ROOT / "migrations"
_MIGRATION_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
_MIGRATION_LOCK = 0x494A4F4D53  # "IJOMS": one migrator at a time across machines


async def _init_connection(conn: asyncpg.Connection) -> None:
    # jsonb <-> Python objects (dict/list) on every pooled connection.
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class DatabaseNotConnected(RuntimeError):
    pass


class Database:
    """Holds the asyncpg pool. Created unconnected, so it can be built in a sync factory
    (service.create_app) and opened later in the async startup hook."""

    def __init__(self, url: str, min_size: int = 1, max_size: int = 10,
                 command_timeout_s: float = 30.0) -> None:
        if not url:
            raise ValueError("DATABASE_URL is empty")
        self._url = url
        self._min = max(0, min_size)
        self._max = max(1, max_size, self._min)
        self._timeout = command_timeout_s
        self._pool: asyncpg.Pool | None = None

    def __repr__(self) -> str:  # never show the URL (it holds the password)
        return f"Database(connected={self._pool is not None})"

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise DatabaseNotConnected("Database.connect() has not run")
        return self._pool

    @property
    def connected(self) -> bool:
        return self._pool is not None

    async def connect(self) -> None:
        if self._pool is not None:
            return
        self._pool = await asyncpg.create_pool(
            self._url, min_size=self._min, max_size=self._max,
            command_timeout=self._timeout, init=_init_connection,
        )
        log_event(logger, "db_connected", pool_min=self._min, pool_max=self._max)

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            try:
                await asyncio.wait_for(pool.close(), timeout=10)
            except Exception as exc:  # noqa: BLE001  (shutdown must not raise)
                log_event(logger, "db_close_forced", error=type(exc).__name__)
                pool.terminate()
            log_event(logger, "db_closed")

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        async with self.pool.acquire() as conn:
            yield conn

    @asynccontextmanager
    async def transaction(self, conn: asyncpg.Connection | None = None) -> AsyncIterator[asyncpg.Connection]:
        """A transaction on a pooled connection (or a savepoint on ``conn`` when one is passed).
        Commits on normal exit, rolls back on any exception."""
        if conn is not None:
            async with conn.transaction():
                yield conn
            return
        async with self.pool.acquire() as c, c.transaction():
            yield c


# --------------------------------------------------------------------------- migrations


def migration_files(directory: Path = MIGRATIONS_DIR) -> list[tuple[str, Path]]:
    """``(version, path)`` for every NNN_name.sql file, in version order. Duplicate numbers refuse."""
    found: list[tuple[str, Path]] = []
    for p in sorted(directory.glob("*.sql")):
        if _MIGRATION_RE.match(p.name):
            found.append((p.stem, p))
    numbers = [v[:3] for v, _ in found]
    if len(numbers) != len(set(numbers)):
        raise ValueError("two migrations share a number")
    return found


async def apply_migrations(db: Database, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply every not-yet-applied migration in order, each in its own transaction, and record it in
    ``schema_migrations``. A pg advisory lock makes concurrent runs (two machines starting) safe.
    Returns the versions applied by this call."""
    applied_now: list[str] = []
    async with db.acquire() as conn:
        await conn.execute(
            "create table if not exists schema_migrations ("
            " version text primary key, applied_at timestamptz not null default now())"
        )
        await conn.execute("select pg_advisory_lock($1)", _MIGRATION_LOCK)
        try:
            done = {r["version"] for r in await conn.fetch("select version from schema_migrations")}
            for version, path in migration_files(directory):
                if version in done:
                    continue
                sql = path.read_text(encoding="utf-8")
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute("insert into schema_migrations (version) values ($1)", version)
                applied_now.append(version)
                log_event(logger, "migration_applied", version=version)
        finally:
            await conn.execute("select pg_advisory_unlock($1)", _MIGRATION_LOCK)
    return applied_now


async def _cli(argv: list[str]) -> int:
    if argv[:1] != ["migrate"]:
        print("usage: python -m ijoms_agent.db migrate", file=sys.stderr)
        return 2
    settings = load_settings()
    if not settings.database_url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    db = Database(settings.database_url, min_size=1, max_size=1)
    await db.connect()
    try:
        applied = await apply_migrations(db)
    finally:
        await db.close()
    print("applied: " + (", ".join(applied) if applied else "nothing (up to date)"))
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_cli(list(sys.argv[1:] if argv is None else argv)))


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["Database", "DatabaseNotConnected", "MIGRATIONS_DIR", "apply_migrations",
           "migration_files"]
