"""Payments end to end on a real Postgres: confirmed order -> link job -> webhook -> paid (once), with
the worker claiming jobs from the shared queue. Skipped unless TEST_DATABASE_URL is set."""

from __future__ import annotations

from pathlib import Path

import pytest

from ijoms_agent import events
from ijoms_agent.payments import flow
from ijoms_agent.payments import runtime as pay_runtime
from ijoms_agent.repos import postgres_repos
from tests.conftest_pg import SETTINGS, FakeClock, new_pg, requires_pg, reset_pg
from tests.test_payments_flow import (
    A,
    B,
    TOTAL,
    charge_event,
    make_env,
    new_order,
    post,
    run_jobs,
    sign,
    turn_result,
)

pytestmark = [pytest.mark.anyio, pytest.mark.postgres, requires_pg]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_order_link_webhook_paid_on_postgres(tmp_path: Path) -> None:
    db = await new_pg()
    paid: list[tuple[str, str]] = []

    async def on_paid(bid: str, oid: str) -> None:
        paid.append((bid, oid))

    events.clear_order_paid_listeners()
    events.add_order_paid_listener(on_paid)
    try:
        await reset_pg(db)
        clock = FakeClock()
        e = make_env(tmp_path, repos=postgres_repos(db, SETTINGS, clock), clock=clock)
        oid = "ORD-PGPGPGPG01"
        await new_order(e, A, oid)
        await new_order(e, B, "ORD-PGPGPGPG02")
        await flow.on_turn(*turn_result(A, oid))
        await run_jobs(e)

        o = await e.repos.orders.get(A, oid)
        assert o and o.paystack_reference == oid and o.status == "pending_payment"
        assert e.paystack.paid_amounts == {oid: TOTAL * 100}
        assert len(e.messenger.sent) == 1 and oid.lower() in e.messenger.sent[0][-1]

        body = charge_event(A, oid)
        assert (await post(body, sign(body, B))).json()["result"] == "ignored_business_mismatch"
        r1 = await post(body, sign(body))
        r2 = await post(body, sign(body))
        assert (r1.json()["result"], r2.json()["result"]) == ("paid", "duplicate")
        o = await e.repos.orders.get(A, oid)
        assert o and o.status == "paid" and o.paid_at is not None
        assert paid == [(A, oid)]
        other = await e.repos.orders.get(B, "ORD-PGPGPGPG02")
        assert other and other.status == "pending_payment" and other.paystack_reference is None

        await run_jobs(e)
        assert sum("received your payment" in s[-1] for s in e.messenger.sent) == 1
        clock.advance(hours=25)  # the expiry job finds a paid order and leaves it alone
        await run_jobs(e)
        o = await e.repos.orders.get(A, oid)
        assert o and o.status == "paid"
        assert {j.status for j in await e.repos.jobs.list(A)} == {"done"}
    finally:
        events.clear_order_paid_listeners()
        pay_runtime.reset()
        await db.close()
