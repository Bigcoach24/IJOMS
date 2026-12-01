"""Phase 2/3 acceptance (docs/agent/ARCHITECTURE_PHASE2_3.md section 11), items 1-11, end to end.

Every test drives the REAL web app (signed webhooks into create_app) and the REAL worker (job queue
and scheduler hooks), with Meta and Paystack mocked by httpx.MockTransport and the model by FakeLlm
(tests/phase23_stack.py). Each test runs on the InMemory repos and on Postgres (TEST_DATABASE_URL);
item 10 (restart) is Postgres only. Test names start with test_acN_ for TEST_REPORT.md.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ijoms_agent import channels_config as cc
from ijoms_agent import worker as worker_mod
from ijoms_agent.channels import commands, mapping
from ijoms_agent.channels import jobs as wa_jobs
from ijoms_agent.config import Settings
from ijoms_agent.models import ProductCard, TurnResult
from ijoms_agent.payments import runtime as pay_runtime
from ijoms_agent.payments.provider import PaymentConfigError
from ijoms_agent.repos import ALL_BUSINESSES, postgres_repos
from ijoms_agent.reminders import messages as rem_messages
from ijoms_agent.service import create_app
from ijoms_agent.testing.fake_llm import call, final
from ijoms_agent.worker import HandlerRegistry, Worker
from tests.conftest_pg import new_pg, requires_pg
from tests.phase23_stack import (
    A, B, CONTACT, KEYS, MEDIA, ORDER, ORDER_TOTAL, PID_A, PID_B, STACK_BACKENDS, STRANGER, TESTER,
    VERIFY, Stack, body_of, build_stack, channels, charge_body, paystack_sig, template_of,
    write_channels,
)
from tests.test_whatsapp_channel import webhook_event

pytestmark = pytest.mark.anyio

SERUM = "Clear Balance Niacinamide Serum"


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


async def recommend(s: Stack, mid: str = "wamid.R1", picks: list[str] | None = None) -> list[dict]:
    return await s.say("my face gets oily, which serum?", call("search_products"),
                       final("For oily skin this serum fits well.", pick_skus=picks or ["GR-SERUM-30"]),
                       mid=mid)


async def order_and_confirm(s: Stack, n: int = 1) -> str:
    """Order turn (summary with Confirm/Change), then the Confirm tap. Returns the order id."""
    sent = await s.say("2 serums please, Tolu 08031234567, 1 Allen Avenue Lagos",
                       call("update_order", **ORDER), final("Two serums to Lagos. Please check."),
                       mid=f"wamid.O{n}")
    summary = sent[-1]
    assert summary["type"] == "interactive" and f"Total: ₦{ORDER_TOTAL:,}" in body_of(summary)
    await s.say("Yes, confirm", call("confirm_simulated_order"), final("Done!", order_action="confirmed"),
                mid=f"wamid.C{n}")
    c = await s.customer()
    [order] = [o for o in await s.repos.orders.list_for_customer(A, c.customer_id)
               if o.status == "pending_payment"]
    return order.order_id


# ====================================================================== the end-to-end story


async def test_ac_story_whatsapp_to_paid_to_consent_to_reorder_reminder(s: Stack) -> None:
    # 1. WhatsApp inbound -> recommendation (reply + a card as an image message)
    sent = await recommend(s)
    assert sent[0]["type"] in ("text", "interactive") and "oily" in body_of(sent[0])
    assert sent[1]["type"] == "image" and sent[1]["image"]["link"] == f"{MEDIA}/products/GR-SERUM-30.png"
    assert "₦12,500" in sent[1]["image"]["caption"]
    cust = await s.customer()
    [fu] = [r for r in await s.repos.reminders.list_for_customer(A, cust.customer_id) if r.status == "planned"]
    assert fu.kind == "followup_enquiry"

    # 2. order -> confirm: a REAL pending_payment order, total computed by code
    oid = await order_and_confirm(s)
    order = await s.repos.orders.get(A, oid)
    assert order and order.total_ngn == ORDER_TOTAL and order.mode == "test" and order.customer_id == cust.customer_id
    assert all(r.status != "planned" for r in await s.repos.reminders.list_for_customer(A, cust.customer_id))

    # 3. payment link: Paystack initialised with the STORED total in kobo, link sent in the window
    [init] = s.paystack.calls("/transaction/initialize")
    assert init.headers["authorization"] == f"Bearer {KEYS[A]}"
    assert s.paystack.paid_amounts[oid] == ORDER_TOTAL * 100
    link_msg = s.sent_to(TESTER)[-1]
    assert link_msg["type"] == "text" and f"https://checkout.paystack.com/{oid.lower()}" in body_of(link_msg)
    assert "TEST payment" in body_of(link_msg)
    assert (await s.repos.orders.get(A, oid)).paystack_reference == oid

    # 4. signed webhook -> verify -> paid (exactly once)
    s.clock.advance(minutes=5)
    r = await s.post_paystack(charge_body(A, oid))
    assert (r.status_code, r.json()["result"]) == (200, "paid")
    assert s.paystack.calls(f"/transaction/verify/{oid}")
    assert (await s.repos.orders.get(A, oid)).status == "paid" and s.paid_events == [(A, oid)]
    planned = [r for r in await s.repos.reminders.list_for_customer(A, cust.customer_id) if r.status == "planned"]
    assert [(r.kind, r.sku) for r in planned] == [("reorder_reminder", "GR-SERUM-30")]
    assert planned[0].due_at == (await s.repos.orders.get(A, oid)).paid_at + timedelta(days=60)
    await s.drain()
    paid_msg = s.sent_to(TESTER)[-1]
    assert f"payment of ₦{ORDER_TOTAL:,}" in body_of(paid_msg) and "TEST" in body_of(paid_msg)
    # the business is told too: its contact has not written in, so the handover_alert template
    name, params = template_of(s.sent_to(CONTACT)[-1])
    assert name == "handover_alert_v1" and oid in params[0] and "paid" in params[0]

    # 5. consent question, two minutes after payment, with YES / No thanks buttons
    s.clock.advance(minutes=3)
    await s.drain()
    question = s.sent_to(TESTER)[-1]
    assert question["type"] == "interactive" and "restock" in body_of(question)
    assert [b["reply"]["title"] for b in question["interactive"]["action"]["buttons"]] == ["YES", "No thanks"]

    # 6. YES (no model call) -> consent stored
    sent = await s.say("YES", mid="wamid.Y")
    assert body_of(sent[-1]) == rem_messages.CONSENT_YES_REPLY
    c = await s.customer()
    assert c.consent_reminders and c.consent_updated_at is not None

    # 7. time advanced to the due date: the reminder is sent with the right template and params
    due = planned[0].due_at
    s.clock.now = due + timedelta(minutes=1)
    before = len(s.sent_to(TESTER))
    await s.drain()
    [reminder] = s.sent_to(TESTER)[before:]
    assert reminder["type"] == "template"  # 60 days after the last message: outside the window
    name, params = template_of(reminder)
    assert name == "reorder_reminder_v1" and params == ["Tolu", SERUM, "about 9 weeks"]
    assert reminder["template"]["language"] == {"code": "en"}
    [row] = [r for r in await s.repos.reminders.list_for_customer(A, c.customer_id) if r.kind == "reorder_reminder"]
    assert row.status == "sent"
    await s.drain()  # nothing is sent twice
    assert len(s.sent_to(TESTER)) == before + 1


# ====================================================================== AC1 webhook basics


async def test_ac1_verify_handshake_bad_signature_and_duplicates(s: Stack) -> None:
    ok = await s.get("/v1/channels/whatsapp/webhook", **{"hub.mode": "subscribe",
                                                         "hub.verify_token": VERIFY, "hub.challenge": "777"})
    bad = await s.get("/v1/channels/whatsapp/webhook", **{"hub.mode": "subscribe",
                                                          "hub.verify_token": "wrong", "hub.challenge": "777"})
    assert (ok.status_code, ok.text) == (200, "777") and bad.status_code == 403
    ev = webhook_event(PID_A, messages=[msg("hello", "wamid.D1")])
    body = b'{"forged": 1}'
    assert (await s.post_whatsapp(ev, sig="sha256=" + "0" * 64)).status_code == 401
    assert (await s.post_whatsapp(ev, sig=None)).status_code == 401
    assert (await s.post_whatsapp(body, sig="sha256=deadbeef")).status_code == 401
    assert await s.repos.jobs.list(A) == []
    s.fake.add(final("Hello!"))
    for _ in range(3):  # Meta retries the same delivery
        assert (await s.post_whatsapp(ev)).status_code == 200
    await s.drain()
    assert len(await s.repos.jobs.list(A)) == 1 and len(s.sent_to(TESTER)) == 1
    assert s.fake.remaining == 0


# ====================================================================== AC2 reply via the Graph client


async def test_ac2_text_gets_engine_reply_with_cards_as_images_or_a_list(s: Stack) -> None:
    sent = await recommend(s, picks=["GR-SERUM-30", "GR-CLEANSE-150"])
    assert [m["type"] for m in sent][1:] == ["image", "image"] and sent[0]["type"] != "template"
    assert s.graph.urls[0].endswith(f"/{PID_A}/messages") and s.graph.auth[0] == f"Bearer tok-{A}-SECRET"
    # The engine shows at most 3 cards (engine.MAX_CARDS), so a real turn never has more than 3: four
    # picks become reply + 3 images. The >3 interactive-list mapping is reachable only by mapping.render.
    four = ["GR-SERUM-30", "GR-CLEANSE-150", "GR-MOIST-50", "GR-SPF-50"]
    sent = await s.say("show me a full routine", call("search_products"),
                       final("Here is a simple routine.", pick_skus=four), mid="wamid.R2")
    assert [m["type"] for m in sent][1:] == ["image", "image", "image"]
    st = await s.repos.sessions.get(A, wa_jobs.session_id_for(A, (await s.customer()).customer_id))
    cards = [ProductCard(sku=p.sku, name=p.name, size=p.size, price_ngn=p.price_ngn, image=p.image)
             for p in (s.catalogue.get_product(A, k) for k in four) if p]
    [lst] = mapping.render(TurnResult(reply="Routine", cards=cards, state=st), "test", s.settings)
    assert lst["type"] == "interactive" and lst["interactive"]["type"] == "list"
    rows = lst["interactive"]["action"]["sections"][0]["rows"]
    assert len(rows) == 4 and "₦12,500" in rows[0]["description"]


# ====================================================================== AC3 allow-list and demo


async def test_ac3_test_mode_never_sends_to_a_non_allow_listed_number(s: Stack) -> None:
    assert await s.say("hello", mid="wamid.S1", phone=STRANGER) == []  # no model step either
    assert s.graph.calls == 0
    assert await s.repos.customers.find_by_channel_user(A, "whatsapp", STRANGER.lstrip("+")) is None
    c = await s.repos.customers.get_or_create(A, "whatsapp", STRANGER.lstrip("+"), phone_e164=STRANGER)
    await s.repos.customers.touch_inbound(A, c.customer_id)
    for r in (await s.messenger.send_text(A, c.customer_id, "x", dedupe_key="k1"),
              await s.messenger.send_template(A, c.customer_id, "order_paid", ["x"], dedupe_key="k2"),
              await s.messenger.notify_number(A, STRANGER, "x", dedupe_key="k3")):
        assert (r.sent, r.reason) == (False, "not_allow_listed")
    assert s.graph.calls == 0


async def test_ac3_demo_business_never_receives_or_sends_whatsapp(s: Stack) -> None:
    write_channels(s.root, A, channels("demo", PID_A))
    r = await s.post_whatsapp(webhook_event(PID_A, messages=[msg("hello", "wamid.DM")]))
    assert r.status_code == 200 and await s.repos.jobs.list(A) == []
    c = await s.repos.customers.get_or_create(A, "whatsapp", TESTER.lstrip("+"), phone_e164=TESTER)
    await s.repos.customers.touch_inbound(A, c.customer_id)
    for res in (await s.messenger.send_text(A, c.customer_id, "x", dedupe_key="d1"),
                await s.messenger.send_template(A, c.customer_id, "order_paid", [], dedupe_key="d2"),
                await s.messenger.notify_number(A, CONTACT, "x", dedupe_key="d3")):
        assert (res.sent, res.reason) == (False, "demo_business")
    with pytest.raises(PaymentConfigError):
        pay_runtime.get_runtime().provider_for(A, cc.load_channels(A, s.root))
    # a job that was already queued before the switch is dropped by the worker, not answered
    await s.repos.jobs.enqueue(A, "inbound_message", {"wa_id": TESTER.lstrip("+"), "message_id": "wamid.Q",
                                                      "kind": "text", "text": "hi"}, dedupe_key="wa:wamid.Q")
    await s.drain()
    assert s.graph.calls == 0 and s.paystack.requests == []


# ====================================================================== AC4 24-hour window


async def test_ac4_inside_the_window_free_text_outside_only_templates(s: Stack) -> None:
    sent = await recommend(s)
    assert sent[0]["type"] in ("text", "interactive")  # free-form inside the window
    c = await s.customer()
    s.clock.advance(hours=25)
    r = await s.messenger.send_text(A, c.customer_id, "hello again", dedupe_key="late")
    assert (r.sent, r.reason) == (False, "outside_window")
    before = len(s.sent_to(TESTER))
    await s.drain()  # the enquiry follow-up is due now: it must go as the approved template
    [fu] = s.sent_to(TESTER)[before:]
    assert template_of(fu) == ("followup_enquiry_v1", ["Tolu", SERUM])
    sent = await s.say("thanks, one question", final("Of course, ask away."), mid="wamid.W2")
    assert sent and all(m["type"] in ("text", "interactive") for m in sent)  # wrote again: free-form


# ====================================================================== AC5 STOP / START


async def test_ac5_stop_opts_out_cancels_and_start_resubscribes(s: Stack) -> None:
    await recommend(s)
    c = await s.customer()
    await s.repos.reminders.plan(A, c.customer_id, "reorder_reminder", s.clock.now + timedelta(days=2),
                                 sku="GR-SERUM-30", dedupe_key="rr-manual")
    await s.repos.customers.set_consent(A, c.customer_id, reminders=True)
    sent = await s.say("STOP", mid="wamid.STOP")  # no model step: handled by code
    assert body_of(sent[-1]) == commands.STOP_REPLY
    c = await s.customer()
    assert c.opted_out and not c.consent_reminders
    rows = await s.repos.reminders.list_for_customer(A, c.customer_id)
    assert rows and all(r.status == "cancelled" and r.cancelled_reason == "opted_out" for r in rows)
    before = len(s.sent_to(TESTER))
    s.clock.advance(days=3)
    await s.drain()
    assert len(s.sent_to(TESTER)) == before  # nothing sent after STOP
    sent = await s.say("START", mid="wamid.START")
    assert body_of(sent[-1]) == commands.START_REPLY
    c = await s.customer()
    assert not c.opted_out and c.consent_reminders


# ====================================================================== AC6 planned, re-checked, quiet hours


def lagos(h: int, m: int = 0, day: int = 2) -> datetime:
    return datetime(2026, 11, day, h - 1, m, tzinfo=UTC)  # Lagos is UTC+1 all year


async def test_ac6_followup_in_quiet_hours_moves_to_08_00_then_sends(s: Stack) -> None:
    s.clock.now = lagos(20, 30, day=1)  # enquiry at 20:30 Lagos: follow-up due 20:30 next day (quiet)
    await recommend(s)
    c = await s.customer()
    [fu] = [r for r in await s.repos.reminders.list_for_customer(A, c.customer_id) if r.status == "planned"]
    assert fu.due_at == lagos(20, 30, day=2)
    s.clock.now = lagos(21, 0, day=2)
    # inside the window still? 24.5 h later: no, so it would be a template; quiet hours first
    before = len(s.sent_to(TESTER))
    await s.drain()
    assert len(s.sent_to(TESTER)) == before
    rows = await s.repos.reminders.list_for_customer(A, c.customer_id)
    assert {r.cancelled_reason for r in rows if r.status == "cancelled"} >= {"rescheduled_quiet_hours"}
    [moved] = [r for r in rows if r.status == "planned"]
    assert moved.due_at == lagos(8, 0, day=3)
    s.clock.now = lagos(8, 0, day=3)
    await s.drain()
    [sent] = s.sent_to(TESTER)[before:]
    assert template_of(sent)[0] == "followup_enquiry_v1"


async def test_ac6_rechecks_cancel_instead_of_send(s: Stack) -> None:
    await recommend(s)
    c = await s.customer()
    # reorder reminder whose source order was never paid: cancelled at send time
    await s.repos.customers.set_consent(A, c.customer_id, reminders=True)
    rid = await s.repos.reminders.plan(A, c.customer_id, "reorder_reminder", s.clock.now + timedelta(hours=1),
                                       sku="GR-SERUM-30", dedupe_key="rr-x")
    # the enquiry follow-up becomes moot when the customer writes again (replaced, never stacked)
    await s.say("actually, what about sunscreen?", final("Sure, here is what we have."), mid="wamid.N2")
    s.clock.advance(hours=30)
    before = len(s.sent_to(TESTER))
    await s.drain()
    assert s.sent_to(TESTER)[before:] == []
    rows = {r.id: r for r in await s.repos.reminders.list_for_customer(A, c.customer_id)}
    assert rows[rid].status == "cancelled" and rows[rid].cancelled_reason == "order_not_paid"
    assert all(r.status == "cancelled" for r in rows.values())


async def test_ac6_max_followups_and_followup_without_recent_contact(s: Stack) -> None:
    await recommend(s)
    c = await s.customer()
    s.clock.advance(hours=25)
    await s.drain()  # first follow-up sent
    rid = await s.repos.reminders.plan(A, c.customer_id, "followup_enquiry", s.clock.now,
                                       sku="GR-SERUM-30", dedupe_key="fu-2")
    await s.drain()
    assert (await s.repos.reminders.get(A, rid)).cancelled_reason == "max_followups"
    s.clock.advance(days=8)  # no inbound for 8 days and no marketing consent
    rid = await s.repos.reminders.plan(A, c.customer_id, "followup_enquiry", s.clock.now, dedupe_key="fu-3")
    await s.drain()
    assert (await s.repos.reminders.get(A, rid)).cancelled_reason == "no_followup_consent"


# ====================================================================== AC7 Paystack


async def test_ac7_paid_exactly_once_and_bad_webhooks_never_mark_paid(s: Stack) -> None:
    await recommend(s)
    oid = await order_and_confirm(s)
    good = charge_body(A, oid)
    # wrong signature, signature by the other business's key, unsigned: 401, nothing changes
    assert (await s.post_paystack(good, sig="0" * 128)).status_code == 401
    assert (await s.post_paystack(good, sig=None)).status_code == 401
    assert (await s.post_paystack(good, sig=paystack_sig(good, B))).json()["result"] == "ignored_business_mismatch"
    # wrong reference (signed, but no such order)
    assert (await s.post_paystack(charge_body(A, "ORD-NOPE000000"))).json()["result"] == "ignored_unknown_reference"
    # wrong amount at Paystack's verify: handed over, not paid
    s.paystack.verify[oid] = {"amount": ORDER_TOTAL * 100 - 100}
    r = await s.post_paystack(good)
    assert r.json()["result"] == "handover"
    s.paystack.verify[oid] = {"reference": "ORD-OTHER00000"}
    assert (await s.post_paystack(good)).json()["result"] == "handover"
    assert (await s.repos.orders.get(A, oid)).status == "pending_payment" and s.paid_events == []
    # the real one
    s.paystack.verify.pop(oid)
    assert (await s.post_paystack(good)).json()["result"] == "paid"
    assert (await s.post_paystack(good)).json()["result"] == "duplicate"
    await s.drain()
    assert s.paid_events == [(A, oid)]
    paid_msgs = [m for m in s.sent_to(TESTER) if "we've received your payment" in body_of(m)]
    assert len(paid_msgs) == 1


async def test_ac7_unpaid_order_expires_after_24h_with_a_note(s: Stack) -> None:
    await recommend(s)
    oid = await order_and_confirm(s)
    s.clock.advance(hours=24, minutes=1)
    before = len(s.sent_to(TESTER))
    await s.drain()
    assert (await s.repos.orders.get(A, oid)).status == "expired"
    [note] = s.sent_to(TESTER)[before:]
    assert template_of(note) == ("order_expired_v1", [oid])  # outside the window: optional template
    r = await s.post_paystack(charge_body(A, oid))  # a late payment never revives it
    assert r.json()["result"] == "handover" and (await s.repos.orders.get(A, oid)).status == "expired"


# ====================================================================== AC8 isolation


async def test_ac8_business_a_data_never_appears_for_b(s: Stack) -> None:
    await recommend(s)
    oid = await order_and_confirm(s)
    await s.say("hello B", final("Hello from B."), mid="wamid.B1", bid=B)
    ca, cb = await s.customer(A), await s.customer(B)
    assert ca.customer_id != cb.customer_id
    # same phone, two businesses: two customers, two sessions, nothing shared
    r = s.repos
    assert await r.customers.get(B, ca.customer_id) is None
    assert await r.customers.find_by_phone(B, TESTER) == [cb]
    sid_a = wa_jobs.session_id_for(A, ca.customer_id)
    assert await r.sessions.get(B, sid_a) is None and await r.sessions.get(A, sid_a) is not None
    assert await r.orders.get(B, oid) is None and await r.orders.get_by_reference(B, oid) is None
    assert await r.orders.list_for_customer(B, ca.customer_id) == []
    assert all(j.business_id == B for j in await r.jobs.list(B))
    assert {j.business_id for j in await r.jobs.list(A)} == {A}
    for j in await r.jobs.list(A):
        assert await r.jobs.get(B, j.id) is None
    assert await r.reminders.list_for_customer(B, ca.customer_id) == []
    assert await r.message_log.list_for_customer(B, ca.customer_id) == []
    assert not await r.channel_events.seen(B, "whatsapp", "wamid.R1")
    assert await r.channel_events.seen(A, "whatsapp", "wamid.R1")
    assert await r.jobs.claim(B, "w") == []  # nothing due for B; A's queue is not B's
    # Paystack: A's order paid by a body signed with B's key, with or without B's metadata
    body = charge_body(B, oid)
    assert (await s.post_paystack(body, bid=B)).json()["result"] == "ignored_unknown_reference"
    body = charge_body(A, oid, meta={})
    assert (await s.post_paystack(body, bid=B)).json()["result"] == "ignored_unknown_reference"
    assert (await r.orders.get(A, oid)).status == "pending_payment"
    # WhatsApp: B's phone number id routes to B only, with B's token
    assert {u.split("/")[-2] for u in s.graph.urls} == {PID_A, PID_B}
    b_calls = [a for u, a in zip(s.graph.urls, s.graph.auth) if f"/{PID_B}/" in u]
    assert b_calls and set(b_calls) == {f"Bearer tok-{B}-SECRET"}


# ====================================================================== AC9 live refuses


@pytest.mark.parametrize("problem", ["test_key", "no_approval", "missing_template", "no_handover_alert"])
async def test_ac9_live_refuses_to_start_with_test_keys_or_missing_approvals(
        s: Stack, problem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_channels_config import _add_policy_texts

    cfg = channels("live", PID_A, live_approved_by="Ada", live_approved_at="2026-11-30T10:00:00Z")
    _add_policy_texts(s.root, A)
    monkeypatch.setenv(cc.paystack_secret_env(A), "sk_live_aaaaaaaaaaaaaaaaaaaa")
    write_channels(s.root, A, cfg)
    assert cc.assert_startable(A, data_dir=s.root).mode == "live"  # the ready baseline starts
    if problem == "test_key":
        monkeypatch.setenv(cc.paystack_secret_env(A), KEYS[A])
    elif problem == "no_approval":
        write_channels(s.root, A, {**cfg, "live_approved_by": None, "live_approved_at": None})
    elif problem == "missing_template":
        cfg["whatsapp"]["templates"]["reorder_reminder"] = None
        write_channels(s.root, A, cfg)
    else:
        del cfg["whatsapp"]["templates"]["handover_alert"]
        write_channels(s.root, A, cfg)
    with pytest.raises(cc.StartupRefused):
        create_app(s.settings, configure_logging=False)
    pg = Settings(data_dir=s.root, store="postgres", database_url="postgresql://u:p@127.0.0.1:1/none")
    monkeypatch.setattr(worker_mod, "setup_logging", lambda *_: None)  # keep the test run's logging as is
    assert await worker_mod.amain(pg) == 2  # the worker refuses before touching the database


# ====================================================================== AC10 restart (Postgres)


@pytest.mark.postgres
@requires_pg
@pytest.mark.parametrize("s", ["postgres"], indirect=True)
async def test_ac10_restart_keeps_sessions_orders_jobs_and_never_runs_a_job_twice(s: Stack) -> None:
    await recommend(s)
    oid = await order_and_confirm(s)
    c = await s.customer()
    sid = wa_jobs.session_id_for(A, c.customer_id)
    # a pending job (the 24 h expiry) and a pending reminder exist now
    pending = await s.repos.jobs.list(A, "queued")
    assert any(j.payload.get("action") == "expire" for j in pending)

    # "restart": a brand-new pool and brand-new repos on the same database
    db2 = await new_pg()
    try:
        r2 = postgres_repos(db2, s.settings, s.clock)
        state = await r2.sessions.get(A, sid)
        assert state is not None and state.turn_count == 3 and state.order is not None
        o = await r2.orders.get(A, oid)
        assert o and o.status == "pending_payment" and o.total_ngn == ORDER_TOTAL
        assert [j.id for j in await r2.jobs.list(A, "queued")] == [j.id for j in pending]

        # a worker crashes mid-job: its lease runs out, another worker takes it, the first is "lost"
        s.clock.advance(hours=24, minutes=1)
        [job] = await r2.jobs.claim(ALL_BUSINESSES, "crashed-worker", limit=1, lease_s=20)
        s.clock.advance(seconds=21)
        w2 = Worker(r2.jobs, s.worker.registry, repos=r2, job_timeout_s=10, lease_s=20)
        assert await w2.run_once() == 1
        assert (await r2.jobs.get(A, job.id)).status == "done"
        assert not await r2.jobs.complete(A, job.id, job.claim_token or "")  # the crashed one cannot finish it
        assert await w2.run_once() == 0  # done jobs are never claimed again
        assert (await r2.orders.get(A, oid)).status == "expired"
        notes = [m for m in s.sent_to(TESTER)
                 if m["type"] == "template" and template_of(m)[0] == "order_expired_v1"]
        assert len(notes) == 1
    finally:
        await db2.close()


@pytest.mark.postgres
@requires_pg
@pytest.mark.parametrize("s", ["postgres"], indirect=True)
async def test_ac10_two_workers_racing_claim_each_job_once(s: Stack) -> None:
    for i in range(20):
        await s.repos.jobs.enqueue(A if i % 2 else B, "payment_confirmation",
                                   {"action": "expire", "order_id": f"ORD-RACE{i:06d}"}, dedupe_key=f"race{i}")
    db2 = await new_pg()
    try:
        r2 = postgres_repos(db2, s.settings, s.clock)
        got = await asyncio.gather(*(repo.jobs.claim(ALL_BUSINESSES, f"w{n}", limit=20)
                                     for n, repo in enumerate((s.repos, r2, s.repos, r2))))
        ids = [j.id for batch in got for j in batch]
        assert len(ids) == 20 and len(set(ids)) == 20
    finally:
        await db2.close()


# ====================================================================== AC11 website demo


async def test_ac11_website_demo_unchanged_with_simulated_reminder_preview(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    from evals.harness import ORDER_ALL, Harness
    from ijoms_agent import engine

    monkeypatch.setattr(engine, "RETRY_BACKOFF_S", 0)
    h = Harness.build(tmp_path)
    async with h.client() as c:
        await h.chat(c, "I want the serum", call("update_order", **ORDER_ALL), final("Please check the summary."))
        d, _ = await h.chat(c, "yes, confirm", call("confirm_simulated_order"),
                            final("Done!", order_action="confirmed"))
    assert d["simulated"] is True and d["order"]["status"] == "confirmed_simulated"
    assert "simulation only" in d["reply"] and d["order"]["simulated_order_id"].startswith("SIM-")
    p = d["reminder_preview"]
    assert p and p["days"] >= 1 and "may be running low" in p["message"]
    assert not (h.data_dir / "demo" / "channels.json").exists()  # still demo: no channels.json


def test_ac11_phase1_suite_is_part_of_this_run() -> None:
    """Item 11's "all Phase 1 tests still pass" is the rest of this suite (test_acceptance_core,
    test_acceptance_redteam, test_service_api, ...). This guard fails if they were removed."""
    here = Path(__file__).parent
    for name in ("test_acceptance_core.py", "test_acceptance_redteam.py", "test_acceptance_bugs.py",
                 "test_service_api.py", "test_core_engine.py", "test_core_safety.py"):
        assert (here / name).is_file(), name

