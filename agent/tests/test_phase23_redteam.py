"""Phase 2/3 red team: attacks and edge cases against the real web app and worker
(tests/phase23_stack.py), on the InMemory repos and on Postgres (TEST_DATABASE_URL).

Real bugs found are written as failing tests marked ``xfail(strict=True, reason="P23-BUG-n")`` and
listed in docs/agent/TEST_REPORT.md (Phase 2/3). Test names start with test_rt_.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ijoms_agent import channels_config as cc
from ijoms_agent.admin import StorageAdapter
from ijoms_agent.channels import commands
from ijoms_agent.payments import runtime as pay_runtime
from ijoms_agent.payments.provider import PaymentConfigError, PaystackProvider
from ijoms_agent.reminders import messages as rem_messages
from ijoms_agent.reminders.quiet import in_quiet_hours, next_allowed
from ijoms_agent.repos import ALL_BUSINESSES, Order, Repos, postgres_repos
from ijoms_agent.testing.fake_llm import call, final
from ijoms_agent.webhooks import WEBHOOK_MAX_BODY_BYTES
from ijoms_agent.worker import HandlerRegistry, Worker
from tests.conftest_pg import *  # noqa: F403  (the repo-level ``backend`` fixture)
from tests.conftest_pg import Backend, new_pg, requires_pg
from tests.phase23_stack import (
    A, B, CONTACT, KEYS, ORDER, ORDER_TOTAL, PID_A, STACK_BACKENDS, STRANGER, TESTER, Stack, body_of,
    build_stack, channels, charge_body, paystack_sig, template_of, write_channels,
)
from tests.test_whatsapp_channel import sign, webhook_event

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(params=STACK_BACKENDS)
async def s(request: pytest.FixtureRequest, tmp_path: Path,
            monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Stack]:
    async for st in build_stack(request.param, tmp_path, monkeypatch):
        yield st


def msg(text: str, mid: str, phone: str = TESTER) -> dict[str, Any]:
    return {"from": phone.lstrip("+"), "id": mid, "type": "text", "text": {"body": text}}


async def summary_shown(s: Stack, n: int = 1) -> None:
    sent = await s.say("2 serums please, Tolu 08031234567, 1 Allen Avenue Lagos",
                       call("update_order", **ORDER), final("Two serums to Lagos. Please check."),
                       mid=f"wamid.O{n}")
    assert sent[-1]["type"] == "interactive" and "Confirm" in json.dumps(sent[-1])


async def confirmed_order(s: Stack, n: int = 1) -> str:
    await summary_shown(s, n)
    await s.say("Yes, confirm", call("confirm_simulated_order"), final("Done!", order_action="confirmed"),
                mid=f"wamid.C{n}")
    c = await s.customer()
    pending = [o for o in await s.repos.orders.list_for_customer(A, c.customer_id) if o.status == "pending_payment"]
    return pending[-1].order_id


async def paid_and_asked(s: Stack) -> str:
    """Order paid, consent question asked (not answered yet). Returns the order id."""
    oid = await confirmed_order(s)
    assert (await s.post_paystack(charge_body(A, oid))).json()["result"] == "paid"
    await s.drain()
    s.clock.advance(minutes=3)
    await s.drain()
    assert "restock" in body_of(s.sent_to(TESTER)[-1])
    return oid


# ====================================================================== forged and replayed webhooks


async def test_rt_meta_forged_signatures_are_401_and_nothing_is_queued(s: Stack) -> None:
    ev = webhook_event(PID_A, messages=[msg("hi", "wamid.F1")])
    body = json.dumps(ev).encode()
    good = sign(body)
    for bad in (sign(body, "not-the-app-secret"), good.replace("sha256=", "sha1="), good[:-2],
                good.removeprefix("sha256="), "sha256=" + "f" * 64, "", good + "00"):
        assert (await s.post_whatsapp(body, sig=bad)).status_code == 401, bad
    tampered = body.replace(b'"hi"', b'"HI"')  # body changed after signing
    assert (await s.post_whatsapp(tampered, sig=good)).status_code == 401
    assert await s.repos.jobs.list(A) == [] and s.graph.calls == 0


async def test_rt_meta_replay_is_processed_once_even_after_the_reply(s: Stack) -> None:
    ev = webhook_event(PID_A, messages=[msg("hi", "wamid.REPLAY")])
    s.fake.add(final("Hello!"))
    assert (await s.post_whatsapp(ev)).status_code == 200
    await s.drain()
    s.clock.advance(days=8)  # a replay a week later is still a duplicate
    for _ in range(3):
        assert (await s.post_whatsapp(ev)).status_code == 200
    await s.drain()
    assert len(await s.repos.jobs.list(A)) == 1 and len(s.sent_to(TESTER)) == 1


async def test_rt_paystack_forged_and_replayed(s: Stack) -> None:
    oid = await confirmed_order(s)
    body = charge_body(A, oid)
    for bad in ("", "0" * 128, paystack_sig(body)[:-1], paystack_sig(body).upper() + "0",
                paystack_sig(body, key="sk_test_someone_elses_key")):
        r = await s.post_paystack(body, sig=bad)
        assert r.status_code == 401, bad
    tampered = body.replace(b'"success"', b'"success" ')
    assert (await s.post_paystack(tampered, sig=paystack_sig(body))).status_code == 401
    assert (await s.repos.orders.get(A, oid)).status == "pending_payment"
    assert (await s.post_paystack(body)).json()["result"] == "paid"
    for _ in range(3):  # Paystack redelivers
        assert (await s.post_paystack(body)).json()["result"] == "duplicate"
    await s.drain()
    assert s.paid_events == [(A, oid)]
    assert sum("we've received your payment" in body_of(m) for m in s.sent_to(TESTER)) == 1


async def test_rt_signature_with_business_b_key_for_business_a_order(s: Stack) -> None:
    oid = await confirmed_order(s)
    for meta in ({"business_id": A, "order_id": oid}, {"business_id": B, "order_id": oid}, {}):
        body = charge_body(A, oid, meta=meta)
        r = await s.post_paystack(body, sig=paystack_sig(body, B))
        assert r.status_code == 200 and r.json()["result"] in (
            "ignored_business_mismatch", "ignored_unknown_reference"), meta
    assert (await s.repos.orders.get(A, oid)).status == "pending_payment" and s.paid_events == []
    assert s.paystack.calls("/transaction/verify/") == []  # never even asked Paystack


# ====================================================================== amounts and currency


async def test_rt_amount_tampering_in_the_body_is_ignored_verify_decides(s: Stack) -> None:
    oid = await confirmed_order(s)
    # a signed body claiming a tiny amount: the body's amount is not trusted, verify's is
    body = charge_body(A, oid, amount=100)
    assert (await s.post_paystack(body)).json()["result"] == "paid"
    assert (await s.repos.orders.get(A, oid)).total_ngn == ORDER_TOTAL


@pytest.mark.parametrize("verify", [
    {"amount": ORDER_TOTAL * 100 - 1}, {"amount": ORDER_TOTAL * 100 + 100}, {"amount": ORDER_TOTAL},
    {"currency": "USD"}, {"currency": "ngn"}, {"currency": ""}, {"status": "abandoned"},
    {"status": "failed"}, {"reference": "ORD-SOMEONEELSE"},
])
async def test_rt_verify_mismatch_never_marks_paid(s: Stack, verify: dict[str, Any]) -> None:
    oid = await confirmed_order(s)
    s.paystack.verify[oid] = verify
    r = await s.post_paystack(charge_body(A, oid))
    assert (r.status_code, r.json()["result"]) == (200, "handover")
    assert (await s.repos.orders.get(A, oid)).status == "pending_payment" and s.paid_events == []
    await s.drain()
    notices = [template_of(m)[1][0] for m in s.sent_to(CONTACT) if m["type"] == "template"]
    assert any("NOT been marked paid" in n for n in notices)


async def test_rt_duplicate_charge_success_concurrently(s: Stack) -> None:
    oid = await confirmed_order(s)
    body = charge_body(A, oid)
    results = await asyncio.gather(*(s.post_paystack(body) for _ in range(5)))
    got = sorted(r.json()["result"] for r in results)
    assert got.count("paid") == 1 and set(got) <= {"paid", "duplicate"}
    await s.drain()
    assert s.paid_events == [(A, oid)]
    c = await s.customer()
    reorders = [r for r in await s.repos.reminders.list_for_customer(A, c.customer_id)
                if r.kind == "reorder_reminder" and r.status == "planned"]
    assert len(reorders) == 1


# ====================================================================== odd webhooks


async def test_rt_status_callback_for_an_unknown_message(s: Stack) -> None:
    ev = webhook_event(PID_A, statuses=[{"id": "wamid.NEVER-SENT", "status": "read", "recipient_id": "1"},
                                        {"id": "", "status": "read"}, {"status": "delivered"}])
    assert (await s.post_whatsapp(ev)).status_code == 200
    assert await s.repos.jobs.list(A) == []
    assert await s.repos.customers.find_by_channel_user(A, "whatsapp", "1") is None
    assert not await s.repos.message_log.update_status(A, "wamid.NEVER-SENT", "read")


async def test_rt_huge_bodies_are_413_before_any_signature_or_parse(s: Stack) -> None:
    pad = "x" * (WEBHOOK_MAX_BODY_BYTES + 10)
    wa = json.dumps(webhook_event(PID_A, messages=[msg(pad, "wamid.BIG")])).encode()
    assert (await s.post_whatsapp(wa)).status_code == 413  # even with a valid signature
    ps = json.dumps({"event": "charge.success", "data": {"reference": "R", "pad": pad}}).encode()
    assert (await s.post_paystack(ps)).status_code == 413
    assert await s.repos.jobs.list(A) == [] and s.paystack.requests == []


async def test_rt_malformed_json(s: Stack) -> None:
    for body in (b"{not json", b"[1, 2, 3]", b'"just a string"', b"", b"\xff\xfe"):
        assert (await s.post_whatsapp(body)).status_code in (200,), body  # signed: 200, ignored
        assert (await s.post_whatsapp(body, sig=None)).status_code == 401
        r = await s.post_paystack(body)
        assert r.status_code == 200 and r.json()["result"] == "ignored_bad_json", body
        assert (await s.post_paystack(body, sig=None)).status_code == 401
    odd = webhook_event(PID_A, messages=[{"from": "not-a-number", "id": "wamid.ODD", "type": "text",
                                          "text": {"body": "x"}}, {"id": "wamid.NOFROM"}, "nonsense"])
    assert (await s.post_whatsapp(odd)).status_code in (200, 503)
    assert await s.repos.jobs.list(A) == []


# ====================================================================== STOP / consent


async def test_rt_stop_mid_order(s: Stack) -> None:
    await summary_shown(s)
    c = await s.customer()
    [fu] = [r for r in await s.repos.reminders.list_for_customer(A, c.customer_id) if r.status == "planned"]
    assert fu.kind == "followup_unfinished_order"
    sent = await s.say("stop", mid="wamid.STOP")
    assert body_of(sent[-1]) == commands.STOP_REPLY
    assert (await s.repos.reminders.get(A, fu.id)).cancelled_reason == "opted_out"
    # STOP is about reminders: the order itself can still be confirmed and paid for
    await s.say("Yes, confirm", call("confirm_simulated_order"), final("Done!", order_action="confirmed"),
                mid="wamid.C1")
    [o] = await s.repos.orders.list_for_customer(A, c.customer_id)
    assert o.status == "pending_payment"
    assert "checkout.paystack.com" in body_of(s.sent_to(TESTER)[-1])  # transactional: still sent
    assert (await s.post_paystack(charge_body(A, o.order_id))).json()["result"] == "paid"
    before = len(s.sent_to(TESTER))
    s.clock.advance(minutes=3)
    await s.drain()
    assert not any("restock" in body_of(m) for m in s.sent_to(TESTER)[before:])  # no consent ask
    s.clock.advance(days=61)
    await s.drain()
    assert not any(m["type"] == "template" and template_of(m)[0].startswith(("followup", "reorder"))
                   for m in s.sent_to(TESTER))


async def test_rt_consent_yes_that_is_really_an_order_yes(s: Stack) -> None:
    """P23-BUG-1 (fixed). After a paid order the customer is asked about restock reminders and does
    not answer. Later they start a new order; the summary asks them to confirm and they type "yes".
    That yes is the ORDER confirmation: it must reach the engine and confirm the order, and must not
    be recorded as reminder consent."""
    await paid_and_asked(s)
    await summary_shown(s, 2)
    s.fake.add(call("confirm_simulated_order"), final("Done!", order_action="confirmed"))
    assert (await s.post_whatsapp(webhook_event(PID_A, messages=[msg("yes", "wamid.YES2")]))).status_code == 200
    await s.drain()
    c = await s.customer()
    orders = await s.repos.orders.list_for_customer(A, c.customer_id)
    assert len([o for o in orders if o.status in ("pending_payment", "paid")]) == 2  # confirmed
    assert not c.consent_reminders  # and not silently taken as reminder consent
    assert body_of(s.sent_to(TESTER)[-1]) != rem_messages.CONSENT_YES_REPLY


async def test_rt_consent_yes_without_an_open_order_is_consent(s: Stack) -> None:
    await paid_and_asked(s)
    sent = await s.say("yes please", mid="wamid.Y")
    assert body_of(sent[-1]) == rem_messages.CONSENT_YES_REPLY and (await s.customer()).consent_reminders
    # a second "yes" is no longer a consent answer: it goes to the engine
    await s.say("yes", final("Great! How else can I help?"), mid="wamid.Y2")


async def test_rt_consent_yes_after_another_turn_goes_to_the_engine(s: Stack) -> None:
    """P23-BUG-1: only a reply DIRECTLY after the question counts as the answer."""
    await paid_and_asked(s)
    await s.say("how do I use the serum?", final("Two drops after cleansing."), mid="wamid.T1")
    sent = await s.say("yes", final("Glad to help!"), mid="wamid.T2")  # the engine answers it
    assert body_of(sent[-1]) == "Glad to help!"
    c = await s.customer()
    assert not c.consent_reminders and c.consent_updated_at is None


# ====================================================================== modes and keys


async def test_rt_test_mode_never_sends_to_a_non_allow_listed_number(s: Stack) -> None:
    assert await s.say("hello", mid="wamid.X1", phone=STRANGER) == []
    c = await s.repos.customers.get_or_create(A, "whatsapp", STRANGER.lstrip("+"), phone_e164=STRANGER)
    await s.repos.customers.touch_inbound(A, c.customer_id)
    await s.repos.orders.create(A, Order(business_id=A, order_id="ORD-STRANGER01", status="pending_payment",
                                         mode="test", subtotal_ngn=25000, delivery_fee_ngn=4500,
                                         total_ngn=ORDER_TOTAL, items=[{"sku": "GR-SERUM-30", "qty": 2}],
                                         customer_id=c.customer_id))
    from ijoms_agent.payments import flow

    await flow.enqueue_payment_jobs(pay_runtime.get_runtime(), A, "ORD-STRANGER01")
    await s.drain()
    assert s.sent_to(STRANGER) == []
    # the handover contact moved off the allow-list: no notices either
    cfg = channels("test", PID_A)
    cfg["whatsapp"]["test_recipients"] = [TESTER]
    write_channels(s.root, A, cfg)
    r = await s.messenger.notify_number(A, CONTACT, "x", dedupe_key="n1")
    assert (r.sent, r.reason) == (False, "not_allow_listed")
    assert s.sent_to(CONTACT) == []


async def test_rt_demo_business_with_whatsapp_config_stays_silent(s: Stack) -> None:
    write_channels(s.root, A, channels("demo", PID_A))  # phone id, templates, Paystack: all filled in
    assert (await s.post_whatsapp(webhook_event(PID_A, messages=[msg("hi", "wamid.DM1")]))).status_code == 200
    assert await s.repos.jobs.list(A) == []
    body = charge_body(A, "ORD-ANY0000000")
    assert (await s.post_paystack(body)).status_code == 401  # a demo business's key signs nothing
    c = await s.repos.customers.get_or_create(A, "whatsapp", TESTER.lstrip("+"), phone_e164=TESTER)
    await s.repos.customers.set_consent(A, c.customer_id, reminders=True)
    rid = await s.repos.reminders.plan(A, c.customer_id, "reorder_reminder", s.clock.now, sku="GR-SERUM-30")
    await s.drain()
    assert (await s.repos.reminders.get(A, rid)).cancelled_reason == "mode_demo"
    assert s.graph.calls == 0 and s.paystack.requests == []
    with pytest.raises(PaymentConfigError):
        pay_runtime.get_runtime().provider_for(A, cc.load_channels(A, s.root))


async def test_rt_live_mode_with_test_keys(s: Stack) -> None:
    write_channels(s.root, A, channels("live", PID_A, live_approved_by="Ada",
                                       live_approved_at="2026-11-30T10:00:00Z"))
    with pytest.raises(cc.StartupRefused, match="TEST key"):
        cc.assert_startable(A, data_dir=s.root)
    with pytest.raises(PaymentConfigError):
        PaystackProvider(KEYS[A], "live")
    with pytest.raises(PaymentConfigError):
        pay_runtime.get_runtime().provider_for(A, cc.load_channels(A, s.root))
    # a webhook signed with the (test) key of a business now in live mode is not accepted
    assert (await s.post_paystack(charge_body(A, "ORD-ANY0000000"))).status_code == 401


# ====================================================================== quiet hours


def lagos(h: int, m: int = 0, s_: int = 0, day: int = 2) -> datetime:
    return datetime(2026, 11, day, h, m, s_, tzinfo=UTC) - timedelta(hours=1)


@pytest.mark.parametrize(("t", "quiet"), [
    (lagos(20, 59, 59), False), (lagos(21, 0), True), (lagos(21, 0, 1), True), (lagos(0, 0), True),
    (lagos(7, 59, 59), True), (lagos(8, 0), False), (lagos(8, 0, 1), False), (lagos(12, 0), False),
])
def test_rt_quiet_hours_edges_lagos(t: datetime, quiet: bool) -> None:
    assert in_quiet_hours(t, ("21:00", "08:00"), "Africa/Lagos") is quiet
    nxt = next_allowed(t, ("21:00", "08:00"), "Africa/Lagos")
    if quiet:
        assert nxt is not None and nxt.astimezone(UTC).hour == 7 and nxt.minute == 0 and nxt > t
    else:
        assert nxt is None


@pytest.mark.parametrize(("due", "sent"), [(lagos(21, 0), False), (lagos(8, 0), True),
                                            (lagos(20, 59), True), (lagos(7, 59), False)])
async def test_rt_quiet_hours_edges_through_the_worker(s: Stack, due: datetime, sent: bool) -> None:
    c = await s.repos.customers.get_or_create(A, "whatsapp", TESTER.lstrip("+"), phone_e164=TESTER,
                                              name="Tolu")
    oid = await _paid_order(s, c.customer_id)
    await s.repos.customers.set_consent(A, c.customer_id, reminders=True)
    rid = await s.repos.reminders.plan(A, c.customer_id, "reorder_reminder", due, sku="GR-SERUM-30",
                                       order_id=oid, dedupe_key="rr-edge")
    s.clock.now = due
    await s.drain()
    r = await s.repos.reminders.get(A, rid)
    if sent:
        assert r.status == "sent" and template_of(s.sent_to(TESTER)[-1])[0] == "reorder_reminder_v1"
    else:
        assert r.cancelled_reason == "rescheduled_quiet_hours" and s.sent_to(TESTER) == []
        [moved] = [x for x in await s.repos.reminders.list_for_customer(A, c.customer_id) if x.status == "planned"]
        assert moved.due_at.astimezone(UTC).hour == 7 and moved.due_at > due  # 08:00 Lagos


async def _paid_order(s: Stack, cid: str) -> str:
    await s.repos.orders.create(A, Order(business_id=A, order_id="ORD-PAIDEDGE01", status="pending_payment",
                                         mode="test", subtotal_ngn=25000, total_ngn=ORDER_TOTAL,
                                         delivery_fee_ngn=4500, items=[{"sku": "GR-SERUM-30", "qty": 2}],
                                         customer_id=cid))
    await s.repos.orders.mark_paid(A, "ORD-PAIDEDGE01", paid_at=s.clock.now - timedelta(days=60))
    return "ORD-PAIDEDGE01"


# ====================================================================== workers


@pytest.mark.postgres
@requires_pg
@pytest.mark.parametrize("s", ["postgres"], indirect=True)
async def test_rt_two_workers_claiming_the_same_job(s: Stack) -> None:
    runs: list[int] = []

    async def slow(job: Any) -> None:
        runs.append(job.id)
        await asyncio.sleep(0)

    await s.repos.jobs.enqueue(A, "send_followup", {"reminder_id": 1}, dedupe_key="one-job")
    db2 = await new_pg()
    try:
        r2 = postgres_repos(db2, s.settings, s.clock)
        workers = []
        for repos in (s.repos, r2, s.repos, r2):
            w = Worker(repos.jobs, HandlerRegistry(), repos=repos, job_timeout_s=5, lease_s=10)
            w.registry.register("send_followup", slow)
            workers.append(w)
        claimed = await asyncio.gather(*(w.run_once() for w in workers))
        assert sum(claimed) == 1 and len(runs) == 1
        assert [j.status for j in await s.repos.jobs.list(A)] == ["done"]
    finally:
        await db2.close()


async def test_rt_two_workers_one_process_never_double_send(s: Stack) -> None:
    await s.say("hi", final("Hello!"), mid="wamid.W0")
    c = await s.customer()
    await s.repos.customers.set_consent(A, c.customer_id, reminders=True)
    oid = await _paid_order(s, c.customer_id)
    await s.repos.reminders.plan(A, c.customer_id, "reorder_reminder", s.clock.now, sku="GR-SERUM-30",
                                 order_id=oid, dedupe_key="rr-race")
    w2 = Worker(s.repos.jobs, s.worker.registry, repos=s.repos, job_timeout_s=10, lease_s=20)
    await asyncio.gather(s.worker.run_schedulers(), w2.run_schedulers())
    await asyncio.gather(s.worker.run_once(), w2.run_once())
    assert sum("running low" in body_of(m) for m in s.sent_to(TESTER)) == 1


# ====================================================================== erasure


@asynccontextmanager
async def _same(repos: Repos) -> AsyncIterator[Repos]:
    yield repos


async def test_rt_customer_deletion_then_a_reminder_falls_due(s: Stack) -> None:
    oid = await paid_and_asked(s)
    await s.say("YES", mid="wamid.Y")
    c = await s.customer()
    [rr] = [r for r in await s.repos.reminders.list_for_customer(A, c.customer_id) if r.status == "planned"]
    assert await StorageAdapter(lambda: _same(s.repos)).delete_pii(A, TESTER)
    erased = await s.repos.customers.get(A, c.customer_id)
    assert erased and erased.phone_e164 is None and erased.name is None
    assert (await s.repos.reminders.get(A, rr.id)).cancelled_reason == "customer_erased"
    assert (await s.repos.orders.get(A, oid)).delivery.get("phone") is None
    # a reminder planned after the erasure (e.g. a late listener) still reaches nobody
    late = await s.repos.reminders.plan(A, c.customer_id, "reorder_reminder", rr.due_at, sku="GR-SERUM-30",
                                        order_id=oid, dedupe_key="rr-late")
    s.clock.now = rr.due_at + timedelta(minutes=1)
    before = s.graph.calls
    await s.drain()
    assert s.graph.calls == before
    assert (await s.repos.reminders.get(A, late)).status == "cancelled"


async def test_rt_customer_deletion_also_removes_queued_message_payloads(s: Stack) -> None:
    """P23-BUG-2 (fixed). delete-customer also reduces that customer's job payloads (done, dead or
    still queued) to ids: no WhatsApp number, profile name or message text is left in ``jobs``."""
    await s.say("hello, I'm Tolu", final("Hi Tolu!"), mid="wamid.PII")
    [done] = await s.repos.jobs.list(A)
    assert "text" not in done.payload and "name" not in done.payload  # dropped when the job completed
    # a message still waiting in the queue (the worker has not run yet)
    await s.post_whatsapp(webhook_event(PID_A, messages=[msg("my address is 1 Allen Avenue", "wamid.Q2")]))
    assert any("Allen" in json.dumps(j.payload) for j in await s.repos.jobs.list(A))
    assert await StorageAdapter(lambda: _same(s.repos)).delete_pii(A, TESTER)
    leftovers = [j for j in await s.repos.jobs.list(A) if j.kind == "inbound_message"
                 and (TESTER.lstrip("+") in json.dumps(j.payload) or "Tolu" in json.dumps(j.payload)
                      or "Allen" in json.dumps(j.payload))]
    assert leftovers == []
    assert all(j.payload.get("redacted") for j in await s.repos.jobs.list(A) if j.kind == "inbound_message")
    await s.drain()  # the redacted queued job is dropped, never answered
    assert not any("Allen" in body_of(m) for m in s.sent_to(TESTER))


async def test_rt_customer_deletion_removes_the_chat_session_on_every_store(s: Stack) -> None:
    from ijoms_agent.channels import jobs as wa_jobs

    await s.say("hello, I'm Tolu", final("Hi Tolu!"), mid="wamid.SESS")
    c = await s.customer()
    sid = wa_jobs.session_id_for(A, c.customer_id)
    assert await s.repos.sessions.get(A, sid) is not None
    assert await StorageAdapter(lambda: _same(s.repos)).delete_pii(A, TESTER)
    assert await s.repos.sessions.get(A, sid) is None


# ====================================================================== cross-business reads, every repo


async def test_rt_cross_business_reads_on_every_repo(backend: Backend) -> None:
    r, clock = backend.repos, backend.clock
    ca = await r.customers.get_or_create(A, "whatsapp", "2348031234567", phone_e164=TESTER, name="Ada")
    cb = await r.customers.get_or_create(B, "whatsapp", "2348031234567", phone_e164=TESTER, name="Bola")
    from ijoms_agent.models import SessionState

    await r.sessions.save(SessionState(business_id=A, session_id="session-a-000000001"))
    await r.orders.create(A, Order(business_id=A, order_id="ORD-ISOLATE01", status="pending_payment",
                                   mode="test", subtotal_ngn=100, total_ngn=100, customer_id=ca.customer_id,
                                   delivery={"phone": TESTER, "name": "Ada", "city": "Lagos"}))
    await r.orders.set_reference(A, "ORD-ISOLATE01", "ORD-ISOLATE01")
    ja = await r.jobs.enqueue(A, "send_followup", {"x": 1}, dedupe_key="iso")
    rid = await r.reminders.plan(A, ca.customer_id, "followup_enquiry", clock.now - timedelta(minutes=1),
                                 dedupe_key="iso")
    await r.channel_events.record(A, "whatsapp", "wamid.ISO")
    await r.message_log.log(A, direction="out", kind="text", status="sent", customer_id=ca.customer_id,
                            provider_message_id="wamid.ISO-OUT")

    # customers
    assert await r.customers.get(B, ca.customer_id) is None
    assert await r.customers.find_by_channel_user(B, "whatsapp", "2348031234567") == cb
    assert [c.customer_id for c in await r.customers.find_by_phone(B, TESTER)] == [cb.customer_id]
    await r.customers.touch_inbound(B, ca.customer_id)
    assert await r.customers.set_consent(B, ca.customer_id, reminders=True) is None
    assert await r.customers.opt_out(B, ca.customer_id) is None
    assert await r.customers.opt_in(B, ca.customer_id) is None
    assert not await r.customers.erase_pii(B, ca.customer_id)
    a_now = await r.customers.get(A, ca.customer_id)
    assert a_now == ca  # nothing above touched A's row
    # sessions
    assert await r.sessions.get(B, "session-a-000000001") is None
    await r.sessions.delete(B, "session-a-000000001")
    assert await r.sessions.get(A, "session-a-000000001") is not None
    # orders
    assert await r.orders.get(B, "ORD-ISOLATE01") is None
    assert await r.orders.get_by_reference(B, "ORD-ISOLATE01") is None
    assert await r.orders.set_reference(B, "ORD-ISOLATE01", "X") is None
    assert not await r.orders.mark_paid(B, "ORD-ISOLATE01")
    assert not await r.orders.set_status(B, "ORD-ISOLATE01", "cancelled")
    assert await r.orders.list_for_customer(B, ca.customer_id) == []
    assert await r.orders.list_since(B, clock.now - timedelta(days=1)) == []
    assert await r.orders.erase_personal_data(B, customer_id=ca.customer_id, phone_e164=TESTER) == 0
    oa = await r.orders.get(A, "ORD-ISOLATE01")
    assert oa and oa.status == "pending_payment" and oa.delivery.get("phone") == TESTER
    # jobs
    assert await r.jobs.get(B, ja.job_id) is None and await r.jobs.list(B) == []
    assert await r.jobs.claim(B, "w-b") == []
    [claimed] = await r.jobs.claim(A, "w-a")
    assert not await r.jobs.complete(B, claimed.id, claimed.claim_token or "")
    assert await r.jobs.fail(B, claimed.id, claimed.claim_token or "", "x") is None
    assert (await r.jobs.get(A, claimed.id)).status == "running"
    # reminders
    assert await r.reminders.get(B, rid) is None
    assert await r.reminders.list_for_customer(B, ca.customer_id) == []
    assert await r.reminders.list_due(B, clock.now) == []
    assert [x.id for x in await r.reminders.list_due(ALL_BUSINESSES, clock.now)] == [rid]
    assert not await r.reminders.mark_sent(B, rid, clock.now)
    assert not await r.reminders.cancel(B, rid, "x")
    assert await r.reminders.cancel_for_customer(B, ca.customer_id, "x") == 0
    assert (await r.reminders.get(A, rid)).status == "planned"
    # channel events and message log
    assert not await r.channel_events.seen(B, "whatsapp", "wamid.ISO")
    assert await r.channel_events.record(B, "whatsapp", "wamid.ISO")  # B's own namespace
    assert await r.channel_events.seen(A, "whatsapp", "wamid.ISO")
    assert not await r.message_log.update_status(B, "wamid.ISO-OUT", "read")
    assert await r.message_log.list_for_customer(B, ca.customer_id) == []
    [log] = await r.message_log.list_for_customer(A, ca.customer_id)
    assert log.status == "sent"
