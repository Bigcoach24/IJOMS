"""Follow-ups and reorder reminders: planning on events, replacement and cancellation, every pre-send
check, quiet hours, window vs template, consent capture, opt-out, dedupe, demo never sends, isolation
between businesses, and an end-to-end run through the worker (InMemory and, when set up, Postgres)."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ijoms_agent import events
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.models import (
    Business,
    HandoverView,
    OrderDraft,
    OrderItem,
    OrderRecord,
    ProductCard,
    SessionState,
    TurnResult,
)
from ijoms_agent.reminders import consent, planning, quiet, register, runtime, sender
from ijoms_agent.reminders import messages as msg
from ijoms_agent.repos import Order
from ijoms_agent.worker import HandlerRegistry, Worker
from tests.conftest_pg import *  # noqa: F403
from tests.conftest_pg import Backend

pytestmark = pytest.mark.anyio

# Importing planning registers its listeners; keep them out of other test modules' turns.
events.remove_turn_listener(planning.plan_on_turn)
events.remove_order_paid_listener(planning.plan_on_order_paid)

FIXTURE = Path(__file__).parent / "fixtures" / "businesses" / "demo"
A, B = "shop-a", "shop-b"
SERUM, SPF, MASK = "GR-SERUM-30", "GR-SPF-50", "GR-MASK-75"
TEMPLATES = {"followup_enquiry": "fu_enq_v1", "followup_unfinished_order": "fu_ord_v1",
             "reorder_reminder": "reorder_v1", "payment_link": "pay_v1", "order_paid": "paid_v1"}


# --------------------------------------------------------------------------- fixtures


def _make_business(root: Path, bid: str, mode: str = "test", **reminders: Any) -> None:
    folder = root / bid
    if not folder.exists():
        shutil.copytree(FIXTURE, folder)
        for f in folder.glob("*.json"):
            f.write_text(f.read_text(encoding="utf-8").replace('"business_id": "demo"',
                                                               f'"business_id": "{bid}"'),
                         encoding="utf-8")
    cfg = {"mode": mode, "whatsapp": {"templates": dict(TEMPLATES)},
           "reminders": {"followup_enquiry_after_h": 24, "followup_order_after_h": 6,
                         "max_followups": 1, "quiet_hours": ["21:00", "08:00"],
                         "timezone": "Africa/Lagos", **reminders}}
    (folder / "channels.json").write_text(json.dumps(cfg), encoding="utf-8")


@dataclass
class Sent:
    business_id: str
    customer_id: str
    via: str
    body: Any
    dedupe_key: str
    buttons: list[str] | None = None


@dataclass
class Result:
    sent: bool
    reason: str | None = None
    provider_message_id: str | None = None


@dataclass
class FakeMessenger:
    """Implements the OutboundMessenger Protocol; dedupes like the real one."""
    window: bool = True
    refuse: str | None = None
    sends: list[Sent] = field(default_factory=list)
    keys: set[tuple[str, str]] = field(default_factory=set)

    def _go(self, s: Sent) -> Result:
        if self.refuse:
            return Result(False, self.refuse)
        if (s.business_id, s.dedupe_key) in self.keys:
            return Result(True, "duplicate")
        self.keys.add((s.business_id, s.dedupe_key))
        self.sends.append(s)
        return Result(True, None, f"wamid.{len(self.sends)}")

    async def send_text(self, business_id, customer_id, text, buttons=None, *, dedupe_key):  # type: ignore[no-untyped-def]
        return self._go(Sent(business_id, customer_id, "text", text, dedupe_key, buttons))

    async def send_template(self, business_id, customer_id, template_key, params, *, dedupe_key):  # type: ignore[no-untyped-def]
        return self._go(Sent(business_id, customer_id, "template", (template_key, params), dedupe_key))

    async def within_window(self, business_id, customer_id):  # type: ignore[no-untyped-def]
        return self.window


@dataclass
class Env:
    be: Backend
    rt: runtime.Runtime
    m: FakeMessenger
    root: Path

    @property
    def repos(self):  # type: ignore[no-untyped-def]
        return self.be.repos

    @property
    def clock(self):  # type: ignore[no-untyped-def]
        return self.be.clock


@pytest.fixture
async def env(backend: Backend, tmp_path: Path):  # type: ignore[no-untyped-def]
    root = tmp_path / "businesses"
    root.mkdir()
    _make_business(root, A)
    _make_business(root, B)
    m = FakeMessenger()
    rt = runtime.configure(runtime.Runtime(backend.repos, JsonCatalogueRepo(root), root,
                                           clock=backend.clock, messenger=m, db=backend.db))
    events.clear_turn_listeners()
    events.clear_order_paid_listeners()
    planning.install()
    yield Env(backend, rt, m, root)
    events.clear_turn_listeners()
    events.clear_order_paid_listeners()
    runtime.reset()


def biz(env: Env, bid: str = A) -> Business:
    b = env.rt.catalogue.get_business(bid)
    assert b is not None
    return b


async def customer(env: Env, bid: str = A, wa: str = "2348031234567", *, inbound: bool = True,
                   reminders: bool = False, marketing: bool = False, name: str = "Chioma Obi"):  # type: ignore[no-untyped-def]
    c = await env.repos.customers.get_or_create(bid, "whatsapp", wa, phone_e164="+" + wa, name=name)
    if inbound:
        await env.repos.customers.touch_inbound(bid, c.customer_id, env.clock.now)
    if reminders or marketing:
        await env.repos.customers.set_consent(bid, c.customer_id, reminders=reminders or None,
                                              marketing=marketing or None)
    return await env.repos.customers.get(bid, c.customer_id)


def card(sku: str = SERUM) -> ProductCard:
    return ProductCard(sku=sku, name="Clear Balance Niacinamide Serum")


def turn(bid: str = A, n: int = 1, *, cards: list[ProductCard] | None = None,
         order: OrderDraft | None = None, record: OrderRecord | None = None,
         handover: bool = False, sid: str = "wa_session_000001") -> tuple[SessionState, TurnResult]:
    st = SessionState(business_id=bid, session_id=sid, turn_count=n, order=order)
    ho = HandoverView(reason="wants_person", summary="x", contact_label="team") if handover else None
    return st, TurnResult(reply="ok", cards=cards or [], state=st, order_record=record, handover=ho)


async def emit(env: Env, cid: str, bid: str = A, **kw: Any) -> None:
    st, res = turn(bid, **kw)
    with runtime.customer_scope(cid):
        await events.emit_turn_complete(biz(env, bid), st, res)


async def planned(env: Env, cid: str, bid: str = A):  # type: ignore[no-untyped-def]
    return [r for r in await env.repos.reminders.list_for_customer(bid, cid) if r.status == "planned"]


async def paid_order(env: Env, cid: str, oid: str = "ORD-1", skus: tuple[str, ...] = (SERUM,),
                     bid: str = A) -> Order:
    o = Order(business_id=bid, order_id=oid, status="pending_payment", mode="test", subtotal_ngn=1000,
              total_ngn=1000, items=[{"sku": s, "qty": 1} for s in skus], customer_id=cid)
    await env.repos.orders.create(bid, o)
    assert await env.repos.orders.mark_paid(bid, oid, env.clock.now)
    await events.emit_order_paid(bid, oid)
    return await env.repos.orders.get(bid, oid)  # type: ignore[return-value]


async def due_and_send(env: Env, rid: int, bid: str = A) -> str:
    return await sender.process_reminder(env.rt, bid, rid)


# --------------------------------------------------------------------------- events API


async def test_order_paid_event_api_runs_listeners_and_swallows_failures() -> None:
    events.clear_order_paid_listeners()
    seen: list[tuple[str, str]] = []

    def bad(bid: str, oid: str) -> None:
        raise ValueError("boom")

    async def good(bid: str, oid: str) -> None:
        seen.append((bid, oid))

    events.add_order_paid_listener(bad)
    events.add_order_paid_listener(good)
    events.add_order_paid_listener(good)  # once only
    assert await events.emit_order_paid(A, "ORD-1") is None
    assert seen == [(A, "ORD-1")]
    events.clear_order_paid_listeners()


# --------------------------------------------------------------------------- planning


async def test_enquiry_with_cards_plans_followup_enquiry(env: Env) -> None:
    c = await customer(env)
    await emit(env, c.customer_id, cards=[card()])
    [r] = await planned(env, c.customer_id)
    assert r.kind == "followup_enquiry" and r.sku == SERUM and r.template_name == "fu_enq_v1"
    assert r.due_at == env.clock.now + timedelta(hours=24)


async def test_enquiry_without_cards_plans_nothing(env: Env) -> None:
    c = await customer(env)
    await emit(env, c.customer_id)
    assert await planned(env, c.customer_id) == []


async def test_open_order_plans_unfinished_order_followup(env: Env) -> None:
    c = await customer(env)
    for status in ("collecting", "awaiting_confirmation"):
        order = OrderDraft(status=status, items=[OrderItem(sku=SERUM, qty=1)])  # type: ignore[arg-type]
        await emit(env, c.customer_id, n=2 if status == "collecting" else 3, order=order, cards=[card()])
        [r] = await planned(env, c.customer_id)
        assert r.kind == "followup_unfinished_order" and r.due_at == env.clock.now + timedelta(hours=6)


async def test_newer_activity_replaces_instead_of_stacking(env: Env) -> None:
    c = await customer(env)
    await emit(env, c.customer_id, n=1, cards=[card()])
    env.clock.advance(minutes=10)
    await emit(env, c.customer_id, n=2, cards=[card(SPF)])
    rows = await env.repos.reminders.list_for_customer(A, c.customer_id)
    assert [(r.status, r.cancelled_reason) for r in rows] == [
        ("cancelled", "replaced_by_newer_activity"), ("planned", None)]
    assert rows[1].sku == SPF
    await emit(env, c.customer_id, n=3)  # plain chat: pending follow-up cancelled, nothing new
    assert await planned(env, c.customer_id) == []


async def test_same_turn_twice_is_a_noop(env: Env) -> None:
    c = await customer(env)
    await emit(env, c.customer_id, n=4, cards=[card()])
    await emit(env, c.customer_id, n=4, cards=[card()])
    rows = await env.repos.reminders.list_for_customer(A, c.customer_id)
    assert [r.status for r in rows] == ["planned"]


async def test_confirmed_order_and_handover_cancel_followups(env: Env) -> None:
    c = await customer(env)
    await emit(env, c.customer_id, n=1, cards=[card()])
    await emit(env, c.customer_id, n=2, record=OrderRecord(order_id="ORD-X", mode="test",
                                                            status="pending_payment"))
    assert (await env.repos.reminders.list_for_customer(A, c.customer_id))[0].cancelled_reason == "order_confirmed"
    await emit(env, c.customer_id, n=3, cards=[card()])
    await emit(env, c.customer_id, n=4, cards=[card()], handover=True)
    assert await planned(env, c.customer_id) == []
    assert (await env.repos.reminders.list_for_customer(A, c.customer_id))[-1].cancelled_reason == "handover"


async def test_customer_resolved_from_the_confirmed_order(env: Env) -> None:
    c = await customer(env)
    await env.repos.orders.create(A, Order(business_id=A, order_id="ORD-R", status="pending_payment",
                                           mode="test", subtotal_ngn=1, total_ngn=1,
                                           customer_id=c.customer_id))
    await env.repos.reminders.plan(A, c.customer_id, "followup_enquiry", env.clock.now, dedupe_key="old")
    st, res = turn(record=OrderRecord(order_id="ORD-R", mode="test", status="pending_payment"))
    await events.emit_turn_complete(biz(env), st, res)  # no customer_scope
    assert await planned(env, c.customer_id) == []


async def test_demo_business_and_unknown_customer_plan_nothing(env: Env) -> None:
    _make_business(env.root, A, mode="demo")
    c = await customer(env)
    await emit(env, c.customer_id, cards=[card()])
    assert await planned(env, c.customer_id) == []
    _make_business(env.root, A)
    st, res = turn(cards=[card()], sid="unlinked_session_01")
    await events.emit_turn_complete(biz(env), st, res)  # nobody to plan for
    assert await env.repos.reminders.list_due(A, env.clock.now + timedelta(days=9)) == []


async def test_order_paid_plans_one_reorder_per_consumable_and_asks_consent_once(env: Env) -> None:
    c = await customer(env)
    await emit(env, c.customer_id, cards=[card()])
    o = await paid_order(env, c.customer_id, skus=(SERUM, SPF, SERUM))
    rows = await planned(env, c.customer_id)
    assert {(r.kind, r.sku, r.order_id) for r in rows} == {
        ("reorder_reminder", SERUM, "ORD-1"), ("reorder_reminder", SPF, "ORD-1")}
    due = {r.sku: r.due_at for r in rows}
    assert due[SERUM] == o.paid_at + timedelta(days=60) and due[SPF] == o.paid_at + timedelta(days=45)
    all_rows = await env.repos.reminders.list_for_customer(A, c.customer_id)
    assert all_rows[0].cancelled_reason == "order_paid"
    jobs = [j for j in await env.repos.jobs.list(A) if j.payload.get("action") == "consent_request"]
    assert len(jobs) == 1 and jobs[0].run_at > env.clock.now
    await events.emit_order_paid(A, "ORD-1")  # redelivered: nothing new
    await paid_order(env, c.customer_id, "ORD-2", skus=(SERUM,))  # second order: no second ask
    assert len([j for j in await env.repos.jobs.list(A) if j.payload.get("action")]) == 1
    rows = await planned(env, c.customer_id)
    assert sorted((r.sku, r.order_id) for r in rows) == [(SERUM, "ORD-2"), (SPF, "ORD-1")]


async def test_order_paid_ignores_unpaid_and_customerless_orders(env: Env) -> None:
    c = await customer(env)
    await env.repos.orders.create(A, Order(business_id=A, order_id="ORD-U", status="pending_payment",
                                           mode="test", subtotal_ngn=1, total_ngn=1,
                                           items=[{"sku": SERUM}], customer_id=c.customer_id))
    await events.emit_order_paid(A, "ORD-U")
    await events.emit_order_paid(A, "NO-SUCH")
    assert await planned(env, c.customer_id) == []


# --------------------------------------------------------------------------- consent


async def _ask(env: Env, cid: str) -> str:
    return await sender.process_consent_request(env.rt, A, cid)


async def test_consent_question_then_yes(env: Env) -> None:
    c = await customer(env)
    await paid_order(env, c.customer_id)
    assert await consent.handle_consent_reply(A, c.customer_id, "YES") is None  # not asked yet
    assert await _ask(env, c.customer_id) == "sent"
    s = env.m.sends[-1]
    assert s.via == "text" and "Reply YES" in s.body and "[PLACEHOLDER]" not in s.body
    assert s.buttons == ["YES", "No thanks"]
    env.clock.advance(minutes=3)
    assert await consent.handle_consent_reply(A, c.customer_id, "I want to buy more") is None
    reply = await consent.handle_consent_reply(A, c.customer_id, " Yes please! ")
    assert reply == msg.CONSENT_YES_REPLY
    got = await env.repos.customers.get(A, c.customer_id)
    assert got.consent_reminders and got.consent_updated_at == env.clock.now  # type: ignore[union-attr]
    assert await consent.handle_consent_reply(A, c.customer_id, "yes") is None  # answered already
    assert await _ask(env, c.customer_id) == "skipped:not_needed"


async def test_consent_no_cancels_pending_reorders(env: Env) -> None:
    c = await customer(env)
    await paid_order(env, c.customer_id)
    await _ask(env, c.customer_id)
    env.clock.advance(minutes=1)
    assert await consent.handle_consent_reply(A, c.customer_id, "No thanks") == msg.CONSENT_NO_REPLY
    rows = await env.repos.reminders.list_for_customer(A, c.customer_id)
    assert {r.cancelled_reason for r in rows if r.kind == "reorder_reminder"} == {"consent_declined"}


async def test_consent_reply_expires_and_ask_needs_window(env: Env) -> None:
    c = await customer(env)
    await paid_order(env, c.customer_id)
    env.m.window = False
    assert await _ask(env, c.customer_id) == "skipped:outside_window"
    env.m.window = True
    await _ask(env, c.customer_id)
    env.clock.advance(hours=73)
    assert await consent.handle_consent_reply(A, c.customer_id, "yes") is None


def test_classify_only_clear_answers() -> None:
    assert consent.classify("YES") == "yes" and consent.classify("yes o") == "yes"
    assert consent.classify("No, thank you.") == "no"
    assert consent.classify("yes I want two serums") is None and consent.classify("") is None


# --------------------------------------------------------------------------- sending + checks


async def _plan(env: Env, cid: str, kind: str, *, bid: str = A, sku: str | None = SERUM,
                order_id: str | None = None, key: str | None = None) -> int:
    rid = await env.repos.reminders.plan(bid, cid, kind, env.clock.now, sku=sku, order_id=order_id,
                                         dedupe_key=key or f"k:{kind}:{cid}:{order_id}")
    assert rid is not None
    return rid


async def _reason(env: Env, rid: int, bid: str = A) -> str | None:
    return (await env.repos.reminders.get(bid, rid)).cancelled_reason  # type: ignore[union-attr]


async def test_followup_sent_as_text_inside_window(env: Env) -> None:
    c = await customer(env)
    rid = await _plan(env, c.customer_id, "followup_enquiry")
    assert await due_and_send(env, rid) == "sent:text"
    s = env.m.sends[-1]
    assert s.body.startswith("Hi Chioma, it's Ada from") and "Clear Balance Niacinamide Serum" in s.body
    assert "STOP" in s.body and "run out" not in s.body and "₦" not in s.body
    r = await env.repos.reminders.get(A, rid)
    assert r.status == "sent" and r.sent_at == env.clock.now  # type: ignore[union-attr]


async def test_reorder_sent_as_template_outside_window(env: Env) -> None:
    c = await customer(env, reminders=True)
    o = await paid_order(env, c.customer_id)
    env.m.window = False
    [r] = await planned(env, c.customer_id)
    env.clock.now = r.due_at
    assert await due_and_send(env, r.id) == "sent:template"
    key, params = env.m.sends[-1].body
    assert key == "reorder_reminder"
    assert params == ["Chioma", "Clear Balance Niacinamide Serum", "about 9 weeks"]
    assert o.order_id == "ORD-1"


async def test_reorder_wording_is_an_invitation() -> None:
    t = msg.reorder_text("Ada Obi", "Soft Cloud Moisturiser", 60, assistant="Ada", brand="Glow")
    assert "you may be running low soon" in t and "Would you like to reorder?" in t
    for bad in ("run out", "ran out", "hurry", "only a few", "last chance", "today only", "!"):
        assert bad not in t.lower()
    assert len(t.split()) <= 70


@pytest.mark.parametrize("case", ["opted_out", "no_reminder_consent", "reordered", "order_not_paid",
                                  "customer_missing"])
async def test_reorder_checks_cancel(env: Env, case: str) -> None:
    c = await customer(env, reminders=case != "no_reminder_consent")
    await paid_order(env, c.customer_id)
    [r] = await planned(env, c.customer_id)
    if case == "opted_out":
        await env.repos.customers.opt_out(A, c.customer_id)
    if case == "reordered":
        env.clock.advance(days=1)
        await env.repos.orders.create(A, Order(business_id=A, order_id="ORD-9", status="pending_payment",
                                               mode="test", subtotal_ngn=1, total_ngn=1,
                                               items=[{"sku": SERUM}], customer_id=c.customer_id))
    if case == "order_not_paid":
        await env.repos.orders.set_status(A, "ORD-1", "cancelled", only_from=("paid",))
    if case == "customer_missing":
        r = await env.repos.reminders.get(A, await _plan(env, "C-GONE", "reorder_reminder",
                                                        order_id="ORD-1"))
    assert (await due_and_send(env, r.id)).startswith("cancelled:")  # type: ignore[union-attr]
    assert await _reason(env, r.id) == case  # type: ignore[union-attr]
    assert env.m.sends == []


async def test_followup_consent_rules(env: Env) -> None:
    c = await customer(env)  # messaged just now
    env.clock.advance(days=8)
    rid = await _plan(env, c.customer_id, "followup_enquiry")
    assert await due_and_send(env, rid) == "cancelled:no_followup_consent"
    await env.repos.customers.set_consent(A, c.customer_id, marketing=True)
    rid2 = await _plan(env, c.customer_id, "followup_enquiry", key="m")
    assert await due_and_send(env, rid2) == "sent:text"


async def test_followup_moot_after_newer_inbound_or_order(env: Env) -> None:
    c = await customer(env)
    r1 = await _plan(env, c.customer_id, "followup_enquiry", key="a")
    env.clock.advance(minutes=2)
    await env.repos.customers.touch_inbound(A, c.customer_id, env.clock.now)  # within grace
    assert await due_and_send(env, r1) == "sent:text"
    r2 = await _plan(env, c.customer_id, "followup_unfinished_order", key="b")
    env.clock.advance(hours=1)
    await env.repos.customers.touch_inbound(A, c.customer_id, env.clock.now)
    assert await due_and_send(env, r2) == "cancelled:newer_inbound"
    r3 = await _plan(env, c.customer_id, "followup_unfinished_order", key="c")
    env.clock.advance(minutes=1)
    await env.repos.orders.create(A, Order(business_id=A, order_id="ORD-N", status="pending_payment",
                                           mode="test", subtotal_ngn=1, total_ngn=1,
                                           customer_id=c.customer_id))
    assert await due_and_send(env, r3) == "cancelled:newer_order"


async def test_max_followups(env: Env) -> None:
    c = await customer(env)
    assert await due_and_send(env, await _plan(env, c.customer_id, "followup_enquiry", key="1")) == "sent:text"
    env.clock.advance(minutes=1)
    assert await due_and_send(env, await _plan(env, c.customer_id, "followup_unfinished_order",
                                               key="2")) == "cancelled:max_followups"
    env.clock.advance(minutes=10)
    await env.repos.customers.touch_inbound(A, c.customer_id, env.clock.now)  # they wrote back
    env.clock.advance(minutes=10)
    assert await due_and_send(env, await _plan(env, c.customer_id, "followup_enquiry", key="3")) == "sent:text"
    _make_business(env.root, A, max_followups=0)
    assert await due_and_send(env, await _plan(env, c.customer_id, "followup_enquiry", key="4")) == "cancelled:max_followups"


async def test_missing_template_and_demo_mode_cancel(env: Env) -> None:
    c = await customer(env)
    cfg = json.loads((env.root / A / "channels.json").read_text(encoding="utf-8"))
    cfg["whatsapp"]["templates"]["followup_enquiry"] = None
    (env.root / A / "channels.json").write_text(json.dumps(cfg), encoding="utf-8")
    assert await due_and_send(env, await _plan(env, c.customer_id, "followup_enquiry", key="t")) == "cancelled:no_template"
    _make_business(env.root, A, mode="demo")
    assert await due_and_send(env, await _plan(env, c.customer_id, "followup_enquiry", key="d")) == "cancelled:mode_demo"
    (env.root / A / "channels.json").write_text("{not json", encoding="utf-8")
    assert await due_and_send(env, await _plan(env, c.customer_id, "followup_enquiry", key="x")) == "cancelled:config_invalid"
    assert env.m.sends == []


async def test_messenger_refusal_cancels_with_reason(env: Env) -> None:
    c = await customer(env)
    env.m.refuse = "not_allow_listed"
    rid = await _plan(env, c.customer_id, "followup_enquiry")
    assert await due_and_send(env, rid) == "cancelled:not_sent:not_allow_listed"


async def test_quiet_hours_reschedule_keeps_the_send_key(env: Env) -> None:
    c = await customer(env)
    env.clock.now = datetime(2026, 11, 2, 21, 30, tzinfo=UTC)  # 22:30 in Lagos
    await env.repos.customers.touch_inbound(A, c.customer_id, env.clock.now - timedelta(hours=2))
    rid = await _plan(env, c.customer_id, "followup_enquiry")
    assert await due_and_send(env, rid) == "rescheduled"
    assert await _reason(env, rid) == "rescheduled_quiet_hours"
    [new] = await planned(env, c.customer_id)
    assert new.due_at == datetime(2026, 11, 3, 7, 0, tzinfo=UTC)  # 08:00 Lagos
    env.clock.now = new.due_at
    assert await due_and_send(env, new.id) == "sent:text"
    old = await env.repos.reminders.get(A, rid)
    assert env.m.sends[-1].dedupe_key == sender.send_key(old)  # type: ignore[arg-type]


def test_quiet_hours_helper() -> None:
    q = ("21:00", "08:00")
    lagos = lambda h, m=0: datetime(2026, 11, 2, h, m, tzinfo=UTC) - timedelta(hours=1)  # noqa: E731
    assert quiet.next_allowed(lagos(12), q) is None and quiet.next_allowed(lagos(20, 59), q) is None
    assert quiet.next_allowed(lagos(21), q) == lagos(8) + timedelta(days=1)
    assert quiet.next_allowed(lagos(3), q) == lagos(8)
    assert quiet.next_allowed(lagos(8), q) is None
    assert quiet.next_allowed(lagos(13), ("13:00", "14:00")) == lagos(14)
    assert quiet.next_allowed(lagos(3), ("00:00", "00:00")) is None
    assert quiet.next_allowed(lagos(3), q, "Not/AZone") == lagos(8)


async def test_never_sends_twice(env: Env) -> None:
    c = await customer(env)
    rid = await _plan(env, c.customer_id, "followup_enquiry")
    assert await due_and_send(env, rid) == "sent:text"
    assert await due_and_send(env, rid) == "skipped"
    r = await env.repos.reminders.get(A, rid)
    env.m.sends.clear()
    assert (await env.m.send_text(A, c.customer_id, "x", dedupe_key=sender.send_key(r))).reason == "duplicate"  # type: ignore[arg-type]


async def test_opt_out_cancels_followups_and_reminders(env: Env) -> None:
    c = await customer(env, reminders=True)
    await emit(env, c.customer_id, cards=[card()])
    await paid_order(env, c.customer_id)
    await emit(env, c.customer_id, n=5, cards=[card()])
    await env.repos.customers.opt_out(A, c.customer_id)
    for r in await planned(env, c.customer_id):
        assert await due_and_send(env, r.id) == "cancelled:opted_out"
    assert env.m.sends == []


async def test_businesses_are_isolated(env: Env) -> None:
    ca = await customer(env, A)
    cb = await customer(env, B)  # same WhatsApp number, other business
    await emit(env, ca.customer_id, A, cards=[card()])
    assert await planned(env, cb.customer_id, B) == []
    [ra] = await planned(env, ca.customer_id, A)
    assert await env.repos.reminders.get(B, ra.id) is None
    assert await sender.process_reminder(env.rt, B, ra.id) == "skipped"
    assert await consent.handle_consent_reply(B, ca.customer_id, "yes") is None


# --------------------------------------------------------------------------- worker end to end


def _worker(env: Env) -> Worker:
    w = Worker(env.repos.jobs, HandlerRegistry(), repos=env.repos, poll_interval_s=0.01,
               job_timeout_s=2.0, lease_s=5.0)
    register(w, data_dir=env.root, catalogue=env.rt.catalogue, clock=env.clock, messenger=env.m)
    return w


async def test_end_to_end_through_the_worker(env: Env) -> None:
    w = _worker(env)
    assert set(w.registry.kinds()) >= {"send_followup", "send_reminder"}
    c = await customer(env)
    await emit(env, c.customer_id, cards=[card()])
    await paid_order(env, c.customer_id)
    env.clock.advance(minutes=3)
    await w.run_schedulers()
    assert await w.run_once() == 1  # the consent question
    assert "Reply YES" in env.m.sends[-1].body
    assert await consent.handle_consent_reply(A, c.customer_id, "YES") == msg.CONSENT_YES_REPLY

    env.clock.advance(days=60)  # 10:03 Lagos time
    await env.repos.customers.touch_inbound(A, c.customer_id, env.clock.now - timedelta(days=60))
    env.m.window = False
    await w.run_schedulers()
    await w.run_schedulers()  # a second pass queues nothing new
    jobs = [j for j in await env.repos.jobs.list(A) if j.kind == "send_reminder"]
    assert len(jobs) == 2  # consent + one reorder
    assert await w.run_once() == 1
    assert env.m.sends[-1].via == "template" and env.m.sends[-1].body[0] == "reorder_reminder"
    assert [r.status for r in await env.repos.reminders.list_for_customer(A, c.customer_id)
            if r.kind == "reorder_reminder"] == ["sent"]
    await w.run_schedulers()
    assert await w.run_once() == 0
    assert w.stats["dead"] == 0


async def test_dead_job_cancels_its_reminder(env: Env) -> None:
    w = _worker(env)
    c = await customer(env)
    rid = await _plan(env, c.customer_id, "followup_enquiry")
    await w.run_schedulers()
    [job] = [j for j in await env.repos.jobs.list(A) if j.kind == "send_followup"]
    claimed = await env.repos.jobs.claim(A, "t", limit=1)
    await env.repos.jobs.fail(A, job.id, claimed[0].claim_token or "", "X", retry=False)
    await w.run_schedulers()
    assert await _reason(env, rid) == "send_failed"


@pytest.mark.postgres
async def test_postgres_session_link_resolves_the_customer(env: Env) -> None:
    if env.be.kind != "postgres":
        pytest.skip("Postgres only")
    c = await customer(env)
    st, res = turn(cards=[card()], sid="linked_session_0001")
    await env.repos.sessions.save(st)
    await env.repos.sessions.link_customer(A, st.session_id, c.customer_id, "whatsapp")
    await events.emit_turn_complete(biz(env), st, res)
    [r] = await planned(env, c.customer_id)
    assert r.kind == "followup_enquiry"
