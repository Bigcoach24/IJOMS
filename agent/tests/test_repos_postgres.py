"""Postgres-only tests: migrations, RLS, cross-process behaviour (two pools = two machines),
restart survival and STORE selection in the service. Skipped unless TEST_DATABASE_URL is set."""

from __future__ import annotations

import anyio
import pytest

from ijoms_agent.config import Settings
from ijoms_agent.db import Database, apply_migrations, migration_files
from ijoms_agent.models import SessionState
from ijoms_agent.repos import (
    ALL_BUSINESSES,
    Order,
    PostgresSessionStore,
    postgres_repos,
    session_store_from_settings,
)
from tests.conftest_pg import *  # noqa: F403
from tests.conftest_pg import PG_URL, SETTINGS, TABLES, FakeClock, new_pg, requires_pg, reset_pg

pytestmark = [pytest.mark.anyio, pytest.mark.postgres, requires_pg]

A, B = "biz-a", "biz-b"
SID = "session_abcdefghij01"


@pytest.fixture
async def db():  # type: ignore[no-untyped-def]
    d = await new_pg()
    try:
        await reset_pg(d)
        yield d
    finally:
        await d.close()


async def test_migrations_are_tracked_idempotent_and_rls_on(db: Database) -> None:
    assert await apply_migrations(db) == []  # already applied by the fixture
    async with db.acquire() as conn:
        versions = [r["version"] for r in await conn.fetch("select version from schema_migrations order by 1")]
        assert versions == [v for v, _ in migration_files()]
        assert versions[:2] == ["001_multi_business", "002_channels_payments"]
        for path in (p for _, p in migration_files()):  # re-running the raw SQL is harmless too
            await conn.execute(path.read_text(encoding="utf-8"))
        rls = dict(await conn.fetch(
            "select relname, relrowsecurity from pg_class where relname = any($1::text[])", list(TABLES)))
        assert rls == {t: True for t in TABLES}
        cols = {r["column_name"] for r in await conn.fetch(
            "select column_name from information_schema.columns where table_name='message_log'")}
        assert not cols & {"text", "body", "message", "content"}
        policies = await conn.fetchval(
            "select count(*) from pg_policies where tablename = any($1::text[])", list(TABLES))
        assert policies == 0


async def test_database_repr_hides_the_url() -> None:
    d = Database("postgresql://user:hunter2@localhost:1/db")
    assert "hunter2" not in repr(d) and "localhost" not in repr(d)
    assert "hunter2" not in repr(Settings(database_url="postgresql://user:hunter2@h/db"))


async def test_two_machines_never_run_a_job_twice(db: Database) -> None:
    """Two pools (as two worker machines) claim concurrently with SKIP LOCKED."""
    other = await new_pg()
    try:
        clock = FakeClock()
        jobs1 = postgres_repos(db, SETTINGS, clock).jobs
        jobs2 = postgres_repos(other, SETTINGS, clock).jobs
        for i in range(60):
            await jobs1.enqueue(A if i % 3 else B, "inbound_message", {"i": i})
        runs: dict[int, int] = {}

        async def worker(repo, name: str) -> None:  # type: ignore[no-untyped-def]
            while batch := await repo.claim(ALL_BUSINESSES, name, limit=4):
                for job in batch:
                    runs[job.id] = runs.get(job.id, 0) + 1
                    await anyio.sleep(0)
                    assert await repo.complete(job.business_id, job.id, job.claim_token)

        async with anyio.create_task_group() as tg:
            for n in range(3):
                tg.start_soon(worker, jobs1, f"m1-{n}")
                tg.start_soon(worker, jobs2, f"m2-{n}")
        assert sorted(runs) == list(range(1, 61)) and set(runs.values()) == {1}
    finally:
        await other.close()


async def test_session_lock_spans_machines(db: Database) -> None:
    other = await new_pg()
    try:
        s1, s2 = PostgresSessionStore(db), PostgresSessionStore(other)
        events: list[str] = []

        async def turn(store: PostgresSessionStore, name: str, hold: float) -> None:
            async with store.lock(A, SID):
                events.append(name + "+")
                await anyio.sleep(hold)
                events.append(name + "-")

        async with anyio.create_task_group() as tg:
            tg.start_soon(turn, s1, "m1", 0.3)
            await anyio.sleep(0.1)
            tg.start_soon(turn, s2, "m2", 0.0)
        assert events == ["m1+", "m1-", "m2+", "m2-"]
        # B's lock on the same session id is independent
        async with s1.lock(A, SID):
            with anyio.fail_after(2):
                async with s2.lock(B, SID):
                    pass
        # the lock is released even when the turn fails
        with pytest.raises(RuntimeError):
            async with s1.lock(A, SID):
                raise RuntimeError("boom")
        with anyio.fail_after(2):
            async with s2.lock(A, SID):
                pass
    finally:
        await other.close()


async def test_restart_survival_sessions_orders_pending_jobs(db: Database) -> None:
    clock = FakeClock()
    r = postgres_repos(db, SETTINGS, clock)
    st = SessionState(business_id=A, session_id=SID, turn_count=2)
    st.add_turn("user", "I have oily skin")
    await r.sessions.save(st)
    await r.orders.create(A, Order(business_id=A, order_id="ORD-9", status="pending_payment", mode="test",
                                   subtotal_ngn=5000, total_ngn=6500, delivery_fee_ngn=1500))
    pending = (await r.jobs.enqueue(A, "send_reminder", {"r": 1}, dedupe_key="k1")).job_id
    [running] = await r.jobs.claim(A, "dying-worker", lease_s=30)  # claimed, then the machine dies
    await db.close()

    fresh = await new_pg()  # "restart": a brand-new pool
    try:
        r2 = postgres_repos(fresh, SETTINGS, clock)
        got = await r2.sessions.get(A, SID)
        assert got is not None and got.turns[0].text == "I have oily skin" and got.turn_count == 2
        assert (await r2.orders.get(A, "ORD-9")).total_ngn == 6500  # type: ignore[union-attr]
        assert not (await r2.jobs.enqueue(A, "send_reminder", {}, dedupe_key="k1")).created
        assert await r2.jobs.claim(A, "new-worker") == []  # still leased by the dead worker
        clock.advance(seconds=31)
        [again] = await r2.jobs.claim(A, "new-worker")
        assert again.id == pending == running.id and again.attempts == 2
        assert await r2.jobs.complete(A, again.id, again.claim_token)  # type: ignore[arg-type]
    finally:
        await fresh.close()


async def test_service_uses_postgres_store_and_survives_restart(db: Database) -> None:
    import httpx

    from ijoms_agent.service import create_app
    from tests.test_service_api import DEMO_DIR, FakeEngine

    settings = Settings(store="postgres", database_url=PG_URL, data_dir=DEMO_DIR)
    store, owned = session_store_from_settings(settings)
    assert isinstance(store, PostgresSessionStore) and owned is not None

    async def chat(message: str) -> dict:  # type: ignore[type-arg]
        app = create_app(settings, engine=FakeEngine(), configure_logging=False)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                res = await c.post("/v1/chat", json={"business_id": "demo", "session_id": SID,
                                                      "message": message})
                assert res.status_code == 200, res.text
                return res.json()

    await chat("first")
    await chat("second")  # a new app instance (restart) continues the same conversation
    async with db.acquire() as conn:
        state = await conn.fetchval("select state from sessions where business_id='demo' and session_id=$1", SID)
    assert state["turn_count"] == 2
