"""Paystack payments (architecture Phase 2/3 section 8): provider, link, webhook, expiry, isolation.

All HTTP is mocked with ``httpx.MockTransport``; the messenger and the handover contact are fakes.
Runs on the InMemory repos; tests/test_payments_postgres.py repeats the end-to-end path on Postgres.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ijoms_agent import admin, events, plugins
from ijoms_agent import channels_config as cc
from ijoms_agent.channels.outbound import SendResult
from ijoms_agent.config import Settings
from ijoms_agent.models import Business, OrderRecord, SessionState, TurnResult
from ijoms_agent.payments import flow, jobs as pay_jobs, runtime as pay_runtime
from ijoms_agent.payments.provider import (
    PaymentConfigError,
    PaymentProviderError,
    PaystackProvider,
    check_key_for_mode,
    naira_to_kobo,
)
from ijoms_agent.payments.webhook import router
from ijoms_agent.repos import Order, Repos, memory_repos
from ijoms_agent.webhooks import WebhookRejected, signature_hex
from ijoms_agent.worker import Worker
from tests.conftest_pg import FakeClock

pytestmark = pytest.mark.anyio

A, B = "shop-a", "shop-b"
KEYS = {A: "sk_test_aaaaaaaaaaaaaaaa", B: "sk_test_bbbbbbbbbbbbbbbb"}
TOTAL = 29500


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --------------------------------------------------------------------------- fakes


class FakePaystack:
    """Answers /transaction/initialize and /transaction/verify/<ref>; records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.verify: dict[str, dict[str, Any]] = {}  # reference -> data override
        self.fail_with: list[int] = []  # status codes to answer before succeeding
        self.paid_amounts: dict[str, int] = {}  # reference -> kobo initialised

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_with:
            return httpx.Response(self.fail_with.pop(0), json={"status": False})
        if request.url.path == "/transaction/initialize":
            body = json.loads(request.content)
            self.paid_amounts[body["reference"]] = body["amount"]
            return httpx.Response(200, json={"status": True, "data": {
                "authorization_url": f"https://checkout.paystack.com/{body['reference'].lower()}",
                "access_code": "ac", "reference": body["reference"]}})
        if request.url.path.startswith("/transaction/verify/"):
            ref = request.url.path.rsplit("/", 1)[1]
            data = {"status": "success", "reference": ref, "amount": self.paid_amounts.get(ref, 0),
                    "currency": "NGN", "paid_at": "2026-11-01T10:00:00.000Z",
                    "metadata": {"business_id": "x"}}
            data.update(self.verify.get(ref, {}))
            return httpx.Response(200, json={"status": True, "data": data})
        return httpx.Response(404, json={"status": False})

    def calls(self, path_prefix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.startswith(path_prefix)]


@dataclass
class FakeMessenger:
    inside: bool = True
    sent: list[tuple[str, ...]] = field(default_factory=list)
    keys: set[str] = field(default_factory=set)

    async def within_window(self, business_id: str, customer_id: str) -> bool:
        return self.inside

    async def send_text(self, business_id: str, customer_id: str, text: str,
                        buttons: list[str] | None = None, *, dedupe_key: str) -> SendResult:
        if dedupe_key in self.keys:
            return SendResult(True, "duplicate", None)
        self.keys.add(dedupe_key)
        self.sent.append(("text", business_id, customer_id, text))
        return SendResult(True, None, "wamid.1")

    async def send_template(self, business_id: str, customer_id: str, template_key: str,
                            params: list[str], *, dedupe_key: str) -> SendResult:
        if dedupe_key in self.keys:
            return SendResult(True, "duplicate", None)
        self.keys.add(dedupe_key)
        self.sent.append(("template", business_id, customer_id, template_key, *params))
        return SendResult(True, None, "wamid.2")


@dataclass
class Env:
    rt: pay_runtime.PaymentsRuntime
    repos: Repos
    clock: FakeClock
    paystack: FakePaystack
    messenger: FakeMessenger
    handovers: list[tuple[str, str, str]]
    data_dir: Path
    paid_events: list[tuple[str, str]]


def write_channels(data_dir: Path, bid: str, mode: str = "test", enabled: bool = True,
                   callback: str | None = None) -> None:
    cfg = cc.ChannelsConfig.model_validate({
        "mode": mode,
        "paystack": {"enabled": enabled,
                     "callback_url": callback or f"https://{bid}.example.ng/paid"},
        "handover": {"whatsapp_notify_e164": "+2348030000000"}})
    cc.save_channels(bid, cfg, data_dir)


def make_env(tmp_path: Path, repos: Repos | None = None, clock: FakeClock | None = None) -> Env:
    data_dir = tmp_path / "businesses"
    for bid in (A, B):
        write_channels(data_dir, bid)
    clock = clock or FakeClock()
    settings = Settings(data_dir=data_dir, paystack_backoff_s=0, worker_backoff_base_s=1)
    repos = repos or memory_repos(settings, clock)
    paystack = FakePaystack()
    messenger = FakeMessenger()
    handovers: list[tuple[str, str, str]] = []

    async def handover(bid: str, text: str, key: str) -> None:
        handovers.append((bid, text, key))

    rt = pay_runtime.PaymentsRuntime(
        settings=settings, repos=repos, environ={f"PAYSTACK_SECRET__{cc.env_suffix(b)}": k
                                                 for b, k in KEYS.items()},
        transport=httpx.MockTransport(paystack.handler), messengers={"whatsapp": messenger},
        handover=handover, clock=clock)
    pay_runtime.configure(rt)
    return Env(rt, repos, clock, paystack, messenger, handovers, data_dir, [])


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = make_env(tmp_path)

    async def on_paid(bid: str, oid: str) -> None:
        e.paid_events.append((bid, oid))

    events.clear_order_paid_listeners()
    events.add_order_paid_listener(on_paid)
    yield e
    events.clear_order_paid_listeners()
    pay_runtime.reset()


async def new_order(e: Env, bid: str = A, oid: str = "ORD-AAAAAAAAAA", total: int = TOTAL,
                    mode: str = "test") -> Order:
    cust = await e.repos.customers.get_or_create(bid, "whatsapp", "2348031234567",
                                                 phone_e164="+2348031234567")
    return await e.repos.orders.create(bid, Order(
        business_id=bid, order_id=oid, status="pending_payment", mode=mode, subtotal_ngn=total - 4500,
        delivery_fee_ngn=4500, total_ngn=total, items=[{"sku": "X", "qty": 1}],
        customer_id=cust.customer_id, session_id="s-1"))


def turn_result(bid: str, oid: str, status: str = "pending_payment", mode: str = "test") -> tuple:
    business = Business(business_id=bid, brand_name="B", assistant_name="Ada", tone="warm",
                        description="d", greeting="g", disclaimer="x", handover_contact_label="team")
    state = SessionState(business_id=bid, session_id="pay-session-00000001")
    res = TurnResult(reply="ok", state=state,
                     order_record=OrderRecord(order_id=oid, mode=mode, status=status, total_ngn=TOTAL))
    return business, state, res


async def run_jobs(e: Env) -> Worker:
    w = Worker(e.repos.jobs, repos=e.repos, job_timeout_s=5, lease_s=10)
    pay_jobs.register(w)
    while await w.run_once():
        pass
    return w


async def order_to_link(e: Env, bid: str = A, oid: str = "ORD-AAAAAAAAAA") -> Order:
    await new_order(e, bid, oid)
    await flow.on_turn(*turn_result(bid, oid))
    await run_jobs(e)
    o = await e.repos.orders.get(bid, oid)
    assert o is not None
    return o


def charge_event(bid: str, ref: str, *, event: str = "charge.success", amount: int = TOTAL * 100,
                 meta: dict[str, Any] | None = None) -> bytes:
    return json.dumps({"event": event, "data": {
        "reference": ref, "amount": amount, "currency": "NGN", "status": "success",
        "metadata": meta if meta is not None else {"business_id": bid, "order_id": ref}}}).encode()


def app() -> FastAPI:
    a = FastAPI()
    a.include_router(router)

    @a.exception_handler(WebhookRejected)
    async def _rej(_: Request, exc: WebhookRejected) -> JSONResponse:
        return JSONResponse({"error": "rejected"}, status_code=exc.status)

    return a


async def post(body: bytes, signature: str | None) -> httpx.Response:
    headers = {"content-type": "application/json"}
    if signature is not None:
        headers["x-paystack-signature"] = signature
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://t") as c:
        return await c.post("/v1/payments/paystack/webhook", content=body, headers=headers)


def sign(body: bytes, bid: str = A) -> str:
    return signature_hex(body, KEYS[bid], "sha512")


# --------------------------------------------------------------------------- provider


def test_kobo_maths() -> None:
    assert naira_to_kobo(29500) == 2_950_000
    assert naira_to_kobo(1) == 100
    for bad in (0, -5, 12.5, "100", True, None):
        with pytest.raises(PaymentProviderError):
            naira_to_kobo(bad)


@pytest.mark.parametrize(("key", "mode", "ok"), [
    ("sk_test_x", "test", True), ("sk_live_x", "live", True), ("sk_live_x", "test", False),
    ("sk_test_x", "live", False), ("", "test", False), ("pk_test_x", "test", False),
    ("sk_test_x", "demo", False)])
def test_mode_key_enforcement(key: str, mode: str, ok: bool) -> None:
    if ok:
        assert check_key_for_mode(key, mode) == key
        PaystackProvider(key, mode)
    else:
        with pytest.raises(PaymentConfigError):
            PaystackProvider(key, mode)


async def test_key_is_asserted_again_at_call_time() -> None:
    calls: list[httpx.Request] = []
    p = PaystackProvider("sk_test_x", "test", transport=httpx.MockTransport(
        lambda r: calls.append(r) or httpx.Response(200, json={"status": True, "data": {}})))
    p.mode = "live"  # tampered after construction
    with pytest.raises(PaymentConfigError):
        await p.verify("ORD-1")
    assert calls == []
    assert "sk_test_x" not in repr(p)


async def test_retries_on_5xx_and_429_then_succeeds_and_gives_up() -> None:
    fake = FakePaystack()
    fake.fail_with = [503, 429]
    fake.paid_amounts["R1"] = 100
    p = PaystackProvider("sk_test_x", "test", backoff_s=0, transport=httpx.MockTransport(fake.handler))
    tx = await p.verify("R1")
    assert tx.amount_kobo == 100 and len(fake.requests) == 3
    assert fake.requests[0].headers["authorization"] == "Bearer sk_test_x"
    fake.fail_with = [500, 500, 500]
    with pytest.raises(PaymentProviderError) as ei:
        await p.verify("R1")
    assert ei.value.retryable and ei.value.code == "http_500"
    fake.fail_with = [400]
    with pytest.raises(PaymentProviderError) as ei:
        await p.verify("R1")
    assert not ei.value.retryable


async def test_network_errors_and_timeouts_are_retried() -> None:
    n = {"c": 0}

    def handler(r: httpx.Request) -> httpx.Response:
        n["c"] += 1
        if n["c"] == 1:
            raise httpx.ConnectError("down", request=r)
        if n["c"] == 2:
            raise httpx.ReadTimeout("slow", request=r)
        return httpx.Response(200, json={"status": True, "data": {
            "status": "success", "reference": "R", "amount": 5, "currency": "NGN"}})

    p = PaystackProvider("sk_test_x", "test", backoff_s=0, transport=httpx.MockTransport(handler))
    assert (await p.verify("R")).amount_kobo == 5 and n["c"] == 3


# --------------------------------------------------------------------------- link


async def test_initialize_uses_stored_total_reference_metadata_and_callback(env: Env) -> None:
    await new_order(env, total=TOTAL)
    # the turn result carries a DIFFERENT (wrong) total: only the stored order counts
    b, s, r = turn_result(A, "ORD-AAAAAAAAAA")
    r = r.model_copy(update={"order_record": r.order_record.model_copy(update={"total_ngn": 1})})
    await flow.on_turn(b, s, r)
    await run_jobs(env)
    [init] = env.paystack.calls("/transaction/initialize")
    body = json.loads(init.content)
    assert body["amount"] == TOTAL * 100 == 2_950_000
    assert body["reference"] == "ORD-AAAAAAAAAA"
    assert body["metadata"] == {"business_id": A, "order_id": "ORD-AAAAAAAAAA"}
    assert body["callback_url"] == f"https://{A}.example.ng/paid"
    assert body["email"] == f"order-ord-aaaaaaaaaa@{A}.example.ng"
    assert body["currency"] == "NGN"
    assert init.headers["authorization"] == f"Bearer {KEYS[A]}"
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.paystack_reference == "ORD-AAAAAAAAAA" and o.status == "pending_payment"


async def test_link_sent_as_text_inside_the_window(env: Env) -> None:
    env.messenger.inside = True
    await order_to_link(env)
    [(kind, bid, _cid, text)] = env.messenger.sent
    assert (kind, bid) == ("text", A)
    assert "https://checkout.paystack.com/ord-aaaaaaaaaa" in text and "TEST" in text
    assert "₦29,500" in text


async def test_link_sent_as_template_outside_the_window(env: Env) -> None:
    env.messenger.inside = False
    await order_to_link(env)
    [sent] = env.messenger.sent
    assert sent[:2] == ("template", A) and sent[3] == "payment_link"
    assert sent[4:] == ("ORD-AAAAAAAAAA", "₦29,500", "https://checkout.paystack.com/ord-aaaaaaaaaa")


async def test_listener_ignores_demo_and_simulated_orders(env: Env) -> None:
    await flow.on_turn(*turn_result(A, "SIM-ABC123", status="simulated", mode="demo"))
    b, s, r = turn_result(A, "ORD-X")
    await flow.on_turn(b, s, r.model_copy(update={"order_record": None}))
    assert await env.repos.jobs.list(A) == []


async def test_listener_is_registered_and_fast(env: Env) -> None:
    from ijoms_agent.payments import listener  # noqa: F401

    events.add_turn_listener(flow.on_turn)
    try:
        await new_order(env)
        assert await events.emit_turn_complete(*turn_result(A, "ORD-AAAAAAAAAA")) >= 1
        kinds = sorted(j.payload["action"] for j in await env.repos.jobs.list(A))
        assert kinds == ["expire", "link"]
        assert env.paystack.requests == []  # nothing slow happens inside the turn
    finally:
        events.remove_turn_listener(flow.on_turn)


async def test_link_job_is_idempotent(env: Env) -> None:
    await order_to_link(env)
    await flow.on_turn(*turn_result(A, "ORD-AAAAAAAAAA"))  # a redelivered turn event
    assert await flow.create_link(env.rt, A, "ORD-AAAAAAAAAA") == "already_initialized"
    await run_jobs(env)
    assert len(env.paystack.calls("/transaction/initialize")) == 1
    assert len(env.messenger.sent) == 1


async def test_wrong_key_kind_never_calls_paystack_and_hands_over(env: Env) -> None:
    env.rt.environ = {f"PAYSTACK_SECRET__{cc.env_suffix(A)}": "sk_live_zzzz"}  # live key, test mode
    await new_order(env)
    await flow.on_turn(*turn_result(A, "ORD-AAAAAAAAAA"))
    w = await run_jobs(env)
    assert env.paystack.requests == [] and w.stats["dead"] == 1
    assert env.handovers and "could not be sent" in env.handovers[0][1]
    assert "sk_live" not in env.handovers[0][1]


async def test_order_in_a_different_mode_than_the_business_is_refused(env: Env) -> None:
    await new_order(env, mode="live")
    with pytest.raises(flow.PermanentPaymentError):
        await flow.create_link(env.rt, A, "ORD-AAAAAAAAAA")
    assert env.paystack.requests == []


async def test_demo_business_gets_no_provider(env: Env) -> None:
    write_channels(env.data_dir, A, mode="demo")
    with pytest.raises(PaymentConfigError):
        env.rt.provider_for(A, cc.load_channels(A, env.data_dir))
    write_channels(env.data_dir, A, enabled=False)
    with pytest.raises(PaymentConfigError):
        env.rt.provider_for(A, cc.load_channels(A, env.data_dir))


# --------------------------------------------------------------------------- webhook


async def test_good_webhook_marks_paid_emits_once_and_notifies(env: Env) -> None:
    await order_to_link(env)
    env.messenger.sent.clear()
    body = charge_event(A, "ORD-AAAAAAAAAA")
    r = await post(body, sign(body))
    assert r.status_code == 200 and r.json()["result"] == "paid"
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "paid" and o.paid_at == env.clock.now
    assert env.paid_events == [(A, "ORD-AAAAAAAAAA")]
    assert len(env.paystack.calls("/transaction/verify/ORD-AAAAAAAAAA")) == 1
    await run_jobs(env)
    [(kind, _b, _c, text)] = env.messenger.sent
    assert kind == "text" and "received your payment" in text and "TEST" in text
    assert any("is paid" in h[1] for h in env.handovers)


async def test_paid_confirmation_uses_order_paid_template_outside_window(env: Env) -> None:
    await order_to_link(env)
    env.messenger.sent.clear()
    env.messenger.inside = False
    body = charge_event(A, "ORD-AAAAAAAAAA")
    assert (await post(body, sign(body))).status_code == 200
    await run_jobs(env)
    [sent] = env.messenger.sent
    assert sent[3:] == ("order_paid", "ORD-AAAAAAAAAA", "₦29,500")


async def test_double_delivery_is_processed_once(env: Env) -> None:
    await order_to_link(env)
    body = charge_event(A, "ORD-AAAAAAAAAA")
    r1 = await post(body, sign(body))
    r2 = await post(body, sign(body))
    assert (r1.json()["result"], r2.json()["result"]) == ("paid", "duplicate")
    assert env.paid_events == [(A, "ORD-AAAAAAAAAA")]
    assert len(env.paystack.calls("/transaction/verify/")) == 1
    await run_jobs(env)
    paid_msgs = [s for s in env.messenger.sent if "received your payment" in s[-1]]
    assert len(paid_msgs) == 1
    assert len([j for j in await env.repos.jobs.list(A) if j.payload["action"] == "paid"]) == 1


@pytest.mark.parametrize("signature", [None, "", "deadbeef", "x" * 128])
async def test_bad_or_missing_signature_is_rejected(env: Env, signature: str | None) -> None:
    await order_to_link(env)
    r = await post(charge_event(A, "ORD-AAAAAAAAAA"), signature)
    assert r.status_code == 401
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "pending_payment"
    assert env.paystack.calls("/transaction/verify/") == [] and env.paid_events == []


async def test_signature_over_different_bytes_is_rejected(env: Env) -> None:
    await order_to_link(env)
    body = charge_event(A, "ORD-AAAAAAAAAA")
    r = await post(body.replace(b'"currency"', b' "currency"'), sign(body))
    assert r.status_code == 401


async def test_wrong_business_key_never_marks_paid(env: Env) -> None:
    await order_to_link(env)  # A's order
    body = charge_event(A, "ORD-AAAAAAAAAA")  # claims business A ...
    r = await post(body, sign(body, B))  # ... but signed with B's key
    assert r.status_code == 200 and r.json()["result"] == "ignored_business_mismatch"
    body2 = charge_event(A, "ORD-AAAAAAAAAA", meta={})  # no metadata: B's key -> looked up in B
    r2 = await post(body2, sign(body2, B))
    assert r2.json()["result"] == "ignored_unknown_reference"
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "pending_payment" and env.paid_events == []
    assert env.paystack.calls("/transaction/verify/") == []


async def test_demo_business_key_is_never_trusted(env: Env) -> None:
    await order_to_link(env)
    write_channels(env.data_dir, A, mode="demo")
    body = charge_event(A, "ORD-AAAAAAAAAA")
    assert (await post(body, sign(body))).status_code == 401


async def test_non_charge_event_is_ignored(env: Env) -> None:
    await order_to_link(env)
    body = charge_event(A, "ORD-AAAAAAAAAA", event="transfer.success")
    r = await post(body, sign(body))
    assert r.status_code == 200 and r.json()["result"] == "ignored_event"
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "pending_payment" and env.paid_events == []


@pytest.mark.parametrize("event", ["refund.processed", "charge.dispute.create"])
async def test_refunds_and_disputes_are_handover_only(env: Env, event: str) -> None:
    await order_to_link(env)
    n_before = len(env.paystack.requests)
    body = charge_event(A, "ORD-AAAAAAAAAA", event=event)
    r = await post(body, sign(body))
    assert r.json()["result"] == "handover"
    assert len(env.paystack.requests) == n_before  # no API calls at all
    assert env.handovers[-1][0] == A and event in env.handovers[-1][1]


@pytest.mark.parametrize(("override", "reason"), [
    ({"amount": TOTAL * 100 - 100}, "amount"),
    ({"currency": "USD"}, "currency"),
    ({"status": "abandoned"}, "status"),
    ({"reference": "ORD-OTHER"}, "reference"),
])
async def test_verify_mismatch_never_marks_paid_and_hands_over(env: Env, override: dict,
                                                               reason: str) -> None:
    await order_to_link(env)
    env.paystack.verify["ORD-AAAAAAAAAA"] = override
    body = charge_event(A, "ORD-AAAAAAAAAA")  # the event itself looks perfect
    r = await post(body, sign(body))
    assert r.status_code == 200 and r.json()["result"] == "handover"
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "pending_payment" and o.paid_at is None
    assert env.paid_events == []
    assert env.handovers[-1][0] == A and reason in env.handovers[-1][1].lower()
    assert "NOT been marked paid" in env.handovers[-1][1]


async def test_event_amount_is_not_trusted(env: Env) -> None:
    await order_to_link(env)
    body = charge_event(A, "ORD-AAAAAAAAAA", amount=100)  # event lies; verify says the full total
    r = await post(body, sign(body))
    assert r.json()["result"] == "paid"


async def test_verify_unavailable_asks_paystack_to_retry(env: Env) -> None:
    await order_to_link(env)
    env.paystack.fail_with = [503, 503, 503]
    body = charge_event(A, "ORD-AAAAAAAAAA")
    r = await post(body, sign(body))
    assert r.status_code == 503
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "pending_payment"
    r = await post(body, sign(body))  # Paystack's retry
    assert r.json()["result"] == "paid"


async def test_paid_after_expiry_is_handed_over_not_marked(env: Env) -> None:
    await order_to_link(env)
    env.clock.advance(hours=25)
    await run_jobs(env)
    body = charge_event(A, "ORD-AAAAAAAAAA")
    r = await post(body, sign(body))
    assert r.json()["result"] == "handover"
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "expired" and env.paid_events == []


async def test_emit_order_paid_absent_is_tolerated(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(events, "emit_order_paid")
    await order_to_link(env)
    body = charge_event(A, "ORD-AAAAAAAAAA")
    assert (await post(body, sign(body))).json()["result"] == "paid"


# --------------------------------------------------------------------------- expiry


async def test_unpaid_order_expires_after_24h_with_a_friendly_note(env: Env) -> None:
    await order_to_link(env)
    env.messenger.sent.clear()
    env.clock.advance(hours=23, minutes=59)
    await run_jobs(env)
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "pending_payment" and env.messenger.sent == []
    env.clock.advance(minutes=2)
    await run_jobs(env)
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "expired"
    [(kind, _b, _c, text)] = env.messenger.sent
    assert kind == "text" and "closed" in text and "No money was taken" in text


async def test_paid_order_does_not_expire(env: Env) -> None:
    await order_to_link(env)
    body = charge_event(A, "ORD-AAAAAAAAAA")
    await post(body, sign(body))
    env.clock.advance(hours=30)
    await run_jobs(env)
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "paid"
    assert not any("closed" in s[-1] for s in env.messenger.sent)


async def test_expiry_outside_window_sends_nothing(env: Env) -> None:
    await order_to_link(env)
    env.messenger.sent.clear()
    env.messenger.inside = False
    env.clock.advance(hours=25)
    await run_jobs(env)
    o = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    assert o and o.status == "expired" and env.messenger.sent == []


# --------------------------------------------------------------------------- isolation


async def test_two_businesses_are_isolated(env: Env) -> None:
    await order_to_link(env, A, "ORD-AAAAAAAAAA")
    await order_to_link(env, B, "ORD-BBBBBBBBBB")
    inits = {json.loads(r.content)["reference"]: r.headers["authorization"]
             for r in env.paystack.calls("/transaction/initialize")}
    assert inits == {"ORD-AAAAAAAAAA": f"Bearer {KEYS[A]}", "ORD-BBBBBBBBBB": f"Bearer {KEYS[B]}"}
    # B's webhook (B's key) for B's order pays only B
    body = charge_event(B, "ORD-BBBBBBBBBB")
    assert (await post(body, sign(body, B))).json()["result"] == "paid"
    [verify] = env.paystack.calls("/transaction/verify/")
    assert verify.headers["authorization"] == f"Bearer {KEYS[B]}"
    a = await env.repos.orders.get(A, "ORD-AAAAAAAAAA")
    b = await env.repos.orders.get(B, "ORD-BBBBBBBBBB")
    assert a and b and (a.status, b.status) == ("pending_payment", "paid")
    assert await env.repos.orders.get(A, "ORD-BBBBBBBBBB") is None
    # B's key cannot reach A's order even when B claims A's reference
    body = charge_event(B, "ORD-AAAAAAAAAA")
    assert (await post(body, sign(body, B))).json()["result"] == "ignored_unknown_reference"
    assert env.paid_events == [(B, "ORD-BBBBBBBBBB")]
    assert all(h[0] == B for h in env.handovers)


# --------------------------------------------------------------------------- plumbing


def test_router_is_found_only_when_enabled() -> None:
    off = [n for n, _ in plugins.router_modules(Settings(enable_paystack=False))]
    on = [n for n, _ in plugins.router_modules(Settings(enable_paystack=True))]
    assert "ijoms_agent.payments.webhook" not in off
    assert "ijoms_agent.payments.webhook" in on


def test_placeholder_email_falls_back_to_setting(env: Env) -> None:
    cfg = cc.ChannelsConfig.model_validate({"mode": "test", "paystack": {"enabled": True}})
    with pytest.raises(PaymentConfigError):
        flow.placeholder_email("ORD-1", cfg, env.rt)
    env.rt.settings = Settings(data_dir=env.data_dir, paystack_email_domain="pay.example.ng")
    assert flow.placeholder_email("ORD-1", cfg, env.rt) == "order-ord-1@pay.example.ng"


async def test_logs_never_hold_keys_or_urls(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    await order_to_link(env)
    body = charge_event(A, "ORD-AAAAAAAAAA")
    await post(body, sign(body))
    env.paystack.verify["ORD-AAAAAAAAAA"] = {"amount": 1}
    text = caplog.text
    for secret in (*KEYS.values(), "checkout.paystack.com", "+234803"):
        assert secret not in text


def test_admin_payments_status(tmp_path: Path) -> None:
    data_dir = tmp_path / "b"
    (data_dir / A).mkdir(parents=True)

    def row(oid: str, status: str, total: int, bid: str = A) -> dict[str, Any]:
        return {"business_id": bid, "order_id": oid, "status": status, "total_ngn": total}

    class Orders:
        def __init__(self) -> None:
            self.since: list[Any] = []

        def export(self, business_id: str, since: Any) -> list[dict[str, Any]]:
            self.since.append(since)
            return [row("1", "pending_payment", 1000), row("2", "paid", 2500), row("3", "paid", 500),
                    row("4", "expired", 700), row("5", "simulated", 9)]

    orders = Orders()
    repos = admin.Repos(orders=orders, customers=None)  # type: ignore[arg-type]
    buf = io.StringIO()
    rc = admin.main(["payments-status", A, "--data-dir", str(data_dir)], out=buf, repos=repos)
    out = buf.getvalue()
    assert rc == 0 and "all time" in out
    lines = {ln.split()[0]: ln.split()[1:] for ln in out.splitlines()[1:]}
    assert lines["pending_payment"] == ["1", "NGN", "1,000"]
    assert lines["paid"] == ["2", "NGN", "3,000"]
    assert lines["expired"] == ["1", "NGN", "700"]
    buf = io.StringIO()
    assert admin.main(["payments-status", A, "--since", "2026-11-01", "--data-dir", str(data_dir)],
                      out=buf, repos=repos) == 0
    assert "since 2026-11-01" in buf.getvalue() and str(orders.since[-1]) == "2026-11-01"
    buf = io.StringIO()
    assert admin.main(["payments-status", A, "--since", "nope", "--data-dir", str(data_dir)],
                      out=buf, repos=repos) == 2

    class Leaky(Orders):
        def export(self, business_id: str, since: Any) -> list[dict[str, Any]]:
            return [row("x", "paid", 1, bid=B)]

    buf = io.StringIO()
    assert admin.main(["payments-status", A, "--data-dir", str(data_dir)], out=buf,
                      repos=admin.Repos(orders=Leaky(), customers=None)) == 2  # type: ignore[arg-type]


async def test_handover_falls_back_to_messenger_notify_number(env: Env) -> None:
    calls: list[tuple[str, str, str, str]] = []

    async def notify_number(bid: str, phone: str, text: str, *, dedupe_key: str) -> SendResult:
        calls.append((bid, phone, text, dedupe_key))
        return SendResult(True, None, "wamid.n")

    env.messenger.notify_number = notify_number  # type: ignore[attr-defined]
    env.rt.handover = None
    await env.rt.notify_business(A, "hello team", "k-1")
    assert calls == [(A, "+2348030000000", "hello team", "k-1")]
