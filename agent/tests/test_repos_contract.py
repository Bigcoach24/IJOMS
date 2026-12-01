"""Contract tests: every repository behaves the same on InMemory and on Postgres.

Postgres variants are marked ``postgres`` and skipped unless TEST_DATABASE_URL is set (see conftest_pg).
Covers: business isolation on every repo, dedupe, job claim/complete/fail/backoff/dead, lease
expiry, consent, orders paid exactly once, reminders, webhook events, metadata-only message log.
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import anyio
import pytest

from ijoms_agent.models import SessionState
from ijoms_agent.repos import ALL_BUSINESSES, Order, OrderExists
from ijoms_agent.repos.jobs import backoff_delay
from tests.conftest_pg import *  # noqa: F403
from tests.conftest_pg import Backend

pytestmark = pytest.mark.anyio

A, B = "biz-a", "biz-b"
SID = "session_abcdefghij01"


def order(bid: str, oid: str = "ORD-1", **kw: object) -> Order:
    base = dict(business_id=bid, order_id=oid, status="pending_payment", mode="test",
                subtotal_ngn=10000, total_ngn=12000, delivery_fee_ngn=2000,
                items=[{"sku": "SKU-1", "qty": 2}], delivery={"city": "Lagos"})
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------- business id required


async def test_business_id_is_required_and_validated(backend: Backend) -> None:
    r = backend.repos
    for bad in ("", None, "UPPER", "a b", "x" * 41):
        with pytest.raises(ValueError):
            await r.customers.get(bad, "C-1")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            await r.jobs.enqueue(bad, "inbound_message", {})  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            await r.channel_events.record(bad, "whatsapp", "wamid.1")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await r.jobs.claim(None, "w1")  # type: ignore[arg-type]  # no implicit "all businesses"


# ----------------------------------------------------------------------------- customers


async def test_customer_get_or_create_is_idempotent_and_isolated(backend: Backend) -> None:
    c = backend.repos.customers
    a1 = await c.get_or_create(A, "whatsapp", "2348000000001", phone_e164="+2348000000001", name="Ada")
    a2 = await c.get_or_create(A, "whatsapp", "2348000000001")
    assert a1.customer_id == a2.customer_id and a2.name == "Ada"
    b1 = await c.get_or_create(B, "whatsapp", "2348000000001")  # same phone, other business
    assert b1.customer_id != a1.customer_id
    assert await c.get(B, a1.customer_id) is None
    assert (await c.find_by_channel_user(B, "whatsapp", "2348000000001")).customer_id == b1.customer_id  # type: ignore[union-attr]
    assert "Ada" not in repr(a1) and "234800" not in repr(a1)


async def test_consent_opt_out_opt_in(backend: Backend) -> None:
    c, clock = backend.repos.customers, backend.clock
    cu = await c.get_or_create(A, "whatsapp", "2348000000002")
    assert not cu.consent_reminders and not cu.may_receive_reminders
    cu = await c.set_consent(A, cu.customer_id, reminders=True)
    assert cu.consent_reminders and not cu.consent_marketing and cu.consent_updated_at == clock.now
    clock.advance(minutes=5)
    cu = await c.opt_out(A, cu.customer_id)
    assert cu.opted_out and not cu.consent_reminders and cu.opted_out_at == clock.now
    assert not cu.may_receive_reminders
    cu = await c.opt_in(A, cu.customer_id)
    assert cu.may_receive_reminders and cu.opted_out_at is None
    # B cannot change A's consent
    assert await c.opt_out(B, cu.customer_id) is None
    assert (await c.get(A, cu.customer_id)).may_receive_reminders  # type: ignore[union-attr]
    await c.touch_inbound(A, cu.customer_id)
    assert (await c.get(A, cu.customer_id)).last_inbound_at == clock.now  # type: ignore[union-attr]


async def test_erase_pii_keeps_the_row_without_personal_data(backend: Backend) -> None:
    c = backend.repos.customers
    cu = await c.get_or_create(A, "whatsapp", "2348000000003", phone_e164="+2348000000003", name="Bola")
    assert not await c.erase_pii(B, cu.customer_id)
    assert await c.erase_pii(A, cu.customer_id)
    got = await c.get(A, cu.customer_id)
    assert got is not None and got.name is None and got.phone_e164 is None
    assert "2348000000003" not in got.channel_user_id
    assert await c.find_by_channel_user(A, "whatsapp", "2348000000003") is None


# ----------------------------------------------------------------------------- sessions


async def test_sessions_keyed_by_business_and_ttl(backend: Backend) -> None:
    s, clock = backend.repos.sessions, backend.clock
    st = SessionState(business_id=A, session_id=SID, turn_count=3)
    st.add_turn("user", "hello")
    await s.save(st)
    got = await s.get(A, SID)
    assert got is not None and got.turn_count == 3 and got.turns[0].text == "hello"
    assert await s.get(B, SID) is None
    await s.save(SessionState(business_id=B, session_id=SID, turn_count=9))
    assert (await s.get(A, SID)).turn_count == 3  # type: ignore[union-attr]
    await s.delete(B, SID)
    assert await s.get(A, SID) is not None
    if backend.kind == "postgres":  # the in-memory store uses a monotonic clock (tested in test_store)
        clock.advance(seconds=601)
        assert await s.get(A, SID) is None
        assert await s.purge_expired() == 1  # type: ignore[attr-defined]


async def test_session_lock_serialises_one_session_only(backend: Backend) -> None:
    s = backend.repos.sessions
    order_seen: list[str] = []

    async def turn(name: str, sid: str, hold: float) -> None:
        async with s.lock(A, sid):
            order_seen.append(name + "+")
            await anyio.sleep(hold)
            order_seen.append(name + "-")

    async with anyio.create_task_group() as tg:
        tg.start_soon(turn, "x", SID, 0.2)
        await anyio.sleep(0.05)
        tg.start_soon(turn, "y", SID, 0.0)
        tg.start_soon(turn, "z", "session_abcdefghij02", 0.0)  # other session: not blocked
    assert order_seen.index("x-") < order_seen.index("y+")
    assert order_seen.index("z+") < order_seen.index("x-")


# ----------------------------------------------------------------------------- orders


async def test_orders_isolated_and_paid_exactly_once(backend: Backend) -> None:
    o, clock = backend.repos.orders, backend.clock
    created = await o.create(A, order(A, paystack_reference="ORD-1"))
    assert created.created_at == clock.now and created.items == [{"sku": "SKU-1", "qty": 2}]
    with pytest.raises(OrderExists):
        await o.create(A, order(A))
    await o.create(B, order(B, "ORD-1"))  # same id in another business is fine
    with pytest.raises(ValueError):
        await o.create(A, order(B, "ORD-2"))
    assert await o.get_by_reference(B, "ORD-1") is None
    assert (await o.get_by_reference(A, "ORD-1")).order_id == "ORD-1"  # type: ignore[union-attr]

    assert not await o.mark_paid(B, "ORD-X")
    results = []
    async with anyio.create_task_group() as tg:  # a webhook delivered 5 times at once
        for _ in range(5):
            async def go() -> None:
                results.append(await o.mark_paid(A, "ORD-1"))
            tg.start_soon(go)
    assert results.count(True) == 1
    paid = await o.get(A, "ORD-1")
    assert paid.status == "paid" and paid.paid_at == clock.now  # type: ignore[union-attr]
    assert (await o.get(B, "ORD-1")).status == "pending_payment"  # type: ignore[union-attr]
    assert not await o.set_status(A, "ORD-1", "expired")  # paid is final
    assert await o.set_status(B, "ORD-1", "expired")


async def test_order_reference_unique_and_listing(backend: Backend) -> None:
    o, clock = backend.repos.orders, backend.clock
    await o.create(A, order(A, "ORD-1", customer_id="C-1"))
    clock.advance(hours=1)
    await o.create(A, order(A, "ORD-2", customer_id="C-1"))
    await o.create(B, order(B, "ORD-3", customer_id="C-1"))
    await o.set_reference(A, "ORD-1", "ref-1")
    with pytest.raises(OrderExists):
        await o.set_reference(A, "ORD-2", "ref-1")
    assert [x.order_id for x in await o.list_for_customer(A, "C-1")] == ["ORD-1", "ORD-2"]
    assert [x.order_id for x in await o.list_since(A, clock.now)] == ["ORD-2"]
    assert [x.order_id for x in await o.list_since(B, clock.now - timedelta(days=1))] == ["ORD-3"]


# ----------------------------------------------------------------------------- jobs


async def test_job_dedupe_per_business(backend: Backend) -> None:
    j = backend.repos.jobs
    first = await j.enqueue(A, "inbound_message", {"m": 1}, dedupe_key="wamid.1")
    again = await j.enqueue(A, "inbound_message", {"m": 2}, dedupe_key="wamid.1")
    assert first.created and not again.created and again.job_id == first.job_id
    other = await j.enqueue(B, "inbound_message", {"m": 3}, dedupe_key="wamid.1")
    assert other.created and other.job_id != first.job_id
    assert len(await j.list(A)) == 1 and len(await j.list(B)) == 1
    # still a duplicate after the job is done
    [claimed] = await j.claim(A, "w1")
    assert await j.complete(A, claimed.id, claimed.claim_token)  # type: ignore[arg-type]
    assert not (await j.enqueue(A, "inbound_message", {}, dedupe_key="wamid.1")).created
    with pytest.raises(ValueError):
        await j.enqueue(A, "not_a_kind", {})


async def test_job_isolation(backend: Backend) -> None:
    j = backend.repos.jobs
    ja = (await j.enqueue(A, "send_reminder", {"x": 1})).job_id
    jb = (await j.enqueue(B, "send_reminder", {"x": 2})).job_id
    assert await j.get(B, ja) is None and await j.get(A, jb) is None
    claimed = await j.claim(B, "w1", limit=10)
    assert [c.id for c in claimed] == [jb]
    assert not await j.complete(A, jb, claimed[0].claim_token)  # type: ignore[arg-type]
    assert await j.fail(A, jb, claimed[0].claim_token, "x") is None  # type: ignore[arg-type]
    everything = await j.claim(ALL_BUSINESSES, "w2", limit=10)
    assert [c.id for c in everything] == [ja]


async def test_job_claim_order_due_time_and_payload(backend: Backend) -> None:
    j, clock = backend.repos.jobs, backend.clock
    later = (await j.enqueue(A, "send_followup", {"n": 2}, run_at=clock.now + timedelta(hours=1))).job_id
    now1 = (await j.enqueue(A, "send_followup", {"n": 1, "nested": {"k": [1, 2]}})).job_id
    batch = await j.claim(ALL_BUSINESSES, "w1", limit=5, lease_s=60)
    assert [x.id for x in batch] == [now1]
    job = batch[0]
    assert job.status == "running" and job.attempts == 1 and job.locked_by == "w1"
    assert job.payload == {"n": 1, "nested": {"k": [1, 2]}}
    assert job.locked_until == clock.now + timedelta(seconds=60)
    assert "nested" not in repr(job)  # payload never in repr (logs, tracebacks)
    assert await j.claim(ALL_BUSINESSES, "w2") == []  # running and later jobs are not claimable
    assert await j.complete(A, job.id, job.claim_token)  # type: ignore[arg-type]
    clock.advance(hours=1)
    assert [x.id for x in await j.claim(ALL_BUSINESSES, "w2")] == [later]


async def test_job_retry_backoff_then_dead(backend: Backend) -> None:
    j, clock = backend.repos.jobs, backend.clock  # SETTINGS: 3 attempts, backoff 10 s base, 60 s cap
    jid = (await j.enqueue(A, "payment_confirmation", {})).job_id
    delays = []
    for attempt in (1, 2):
        [job] = await j.claim(A, "w1")
        assert job.attempts == attempt
        assert await j.fail(A, jid, job.claim_token, "ConnectError\nsecret text " + "x" * 500) == "queued"  # type: ignore[arg-type]
        stored = await j.get(A, jid)
        assert stored.status == "queued" and len(stored.last_error) <= 200 and "\n" not in stored.last_error  # type: ignore[union-attr,arg-type]
        delays.append((stored.run_at - clock.now).total_seconds())  # type: ignore[union-attr]
        assert await j.claim(A, "w1") == []  # not due yet
        clock.advance(seconds=delays[-1])
    assert delays == [10.0, 20.0]
    [job] = await j.claim(A, "w1")
    assert job.attempts == 3
    assert await j.fail(A, jid, job.claim_token, "ConnectError") == "dead"  # type: ignore[arg-type]
    clock.advance(days=1)
    assert await j.claim(A, "w1") == []
    assert (await j.get(A, jid)).status == "dead"  # type: ignore[union-attr]
    assert backoff_delay(10, 10, 60) == 60


async def test_job_permanent_failure_and_stale_token(backend: Backend) -> None:
    j = backend.repos.jobs
    jid = (await j.enqueue(A, "send_reminder", {})).job_id
    [job] = await j.claim(A, "w1")
    assert not await j.complete(A, jid, "wrong-token")
    assert await j.fail(A, jid, job.claim_token, "no_handler", retry=False) == "dead"  # type: ignore[arg-type]
    assert not await j.complete(A, jid, job.claim_token)  # type: ignore[arg-type]


async def test_job_lease_expiry_reclaims_and_old_worker_loses(backend: Backend) -> None:
    j, clock = backend.repos.jobs, backend.clock
    jid = (await j.enqueue(A, "inbound_message", {})).job_id
    [first] = await j.claim(A, "w1", lease_s=30)
    clock.advance(seconds=31)  # w1 died or hung
    [second] = await j.claim(A, "w2", lease_s=30)
    assert second.id == jid and second.attempts == 2 and second.claim_token != first.claim_token
    assert not await j.complete(A, jid, first.claim_token)  # type: ignore[arg-type]
    assert await j.complete(A, jid, second.claim_token)  # type: ignore[arg-type]
    # final attempt lost to a crash: dead, never re-run
    jid2 = (await j.enqueue(A, "inbound_message", {}, max_attempts=1)).job_id
    await j.claim(A, "w1", lease_s=30)
    clock.advance(seconds=31)
    assert await j.claim(A, "w2") == []
    dead = await j.get(A, jid2)
    assert dead.status == "dead" and dead.last_error == "lease_expired"  # type: ignore[union-attr]


async def test_concurrent_claims_never_hand_out_a_job_twice(backend: Backend) -> None:
    j = backend.repos.jobs
    for i in range(40):
        await j.enqueue(A if i % 2 else B, "inbound_message", {"i": i})
    seen: list[int] = []

    async def claimer(name: str) -> None:
        while True:
            batch = await j.claim(ALL_BUSINESSES, name, limit=3)
            if not batch:
                return
            seen.extend(x.id for x in batch)
            for x in batch:
                await j.complete(x.business_id, x.id, x.claim_token)  # type: ignore[arg-type]

    async with anyio.create_task_group() as tg:
        for n in range(4):
            tg.start_soon(claimer, f"w{n}")
    assert sorted(seen) == list(range(1, 41))


# ----------------------------------------------------------------------------- reminders


async def test_reminders_plan_due_cancel_isolation(backend: Backend) -> None:
    r, clock = backend.repos.reminders, backend.clock
    soon = clock.now + timedelta(hours=1)
    ra = await r.plan(A, "C-1", "reorder_reminder", soon, sku="SKU-1", order_id="ORD-1",
                      template_name="reorder_reminder", dedupe_key="reorder:ORD-1:SKU-1")
    assert ra is not None
    assert await r.plan(A, "C-1", "reorder_reminder", soon, dedupe_key="reorder:ORD-1:SKU-1") is None
    rb = await r.plan(B, "C-1", "followup_enquiry", soon, dedupe_key="reorder:ORD-1:SKU-1")
    assert rb is not None
    with pytest.raises(ValueError):
        await r.plan(A, "C-1", "spam", soon)
    assert await r.list_due(A) == []
    clock.advance(hours=1)
    assert [x.id for x in await r.list_due(A)] == [ra]
    assert {x.id for x in await r.list_due(ALL_BUSINESSES)} == {ra, rb}
    assert await r.get(B, ra) is None
    assert not await r.mark_sent(B, ra)
    assert await r.mark_sent(A, ra)
    assert not await r.cancel(A, ra, "too late")  # only planned rows change
    sent = await r.get(A, ra)
    assert sent.status == "sent" and sent.sent_at == clock.now and sent.sku == "SKU-1"  # type: ignore[union-attr]
    # STOP: cancel everything planned for the customer, in that business only
    r2 = await r.plan(A, "C-1", "followup_enquiry", soon)
    r3 = await r.plan(A, "C-1", "followup_unfinished_order", soon)
    assert await r.cancel_for_customer(A, "C-1", "opted_out", kinds=("followup_enquiry",)) == 1
    assert await r.cancel_for_customer(A, "C-1", "opted_out") == 1
    assert (await r.get(A, r2)).cancelled_reason == "opted_out"  # type: ignore[arg-type,union-attr]
    assert (await r.get(A, r3)).status == "cancelled"  # type: ignore[arg-type,union-attr]
    assert (await r.get(B, rb)).status == "planned"  # type: ignore[union-attr]
    assert [x.id for x in await r.list_for_customer(A, "C-1")] == [ra, r2, r3]


# ----------------------------------------------------------------------------- channel events, message log


async def test_channel_events_dedupe_races_and_isolation(backend: Backend) -> None:
    e = backend.repos.channel_events
    results: list[bool] = []
    async with anyio.create_task_group() as tg:
        for _ in range(6):
            async def go() -> None:
                results.append(await e.record(A, "whatsapp", "wamid.ABC"))
            tg.start_soon(go)
    assert results.count(True) == 1
    assert await e.seen(A, "whatsapp", "wamid.ABC")
    assert not await e.seen(B, "whatsapp", "wamid.ABC")
    assert await e.record(B, "whatsapp", "wamid.ABC")
    assert await e.record(A, "paystack", "wamid.ABC")
    with pytest.raises(ValueError):
        await e.record(A, "telegram", "1")


async def test_message_log_metadata_only_and_isolated(backend: Backend) -> None:
    m = backend.repos.message_log
    i1 = await m.log(A, direction="out", kind="template", status="sent", customer_id="C-1",
                     provider_message_id="wamid.OUT1")
    assert await m.log(A, direction="out", kind="template", status="sent", customer_id="C-1",
                       provider_message_id="wamid.OUT1") == i1
    await m.log(A, direction="in", kind="text", status="received", customer_id="C-1")
    assert not await m.update_status(B, "wamid.OUT1", "read")
    assert await m.update_status(A, "wamid.OUT1", "delivered")
    rows = await m.list_for_customer(A, "C-1")
    assert [(x.direction, x.status) for x in rows] == [("out", "delivered"), ("in", "received")]
    assert await m.list_for_customer(B, "C-1") == []
    fields = {f.name for f in dataclasses.fields(rows[0])}
    assert not fields & {"text", "body", "message", "content"}
    with pytest.raises(ValueError):
        await m.log(A, direction="sideways", kind="text", status="x")
