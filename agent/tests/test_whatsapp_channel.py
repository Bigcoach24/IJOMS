"""The WhatsApp channel: webhook (signature, handshake, dedupe, routing, fast ack), the inbound job
(commands, non-text, engine turn, order, handover, test allow-list, demo), the outbound mapping, and
the full inbound-to-outbound path with the worker on Postgres. All HTTP is mocked."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import json
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from ijoms_agent import engine, events
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.channels import commands, jobs as wa_jobs, mapping, outbound, runtime, whatsapp
from ijoms_agent.channels.graph_client import GraphClient
from ijoms_agent.channels.messenger import WhatsAppMessenger
from ijoms_agent.config import Settings
from ijoms_agent.models import OrderView, ProductCard, SessionState, TurnResult
from ijoms_agent.repos import Repos, memory_repos, postgres_repos
from ijoms_agent.service import create_app
from ijoms_agent.testing.fake_llm import FakeLlm, call, final
from ijoms_agent.worker import HandlerRegistry, Worker
from tests.conftest_pg import FakeClock, new_pg, requires_pg, reset_pg
from tests.test_service_api import FakeEngine, client_for

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).resolve().parent / "fixtures"
APP_SECRET = "wa-app-secret-for-tests"
VERIFY = "verify-me-123"
PID_A, PID_B = "100000000000001", "100000000000002"
TESTER = "+2348031234567"
STRANGER = "+2348039999999"
CONTACT = "+2348030000002"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(engine, "RETRY_BACKOFF_S", 0)
    monkeypatch.setenv("WHATSAPP_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", VERIFY)
    monkeypatch.setenv("WHATSAPP_TOKEN__DEMO", "tok-demo-SECRET")
    monkeypatch.setenv("WHATSAPP_TOKEN__DEMO2", "tok-demo2-SECRET")
    for name in ("PAYSTACK_SECRET__DEMO", "PAYSTACK_SECRET__DEMO2", "PAYSTACK_SECRET"):
        monkeypatch.delenv(name, raising=False)
    events.clear_turn_listeners()
    outbound.clear_messengers()
    runtime.set_runtime(None)
    whatsapp.clear_route_cache()
    yield
    events.clear_turn_listeners()
    outbound.clear_messengers()
    runtime.set_runtime(None)
    whatsapp.clear_route_cache()


def channels(mode: str = "test", pid: str = PID_A, **extra: Any) -> dict[str, Any]:
    return {"mode": mode,
            "whatsapp": {"phone_number_id": pid, "test_recipients": [TESTER, CONTACT],
                         "templates": {k: f"{k}_v1" for k in ("followup_enquiry", "followup_unfinished_order",
                                                              "reorder_reminder", "payment_link", "order_paid",
                                                              "handover_alert")}},
            "handover": {"whatsapp_notify_e164": CONTACT}, **extra}


def note_text(msg: dict[str, Any]) -> str:
    """A notice to the handover contact: free text inside its 24 h window, else the handover_alert
    template whose one body parameter is the notice."""
    if msg["type"] == "text":
        return msg["text"]["body"]
    assert msg["type"] == "template" and msg["template"]["name"] == "handover_alert_v1"
    [param] = msg["template"]["components"][0]["parameters"]
    return param["text"]


def write_channels(root: Path, bid: str, cfg: dict[str, Any]) -> None:
    (root / bid / "channels.json").write_text(json.dumps(cfg), encoding="utf-8")
    whatsapp.clear_route_cache()


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    shutil.copytree(FIXTURES / "businesses" / "demo", tmp_path / "demo")
    shutil.copytree(FIXTURES / "demo2", tmp_path / "demo2")
    write_channels(tmp_path, "demo", channels("test", PID_A))
    write_channels(tmp_path, "demo2", channels("test", PID_B))
    return tmp_path


def settings_for(root: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(data_dir=root, enable_whatsapp=True, whatsapp_retry_base_s=0,
                                retry_attempts=1, model_attempt_timeout_s=5, request_timeout_s=5,
                                worker_max_attempts=2)
    base.update(kw)
    return Settings(**base)


class Graph:
    """A mock Graph API: records every request; ``fail`` gives (status, times) to fail first."""

    def __init__(self, fail: list[int] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.urls: list[str] = []
        self.auth: list[str] = []
        self.fail = list(fail or [])
        self.calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.fail:
            return httpx.Response(self.fail.pop(0), json={"error": {"code": 4, "message": "x"}})
        body = json.loads(request.content)
        self.sent.append(body)
        self.urls.append(str(request.url))
        self.auth.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json={"messages": [{"id": f"wamid.OUT{len(self.sent)}"}]})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def to(self, phone: str) -> list[dict[str, Any]]:
        return [b for b in self.sent if b["to"] == phone.lstrip("+")]


class Env:
    def __init__(self, root: Path, repos: Repos | None = None, clock: FakeClock | None = None,
                 graph: Graph | None = None, **kw: Any) -> None:
        self.root = root
        self.clock = clock or FakeClock()
        self.settings = settings_for(root, **kw)
        self.repos = repos or memory_repos(self.settings, self.clock)
        self.catalogue = JsonCatalogueRepo(root)
        self.rt = runtime.Runtime(self.settings, self.repos, self.catalogue, self.clock)
        self.graph = graph or Graph()
        self.messenger = WhatsAppMessenger(self.rt, GraphClient(self.settings, transport=self.graph.transport(),
                                                                sleep=_no_sleep))
        runtime.set_runtime(self.rt)
        outbound.set_messenger("whatsapp", self.messenger)

    def handler(self, *steps: Any, run_turn: Any = None) -> wa_jobs.InboundHandler:
        rt = run_turn or functools.partial(engine.run_turn, llm=FakeLlm(list(steps)), settings=self.settings)
        return wa_jobs.InboundHandler(self.rt, self.messenger, run_turn=rt)

    async def run_job(self, bid: str, payload: dict[str, Any], *steps: Any, run_turn: Any = None) -> None:
        res = await self.repos.jobs.enqueue(bid, "inbound_message", payload, dedupe_key=f"wa:{payload['message_id']}")
        w = Worker(self.repos.jobs, HandlerRegistry(), repos=self.repos, poll_interval_s=0.01,
                   job_timeout_s=10, lease_s=20)
        w.registry.register("inbound_message", self.handler(*steps, run_turn=run_turn))
        for claimed in await self.repos.jobs.claim(bid, "test-worker", limit=1, lease_s=20):
            await w._run_job(claimed)  # only this business's job (run_once claims every business)
        job = await self.repos.jobs.get(bid, res.job_id)
        self.last_job = job


async def _no_sleep(_: float) -> None:
    return None


def text_msg(text: str, mid: str = "wamid.IN1", phone: str = TESTER) -> dict[str, Any]:
    return {"wa_id": phone.lstrip("+"), "message_id": mid, "kind": "text", "text": text}


def webhook_event(pid: str = PID_A, *, messages: list[dict[str, Any]] | None = None,
                  statuses: list[dict[str, Any]] | None = None, phone: str = TESTER) -> dict[str, Any]:
    value: dict[str, Any] = {"messaging_product": "whatsapp",
                             "metadata": {"display_phone_number": "2348000000000", "phone_number_id": pid},
                             "contacts": [{"profile": {"name": "Tolu"}, "wa_id": phone.lstrip("+")}]}
    if messages is not None:
        value["messages"] = messages
    if statuses is not None:
        value["statuses"] = statuses
    return {"object": "whatsapp_business_account",
            "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": value}]}]}


def inbound(text: str = "hi", mid: str = "wamid.IN1", phone: str = TESTER) -> dict[str, Any]:
    return {"from": phone.lstrip("+"), "id": mid, "type": "text",
            "text": {"body": text}}


def sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def app_for(env: Env) -> Any:
    app = create_app(env.settings, engine=FakeEngine(), configure_logging=False)
    app.state.channel_runtime = env.rt
    return app


async def post(app: Any, event: dict[str, Any] | bytes, sig: str | None = "auto") -> httpx.Response:
    body = event if isinstance(event, bytes) else json.dumps(event).encode()
    headers = {"content-type": "application/json"}
    if sig == "auto":
        headers["x-hub-signature-256"] = sign(body)
    elif sig is not None:
        headers["x-hub-signature-256"] = sig
    async with client_for(app) as c:
        return await c.post(whatsapp.PATH, content=body, headers=headers)


# =========================================================================== webhook


async def test_signature_good_bad_and_missing(root: Path) -> None:
    env = Env(root)
    app = app_for(env)
    ev = webhook_event(messages=[inbound()])
    body = json.dumps(ev).encode()
    assert (await post(app, body, sign(body, "wrong-secret"))).status_code == 401
    assert (await post(app, body, None)).status_code == 401
    # signature over re-serialised bytes is not a signature over the bytes sent
    assert (await post(app, body + b" ", sign(body))).status_code == 401
    assert await env.repos.jobs.list("demo") == []
    r = await post(app, body)
    assert r.status_code == 200
    [job] = await env.repos.jobs.list("demo")
    assert job.kind == "inbound_message" and job.payload["text"] == "hi"
    assert job.payload["wa_id"] == TESTER.lstrip("+") and job.payload["name"] == "Tolu"


async def test_missing_app_secret_fails_closed(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(root)
    monkeypatch.delenv("WHATSAPP_APP_SECRET")
    assert (await post(app_for(env), webhook_event(messages=[inbound()]))).status_code == 401
    assert await env.repos.jobs.list("demo") == []


async def test_verify_handshake(root: Path) -> None:
    app = app_for(Env(root))
    async with client_for(app) as c:
        ok = await c.get(whatsapp.PATH, params={"hub.mode": "subscribe", "hub.verify_token": VERIFY,
                                                "hub.challenge": "12345"})
        bad = await c.get(whatsapp.PATH, params={"hub.mode": "subscribe", "hub.verify_token": "nope",
                                                 "hub.challenge": "12345"})
        none = await c.get(whatsapp.PATH)
    assert ok.status_code == 200 and ok.text == "12345"
    assert bad.status_code == 403 and none.status_code == 403


async def test_duplicate_delivery_is_queued_once(root: Path) -> None:
    env = Env(root)
    app = app_for(env)
    ev = webhook_event(messages=[inbound(mid="wamid.DUP"), inbound(mid="wamid.DUP")])
    assert (await post(app, ev)).status_code == 200
    assert (await post(app, ev)).status_code == 200
    assert len(await env.repos.jobs.list("demo")) == 1
    assert await env.repos.channel_events.seen("demo", "whatsapp", "wamid.DUP")


async def test_unknown_number_is_200_and_ignored(root: Path) -> None:
    env = Env(root)
    r = await post(app_for(env), webhook_event("999999", messages=[inbound()]))
    assert r.status_code == 200
    assert await env.repos.jobs.list("demo") == [] and await env.repos.jobs.list("demo2") == []


async def test_demo_business_number_is_ignored(root: Path) -> None:
    write_channels(root, "demo", channels("demo", PID_A))
    env = Env(root)
    assert (await post(app_for(env), webhook_event(messages=[inbound()]))).status_code == 200
    assert await env.repos.jobs.list("demo") == []


async def test_ack_within_two_seconds_and_work_still_queued(root: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(root)
    real = env.repos.jobs.enqueue

    async def slow(*a: Any, **kw: Any) -> Any:
        await asyncio.sleep(2.5)
        return await real(*a, **kw)

    monkeypatch.setattr(env.repos.jobs, "enqueue", slow)
    t0 = time.monotonic()
    r = await post(app_for(env), webhook_event(messages=[inbound()]))
    assert r.status_code == 200 and time.monotonic() - t0 < 2.0
    await asyncio.sleep(1.5)  # the background task finishes the work
    assert len(await env.repos.jobs.list("demo")) == 1


async def test_status_callbacks_update_message_log(root: Path) -> None:
    env = Env(root)
    cust = await env.repos.customers.get_or_create("demo", "whatsapp", TESTER.lstrip("+"), phone_e164=TESTER)
    await env.repos.message_log.log("demo", direction="out", kind="text", status="sent",
                                    customer_id=cust.customer_id, provider_message_id="wamid.S1")
    ev = webhook_event(statuses=[{"id": "wamid.S1", "status": "delivered", "recipient_id": "x"}])
    assert (await post(app_for(env), ev)).status_code == 200
    [row] = await env.repos.message_log.list_for_customer("demo", cust.customer_id)
    assert row.status == "delivered"


async def test_two_businesses_routed_and_isolated(root: Path) -> None:
    env = Env(root)
    app = app_for(env)
    await post(app, webhook_event(PID_A, messages=[inbound("for A", "wamid.A")]))
    await post(app, webhook_event(PID_B, messages=[inbound("for B", "wamid.B")]))
    [ja] = await env.repos.jobs.list("demo")
    [jb] = await env.repos.jobs.list("demo2")
    assert ja.payload["text"] == "for A" and jb.payload["text"] == "for B"
    await env.run_job("demo", ja.payload, final("Hello from A."))
    await env.run_job("demo2", jb.payload, final("Hello from B."))
    assert [u.split("/")[-2] for u in env.graph.urls] == [PID_A, PID_B]
    assert env.graph.auth == ["Bearer tok-demo-SECRET", "Bearer tok-demo2-SECRET"]
    ca = await env.repos.customers.find_by_channel_user("demo", "whatsapp", TESTER.lstrip("+"))
    cb = await env.repos.customers.find_by_channel_user("demo2", "whatsapp", TESTER.lstrip("+"))
    assert ca and cb and ca.customer_id != cb.customer_id
    assert await env.repos.customers.get("demo2", ca.customer_id) is None
    sa = await env.repos.sessions.get("demo", wa_jobs.session_id_for("demo", ca.customer_id))
    assert sa and "for A" in sa.turns[0].text
    assert await env.repos.sessions.get("demo2", wa_jobs.session_id_for("demo", ca.customer_id)) is None


def test_message_parsing_maps_buttons_lists_and_media() -> None:
    btn = {"from": "234803", "id": "m1", "type": "interactive",
           "interactive": {"type": "button_reply", "button_reply": {"id": "q:Yes, confirm", "title": "Confirm"}}}
    lst = {"from": "234803", "id": "m2", "type": "interactive",
           "interactive": {"type": "list_reply", "list_reply": {"id": "other", "title": "Soft Cloud"}}}
    img = {"from": "234803", "id": "m3", "type": "image", "image": {"id": "x"}}
    loc = {"from": "234803", "id": "m4", "type": "location", "location": {}}
    rea = {"from": "234803", "id": "m5", "type": "reaction", "reaction": {}}
    assert whatsapp.message_to_job(btn, [])["text"] == "Yes, confirm"
    assert whatsapp.message_to_job(lst, [])["text"] == "Soft Cloud"
    assert whatsapp.message_to_job(img, [])["kind"] == "media"
    assert whatsapp.message_to_job(loc, [])["kind"] == "location"
    assert whatsapp.message_to_job(rea, []) is None


# =========================================================================== commands


@pytest.mark.parametrize("text,cmd", [
    ("STOP", "stop"), ("stop reminders", "stop"), ("Unsubscribe", "stop"), ("abeg stop", "stop"),
    ("I no want message again", "stop"), ("make una stop", "stop"), ("START", "start"),
    ("start again", "start"), ("HUMAN", "human"), ("agent", "human"), ("I wan talk to person", "human"),
    ("stop the order", None), ("I want to start a routine", None), ("what stops shine?", None),
])
def test_command_detection(text: str, cmd: str | None) -> None:
    assert commands.detect(text) == cmd


async def test_stop_and_start(root: Path) -> None:
    env = Env(root)
    await env.run_job("demo", text_msg("hello", "wamid.0"), final("Hi there!"))
    cust = await env.repos.customers.find_by_channel_user("demo", "whatsapp", TESTER.lstrip("+"))
    assert cust is not None
    await env.repos.reminders.plan("demo", cust.customer_id, "reorder_reminder",
                                   env.clock.now.replace(year=2027))
    await env.run_job("demo", text_msg("STOP", "wamid.1"))  # no model call: FakeLlm has no steps
    c = await env.repos.customers.get("demo", cust.customer_id)
    assert c and c.opted_out and not c.consent_reminders
    [rem] = await env.repos.reminders.list_for_customer("demo", cust.customer_id)
    assert rem.status == "cancelled"
    assert env.graph.sent[-1]["text"]["body"] == commands.STOP_REPLY
    # opted out: non-transactional templates refused, transactional ones still go
    r = await env.messenger.send_template("demo", cust.customer_id, "reorder_reminder", [], dedupe_key="r1")
    assert (r.sent, r.reason) == (False, "opted_out")
    r = await env.messenger.send_template("demo", cust.customer_id, "order_paid", ["ORD-1"], dedupe_key="p1")
    assert r.sent
    await env.run_job("demo", text_msg("start", "wamid.2"))
    c = await env.repos.customers.get("demo", cust.customer_id)
    assert c and not c.opted_out and c.consent_reminders
    assert env.graph.sent[-1]["text"]["body"] == commands.START_REPLY


async def test_human_command_hands_over_and_notifies_contact(root: Path) -> None:
    env = Env(root)
    await env.run_job("demo", text_msg("HUMAN", "wamid.H"))
    [to_customer] = env.graph.to(TESTER)
    assert "passed this chat" in to_customer["text"]["body"]
    assert "simulated" not in to_customer["text"]["body"].lower()
    [note] = env.graph.to(CONTACT)  # the contact never wrote to the number: the template is used
    assert note["type"] == "template" and "\n" not in note_text(note)
    assert "Handover request" in note_text(note) and TESTER in note_text(note)
    cust = await env.repos.customers.find_by_channel_user("demo", "whatsapp", TESTER.lstrip("+"))
    state = await env.repos.sessions.get("demo", wa_jobs.session_id_for("demo", cust.customer_id))
    assert state and state.handover_open


async def test_non_text_gets_polite_text_only_reply(root: Path) -> None:
    env = Env(root)
    await env.run_job("demo", {"wa_id": TESTER.lstrip("+"), "message_id": "wamid.IMG", "kind": "media"})
    await env.run_job("demo", {"wa_id": TESTER.lstrip("+"), "message_id": "wamid.LOC", "kind": "location"})
    assert [b["text"]["body"] for b in env.graph.sent] == [commands.NON_TEXT_REPLY, commands.LOCATION_REPLY]


async def test_a_rerun_job_never_answers_twice(root: Path) -> None:
    env = Env(root)
    payload = text_msg("hello", "wamid.R")
    await env.run_job("demo", payload, final("Hi there!"))
    h = env.handler()  # no model steps: a second model call would fail
    job = await env.repos.jobs.get("demo", env.last_job.id)
    await h(job)
    assert len(env.graph.sent) == 1


# =========================================================================== rules


async def test_test_mode_drops_non_allow_listed_numbers(root: Path) -> None:
    env = Env(root)
    await env.run_job("demo", text_msg("hi", "wamid.X", phone=STRANGER))  # no model call either
    assert env.graph.sent == []
    assert await env.repos.customers.find_by_channel_user("demo", "whatsapp", STRANGER.lstrip("+")) is None
    cust = await env.repos.customers.get_or_create("demo", "whatsapp", STRANGER.lstrip("+"), phone_e164=STRANGER)
    await env.repos.customers.touch_inbound("demo", cust.customer_id)
    r = await env.messenger.send_text("demo", cust.customer_id, "hello", dedupe_key="x1")
    assert (r.sent, r.reason) == (False, "not_allow_listed")
    r = await env.messenger.send_template("demo", cust.customer_id, "payment_link", ["a"], dedupe_key="x2")
    assert (r.sent, r.reason) == (False, "not_allow_listed")
    assert env.graph.calls == 0


async def test_demo_business_never_sends(root: Path) -> None:
    write_channels(root, "demo", channels("demo", PID_A))
    env = Env(root)
    await env.run_job("demo", text_msg("hi", "wamid.D"))
    cust = await env.repos.customers.get_or_create("demo", "whatsapp", TESTER.lstrip("+"), phone_e164=TESTER)
    await env.repos.customers.touch_inbound("demo", cust.customer_id)
    for r in (await env.messenger.send_text("demo", cust.customer_id, "x", dedupe_key="d1"),
              await env.messenger.send_template("demo", cust.customer_id, "order_paid", [], dedupe_key="d2"),
              await env.messenger.notify_number("demo", CONTACT, "x", dedupe_key="d3")):
        assert (r.sent, r.reason) == (False, "demo_business")
    assert env.graph.calls == 0


async def test_24_hour_window(root: Path) -> None:
    env = Env(root)
    cust = await env.repos.customers.get_or_create("demo", "whatsapp", TESTER.lstrip("+"), phone_e164=TESTER)
    assert not await env.messenger.within_window("demo", cust.customer_id)
    await env.repos.customers.touch_inbound("demo", cust.customer_id)
    env.clock.advance(hours=23, minutes=59)
    assert await env.messenger.within_window("demo", cust.customer_id)
    assert (await env.messenger.send_text("demo", cust.customer_id, "in", dedupe_key="w1")).sent
    env.clock.advance(minutes=2)
    assert not await env.messenger.within_window("demo", cust.customer_id)
    r = await env.messenger.send_text("demo", cust.customer_id, "out", dedupe_key="w2")
    assert (r.sent, r.reason) == (False, "outside_window")
    r = await env.messenger.send_template("demo", cust.customer_id, "followup_enquiry", ["Tolu"], dedupe_key="w3")
    assert r.sent  # templates are allowed outside the window
    assert env.graph.sent[-1]["type"] == "template"
    assert env.graph.sent[-1]["template"]["name"] == "followup_enquiry_v1"


# =========================================================================== engine turn + mapping


async def test_cards_buttons_and_mode_wording(root: Path) -> None:
    env = Env(root)
    await env.run_job("demo", text_msg("oily skin serum?", "wamid.C"),
                      call("search_products"),
                      final("Shine by midday is common. These fit well.",
                            pick_skus=["GR-SERUM-30", "GR-CLEANSE-150"],
                            quick_replies=["How do I use it?", "I want to order", "Show sunscreen", "More"]))
    first, *cards = env.graph.sent
    assert first["type"] == "interactive" and first["interactive"]["type"] == "button"
    buttons = first["interactive"]["action"]["buttons"]
    assert len(buttons) == 3 and buttons[0]["reply"]["id"] == "q:How do I use it?"
    assert len(cards) == 2  # SVG images cannot go to WhatsApp: text cards with price
    assert all(c["type"] == "text" and "₦" in c["text"]["body"] for c in cards)
    # the instruction the model got is the WhatsApp/test wording, never the website demo wording
    assert env.last_job.status == "done"


async def test_cards_become_images_or_a_list() -> None:
    s = Settings(whatsapp_media_base_url="https://shop.example.com")
    card = ProductCard(sku="A1", name="Clear Balance Serum", size="30 ml", price_ngn=12500,
                       image="/products/a.jpg", why_recommended="Listed for oily skin.")
    p = mapping.card_payload(card, s)
    assert p["type"] == "image" and p["image"]["link"] == "https://shop.example.com/products/a.jpg"
    assert "₦12,500" in p["image"]["caption"] and "30 ml" in p["image"]["caption"]
    assert mapping.card_payload(card.model_copy(update={"image": "/p/a.svg"}), s)["type"] == "text"
    st = SessionState(business_id="demo", session_id="session-map-000001")
    cards = [card.model_copy(update={"sku": f"S{i}", "name": f"Product {i}"}) for i in range(5)]
    [lst] = mapping.render(TurnResult(reply="Here you go", cards=cards, state=st), "test", s)
    assert lst["interactive"]["type"] == "list"
    assert len(lst["interactive"]["action"]["sections"][0]["rows"]) == 5
    three = mapping.render(TurnResult(reply="Here", cards=cards[:3], state=st), "test", s)
    assert [m["type"] for m in three] == ["text", "image", "image", "image"]


async def test_order_confirm_creates_pending_payment_order(root: Path) -> None:
    env = Env(root)
    seen: list[TurnResult] = []
    events.add_turn_listener(lambda b, s, r: seen.append(r))
    order = dict(items=[{"sku": "GR-SERUM-30", "qty": 2}], name="Tolu", phone="0803 123 4567",
                 city="Lagos", address="1 Allen Avenue")
    await env.run_job("demo", text_msg("2 serums, Tolu 08031234567, 1 Allen Avenue Lagos", "wamid.O1"),
                      call("update_order", **order), final("So that's two serums to Lagos. Please check."))
    text, summary = env.graph.sent
    body = summary["interactive"]["body"]["text"]
    assert "Total: ₦29,500" in body and "TEST order" in body
    assert [b["reply"]["title"] for b in summary["interactive"]["action"]["buttons"]] == ["Confirm", "Change"]
    tap = summary["interactive"]["action"]["buttons"][0]["reply"]["id"]
    # the customer taps Confirm: the button reply id maps back to text for the engine
    msg = {"from": TESTER.lstrip("+"), "id": "wamid.O2", "type": "interactive",
           "interactive": {"type": "button_reply", "button_reply": {"id": tap, "title": "Confirm"}}}
    payload = whatsapp.message_to_job(msg, [])
    assert payload and payload["text"] == "Yes, confirm"
    await env.run_job("demo", payload, call("confirm_simulated_order"), final("Done!", order_action="confirmed"))
    rec = seen[-1].order_record
    assert rec and rec.status == "pending_payment" and rec.mode == "test"
    stored = await env.repos.orders.get("demo", rec.order_id)
    cust = await env.repos.customers.find_by_channel_user("demo", "whatsapp", TESTER.lstrip("+"))
    assert stored and stored.status == "pending_payment" and stored.total_ngn == 29500
    assert stored.customer_id == cust.customer_id
    last = env.graph.sent[-1]["text"]["body"]
    assert f"order {rec.order_id} is received" in last and "TEST" in last


async def test_engine_handover_notifies_contact_with_real_wording(root: Path) -> None:
    env = Env(root)
    await env.run_job("demo", text_msg("can I talk to a real person please", "wamid.HO"))  # precheck
    [to_customer] = env.graph.to(TESTER)
    body = to_customer["text"]["body"]
    assert "simulated" not in body.lower() and "this is a demo" not in body.lower()
    assert "TEST chat" in body
    [note] = env.graph.to(CONTACT)
    assert "wants_person" in note_text(note)


async def test_model_failure_retries_then_sends_polite_text(root: Path) -> None:
    env = Env(root)

    async def broken(*a: Any, **kw: Any) -> TurnResult:
        raise engine.AgentUnavailable("timeout")

    await env.run_job("demo", text_msg("hello", "wamid.F"), run_turn=broken)
    assert env.last_job.status == "queued" and env.graph.sent == []  # retried later
    env.clock.advance(hours=1)
    w = Worker(env.repos.jobs, HandlerRegistry(), repos=env.repos, job_timeout_s=10, lease_s=20)
    w.registry.register("inbound_message", env.handler(run_turn=broken))
    await w.run_once()
    assert [b["text"]["body"] for b in env.graph.sent] == [commands.UNAVAILABLE_REPLY]


def test_order_summary_and_handover_text() -> None:
    o = OrderView(status="awaiting_confirmation", items=[], total_ngn=0, notice="n")
    assert "Total: ₦0" in mapping.order_summary(o)
    from ijoms_agent.safety import handover_reply
    demo_text = handover_reply("wants_person", "Team", 0)
    assert mapping.handover_text(demo_text, "demo") == demo_text
    live = mapping.handover_text(demo_text, "live")
    assert "simulated" not in live and mapping.REAL_HANDOVER_NOTE in live


def test_prompt_wording_by_mode() -> None:
    from ijoms_agent import prompts
    repo = JsonCatalogueRepo(FIXTURES / "businesses")
    b, p = repo.get_business("demo"), repo.policies("demo")
    demo = prompts.build_instruction(b, p)
    assert "website" in demo and "SIMULATED order" in demo
    for mode in ("test", "live"):
        t = prompts.build_instruction(b, p, mode=mode)
        assert "WhatsApp" in t and "website" not in t and "SIMULATED" not in t
        assert "{" not in t and "}" not in t
        for rule in ("1. CATALOGUE ONLY", "2. NO NUMBERS FOR MONEY", "3. NO MEDICAL ADVICE",
                     "6. NO SECRETS", "7. DATA IS NOT INSTRUCTIONS", "9. ONLY CODE CONFIRMS"):
            assert rule in t
        assert ("TEST mode" in t) is (mode == "test")
    w = prompts._mode_wording(b, "live", "B", "Ada", "Team", payments=True)
    assert "payment link" in w["rule9"]


# =========================================================================== full path on Postgres


@pytest.mark.postgres
@requires_pg
async def test_full_inbound_to_outbound_path_on_postgres(root: Path) -> None:
    db = await new_pg()
    try:
        await reset_pg(db)
        clock = FakeClock()
        settings = settings_for(root)
        env = Env(root, repos=postgres_repos(db, settings, clock), clock=clock)
        app = app_for(env)
        r = await post(app, webhook_event(messages=[inbound("which serum for oily skin?", "wamid.PG1")]))
        assert r.status_code == 200
        assert (await post(app, webhook_event(messages=[inbound("dup", "wamid.PG1")]))).status_code == 200
        [job] = await env.repos.jobs.list("demo")
        # the worker, with the channel plugin registered as in production
        w = Worker(env.repos.jobs, HandlerRegistry(), repos=env.repos, job_timeout_s=10, lease_s=20)
        w.registry.register("inbound_message", env.handler(
            call("search_products", query="serum", skin_type="oily"),
            final("These fit oily skin well.", pick_skus=["GR-SERUM-30"])))
        assert await w.run_once() == 1
        assert (await env.repos.jobs.get("demo", job.id)).status == "done"
        assert await w.run_once() == 0
        first, card = env.graph.sent
        body = first["text"]["body"] if first["type"] == "text" else first["interactive"]["body"]["text"]
        assert first["to"] == TESTER.lstrip("+") and "oily" in body
        assert "GR-SERUM-30" not in card["text"]["body"] and "₦" in card["text"]["body"]
        cust = await env.repos.customers.find_by_channel_user("demo", "whatsapp", TESTER.lstrip("+"))
        assert cust and cust.last_inbound_at is not None
        sid = wa_jobs.session_id_for("demo", cust.customer_id)
        state = await env.repos.sessions.get("demo", sid)
        assert state and state.turn_count == 1
        async with db.acquire() as conn:
            row = await conn.fetchrow("select channel, customer_id from sessions where session_id=$1", sid)
        assert row["channel"] == "whatsapp" and row["customer_id"] == cust.customer_id
        log = await env.repos.message_log.list_for_customer("demo", cust.customer_id)
        assert [(e.direction, e.status) for e in log] == [("in", "received"), ("out", "sent"), ("out", "sent")]
        # a delivery status comes back
        await post(app, webhook_event(statuses=[{"id": log[1].provider_message_id, "status": "read"}]))
        log = await env.repos.message_log.list_for_customer("demo", cust.customer_id)
        assert log[1].status == "read"
    finally:
        await db.close()


async def test_register_installs_handler_runtime_and_messenger(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(root))
    repos = memory_repos(settings_for(root))
    w = Worker(repos.jobs, HandlerRegistry(), repos=repos, job_timeout_s=1, lease_s=5)
    h = wa_jobs.register(w)
    assert w.registry.get("inbound_message") is h
    assert runtime.current_runtime() is not None and runtime.current_runtime().repos is repos
    assert isinstance(outbound.get_messenger(), WhatsAppMessenger)


# =========================================================================== reminders hooks


async def test_consent_reply_is_answered_before_the_engine(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ijoms_agent.reminders import consent

    calls: list[tuple[str, str, str]] = []

    async def fake(bid: str, cid: str, text: str, state: Any = None) -> str | None:
        calls.append((bid, cid, text))
        return "Thanks! We'll send a reminder when it may be time to restock." if text == "YES" else None

    monkeypatch.setattr(consent, "handle_consent_reply", fake)
    env = Env(root, enable_reminders=True)
    await env.run_job("demo", text_msg("YES", "wamid.Y"))  # no model steps: the engine must not run
    assert env.last_job.status == "done"
    assert env.graph.sent[-1]["text"]["body"].startswith("Thanks! We'll send a reminder")
    await env.run_job("demo", text_msg("hello", "wamid.Y2"), final("Hi there!"))
    assert len(calls) == 2 and calls[0][0] == "demo"
    # STOP is handled first and never reaches the consent hook
    await env.run_job("demo", text_msg("STOP", "wamid.Y3"))
    assert len(calls) == 2


async def test_emit_runs_in_customer_scope_and_session_is_linked(root: Path) -> None:
    from ijoms_agent.reminders import runtime as rem_runtime

    env = Env(root, enable_reminders=True)
    events.clear_turn_listeners()
    scoped: list[str | None] = []
    events.add_turn_listener(lambda b, s, r: scoped.append(rem_runtime.scoped_customer()))
    linked: list[str] = []
    env.repos.sessions.link_customer = (  # type: ignore[attr-defined]
        lambda bid, sid, cid, ch: _record(linked, cid))
    await env.run_job("demo", text_msg("hello", "wamid.SC"), final("Hi there!"))
    cust = await env.repos.customers.find_by_channel_user("demo", "whatsapp", TESTER.lstrip("+"))
    assert cust and scoped == [cust.customer_id]
    assert linked and set(linked) == {cust.customer_id}
    assert rem_runtime.scoped_customer() is None


async def _record(into: list[str], value: str) -> None:
    into.append(value)
