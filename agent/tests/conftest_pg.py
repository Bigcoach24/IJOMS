"""Shared fixtures for the repository/worker contract tests: run each test on the InMemory repos AND
on a real Postgres (when TEST_DATABASE_URL is set).

Import into a test module with ``from tests.conftest_pg import *  # noqa: F403``.

    docker run -d --name ijoms-pg-test -e POSTGRES_PASSWORD=test -p 55432:5432 postgres:17
    $env:TEST_DATABASE_URL="postgresql://postgres:test@localhost:55432/postgres"
    python -m pytest -m postgres

Every Postgres test starts from empty Phase 2/3 tables (migrations 001 + 002 applied once, tracked in
schema_migrations). Postgres tests are marked ``postgres`` and skipped when TEST_DATABASE_URL is unset.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from ijoms_agent.config import Settings
from ijoms_agent.db import Database, apply_migrations
from ijoms_agent.repos import Repos, memory_repos, postgres_repos

PG_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
TABLES = ("customers", "sessions", "orders", "jobs", "planned_reminders", "channel_events", "message_log")

requires_pg = pytest.mark.skipif(not PG_URL, reason="TEST_DATABASE_URL not set")
BACKENDS = [
    pytest.param("memory", id="memory"),
    pytest.param("postgres", id="postgres", marks=[pytest.mark.postgres, requires_pg]),
]


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 11, 1, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


SETTINGS = Settings(worker_max_attempts=3, worker_backoff_base_s=10, worker_backoff_max_s=60,
                    session_ttl_s=600)


async def new_pg(url: str = PG_URL) -> Database:
    db = Database(url, min_size=1, max_size=8)
    await db.connect()
    return db


async def reset_pg(db: Database) -> None:
    await apply_migrations(db)
    async with db.acquire() as conn:
        await conn.execute(f"truncate {', '.join(TABLES)} restart identity")


@dataclass
class Backend:
    kind: str
    clock: FakeClock
    repos: Repos
    db: Database | None
    make: Callable[..., Repos]  # make(db=None) -> new Repos on the same storage (pg) / same clock


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(params=BACKENDS)
async def backend(request: pytest.FixtureRequest) -> AsyncIterator[Backend]:
    clock = FakeClock()
    if request.param == "memory":
        repos = memory_repos(SETTINGS, clock)
        yield Backend("memory", clock, repos, None, lambda db=None: repos)
        return
    db = await new_pg()
    try:
        await reset_pg(db)
        yield Backend("postgres", clock, postgres_repos(db, SETTINGS, clock), db,
                      lambda db=db: postgres_repos(db, SETTINGS, clock))
    finally:
        await db.close()


__all__ = ["BACKENDS", "PG_URL", "SETTINGS", "Backend", "FakeClock", "anyio_backend", "backend",
           "new_pg", "requires_pg", "reset_pg"]
