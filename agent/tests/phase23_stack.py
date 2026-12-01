"""The whole Phase 2/3 stack for acceptance and red-team tests: the REAL web app (create_app with
WhatsApp, Paystack and reminders switched on) and the REAL worker (job queue + scheduler hooks), on
the InMemory repos or a real Postgres. Only the outside world is faked:

* Meta Graph API and Paystack: ``httpx.MockTransport`` (``Graph`` and ``FakePaystack``);
* the model: ``FakeLlm`` (scripted steps, added per turn with ``Stack.say``);
* time: one ``FakeClock`` shared by repos, messenger, payments, reminders and the worker.

Two businesses: ``demo`` (A, phone id PID_A) and ``demo2`` (B, PID_B), both in TEST mode with every
template named, Paystack enabled with their own sk_test_ keys, and the handover contact CONTACT.
Product images are PNG under https://shop.example.com so cards go out as WhatsApp image messages.
"""

from __future__ import annotations

import functools
import json
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from ijoms_agent import channels_config as cc
from ijoms_agent import engine, events
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.channels import jobs as wa_jobs
from ijoms_agent.channels import outbound, runtime, whatsapp
from ijoms_agent.channels.graph_client import GraphClient
from ijoms_agent.channels.messenger import WhatsAppMessenger
from ijoms_agent.config import Settings
from ijoms_agent.db import Database
from ijoms_agent.payments import flow
from ijoms_agent.payments import jobs as pay_jobs
from ijoms_agent.payments import runtime as pay_runtime
from ijoms_agent.reminders import planning, sender
from ijoms_agent.reminders import runtime as rem_runtime
from ijoms_agent.repos import Customer, Repos, memory_repos, postgres_repos
from ijoms_agent.service import create_app
from ijoms_agent.testing.fake_llm import FakeLlm
from ijoms_agent.webhooks import signature_hex
from ijoms_agent.worker import HandlerRegistry, Worker
from tests.conftest_pg import FakeClock, new_pg, requires_pg, reset_pg
from tests.test_payments_flow import FakePaystack
from tests.test_service_api import FakeEngine, client_for
from tests.test_whatsapp_channel import Graph, sign, webhook_event

FIXTURES = Path(__file__).resolve().parent / "fixtures"
A, B = "demo", "demo2"
PID_A, PID_B = "100000000000001", "100000000000002"
PIDS = {A: PID_A, B: PID_B}
TESTER = "+2348031234567"
STRANGER = "+2348039999999"
CONTACT = "+2348030000002"
APP_SECRET = "wa-app-secret-for-tests"
VERIFY = "verify-me-123"
KEYS = {A: "sk_test_aaaaaaaaaaaaaaaaaaaa", B: "sk_test_bbbbbbbbbbbbbbbbbbbb"}
MEDIA = "https://shop.example.com"
ALL_TEMPLATES = cc.ALL_TEMPLATE_KINDS
ORDER = dict(items=[{"sku": "GR-SERUM-30", "qty": 2}], name="Tolu", phone="0803 123 4567",
             city="Lagos", address="1 Allen Avenue")
ORDER_TOTAL = 29500  # 2 x 12,500 + Lagos delivery, computed by code from the catalogue

STACK_BACKENDS = [
    pytest.param("memory", id="memory"),
    pytest.param("postgres", id="postgres", marks=[pytest.mark.postgres, requires_pg]),
]


def channels(mode: str = "test", pid: str = PID_A, **extra: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "mode": mode,
        "whatsapp": {"phone_number_id": pid, "test_recipients": [TESTER, CONTACT],
                     "templates": {k: f"{k}_v1" for k in ALL_TEMPLATES}},
        "paystack": {"enabled": True, "callback_url": "https://shop.example.com/paid"},
        "handover": {"whatsapp_notify_e164": CONTACT}}
    cfg.update(extra)
    return cfg


def write_channels(root: Path, bid: str, cfg: dict[str, Any]) -> None:
    (root / bid / "channels.json").write_text(json.dumps(cfg), encoding="utf-8")
    whatsapp.clear_route_cache()


def png_images(root: Path) -> None:
    for products in root.glob("*/products.json"):
        data = json.loads(products.read_text(encoding="utf-8"))
        for p in data:
            if p.get("image"):
                p["image"] = p["image"].rsplit(".", 1)[0] + ".png"
        products.write_text(json.dumps(data), encoding="utf-8")


def build_root(tmp_path: Path) -> Path:
    root = tmp_path / "businesses"
    shutil.copytree(FIXTURES / "businesses" / "demo", root / A)
    shutil.copytree(FIXTURES / "demo2", root / B)
    png_images(root)
    write_channels(root, A, channels("test", PID_A))
    write_channels(root, B, channels("test", PID_B))
    return root


def set_env(mp: pytest.MonkeyPatch) -> None:
    mp.setenv("WHATSAPP_APP_SECRET", APP_SECRET)
    mp.setenv("WHATSAPP_VERIFY_TOKEN", VERIFY)
    for bid in (A, B):
        mp.setenv(cc.whatsapp_token_env(bid), f"tok-{bid}-SECRET")
        mp.setenv(cc.paystack_secret_env(bid), KEYS[bid])
    mp.delenv("PAYSTACK_SECRET", raising=False)


async def _no_sleep(_: float) -> None:
    return None


def charge_body(bid: str, ref: str, *, event: str = "charge.success", amount: int = ORDER_TOTAL * 100,
                meta: dict[str, Any] | None = None, currency: str = "NGN") -> bytes:
    return json.dumps({"event": event, "data": {
        "reference": ref, "amount": amount, "currency": currency, "status": "success",
        "metadata": meta if meta is not None else {"business_id": bid, "order_id": ref}}}).encode()


def paystack_sig(body: bytes, bid: str = A, key: str | None = None) -> str:
    return signature_hex(body, key or KEYS[bid], "sha512")


@dataclass
class Stack:
    kind: str
    root: Path
    clock: FakeClock
    settings: Settings
    repos: Repos
    db: Database | None
    graph: Graph
    paystack: FakePaystack
    messenger: WhatsAppMessenger
    fake: FakeLlm
    worker: Worker
    app: Any
    catalogue: JsonCatalogueRepo
    paid_events: list[tuple[str, str]] = field(default_factory=list)

    # ---------------------------------------------------------------- web side
    async def post_whatsapp(self, event: dict[str, Any] | bytes, sig: str | None = "auto",
                            headers: dict[str, str] | None = None) -> httpx.Response:
        body = event if isinstance(event, bytes) else json.dumps(event).encode()
        h = {"content-type": "application/json", **(headers or {})}
        if sig == "auto":
            h["x-hub-signature-256"] = sign(body)
        elif sig is not None:
            h["x-hub-signature-256"] = sig
        async with client_for(self.app) as c:
            return await c.post(whatsapp.PATH, content=body, headers=h)

    async def post_paystack(self, body: bytes, sig: str | None = "auto", bid: str = A) -> httpx.Response:
        h = {"content-type": "application/json"}
        if sig == "auto":
            h["x-paystack-signature"] = paystack_sig(body, bid)
        elif sig is not None:
            h["x-paystack-signature"] = sig
        async with client_for(self.app) as c:
            return await c.post("/v1/payments/paystack/webhook", content=body, headers=h)

    async def get(self, path: str, **params: str) -> httpx.Response:
        async with client_for(self.app) as c:
            return await c.get(path, params=params)

    # ---------------------------------------------------------------- worker side
    async def drain(self, schedulers: bool = True, rounds: int = 20) -> int:
        """Run the scheduler hooks, then every due job, until nothing is due. Returns jobs run."""
        n = 0
        for _ in range(rounds):
            if schedulers:
                await self.worker.run_schedulers()
            got = await self.worker.run_once()
            n += got
            if not got:
                return n
        raise AssertionError("jobs kept coming")

    async def say(self, text: str, *steps: Any, mid: str, phone: str = TESTER, bid: str = A,
                  name: str = "Tolu") -> list[dict[str, Any]]:
        """One customer message through the webhook and the worker. Returns what was sent to them."""
        self.fake.add(*steps)
        before = len(self.graph.sent)
        msg = {"from": phone.lstrip("+"), "id": mid, "type": "text", "text": {"body": text}}
        ev = webhook_event(PIDS[bid], messages=[msg], phone=phone)
        ev["entry"][0]["changes"][0]["value"]["contacts"][0]["profile"]["name"] = name
        r = await self.post_whatsapp(ev)
        assert r.status_code == 200, r.text
        await self.drain()
        assert self.fake.remaining == 0, "the engine did not use every scripted step"
        return [m for m in self.graph.sent[before:] if m["to"] == phone.lstrip("+")]

    async def customer(self, bid: str = A, phone: str = TESTER) -> Customer:
        c = await self.repos.customers.find_by_channel_user(bid, "whatsapp", phone.lstrip("+"))
        assert c is not None
        return c

    def sent_to(self, phone: str) -> list[dict[str, Any]]:
        return self.graph.to(phone)


async def build_stack(kind: str, tmp_path: Path, mp: pytest.MonkeyPatch,
                      **settings_kw: Any) -> AsyncIterator[Stack]:
    set_env(mp)
    mp.setattr(engine, "RETRY_BACKOFF_S", 0)
    root = build_root(tmp_path)
    clock = FakeClock()
    base: dict[str, Any] = dict(
        data_dir=root, enable_whatsapp=True, enable_paystack=True, enable_reminders=True,
        whatsapp_retry_base_s=0, retry_attempts=1, model_attempt_timeout_s=10, request_timeout_s=10,
        worker_max_attempts=3, worker_backoff_base_s=1, paystack_backoff_s=0,
        whatsapp_media_base_url=MEDIA, session_ttl_s=90 * 24 * 3600)
    base.update(settings_kw)
    settings = Settings(**base)
    db: Database | None = None
    if kind == "postgres":
        db = await new_pg()
        await reset_pg(db)
        repos = postgres_repos(db, settings, clock)
    else:
        repos = memory_repos(settings, clock)
    catalogue = JsonCatalogueRepo(root)

    events.clear_turn_listeners()
    events.clear_order_paid_listeners()
    outbound.clear_messengers()
    whatsapp.clear_route_cache()

    rt = runtime.Runtime(settings, repos, catalogue, clock)
    runtime.set_runtime(rt)
    graph = Graph()
    messenger = WhatsAppMessenger(rt, GraphClient(settings, transport=graph.transport(), sleep=_no_sleep))
    outbound.set_messenger("whatsapp", messenger)
    paystack = FakePaystack()
    pay_runtime.configure(pay_runtime.PaymentsRuntime(
        settings=settings, repos=repos, transport=httpx.MockTransport(paystack.handler),
        messengers={"whatsapp": messenger}, clock=clock))
    rem_runtime.configure(rem_runtime.Runtime(repos, catalogue, root, clock=clock, messenger=messenger,
                                              db=db))
    # listeners exactly as the plugins register them at import (the import ran once per process)
    events.add_turn_listener(flow.on_turn)
    planning.install()

    fake = FakeLlm([])
    worker = Worker(repos.jobs, HandlerRegistry(), repos=repos, job_timeout_s=10, lease_s=20,
                    scheduler_interval_s=60)
    worker.registry.register("inbound_message", wa_jobs.InboundHandler(
        rt, messenger, run_turn=functools.partial(engine.run_turn, llm=fake, settings=settings)))
    pay_jobs.register(worker)
    worker.registry.register("send_followup", sender.handle_job)
    worker.registry.register("send_reminder", sender.handle_job)
    worker.add_scheduler(sender.schedule_due)

    app = create_app(settings, engine=FakeEngine(), configure_logging=False)
    app.state.channel_runtime = rt
    stack = Stack(kind, root, clock, settings, repos, db, graph, paystack, messenger, fake, worker, app,
                  catalogue)

    async def on_paid(bid: str, oid: str) -> None:
        stack.paid_events.append((bid, oid))

    events.add_order_paid_listener(on_paid)
    try:
        yield stack
    finally:
        events.clear_turn_listeners()
        events.clear_order_paid_listeners()
        outbound.clear_messengers()
        runtime.set_runtime(None)
        pay_runtime.reset()
        rem_runtime.reset()
        whatsapp.clear_route_cache()
        if db is not None:
            await db.close()


def template_of(msg: dict[str, Any]) -> tuple[str, list[str]]:
    tpl = msg["template"]
    params = [p["text"] for p in (tpl.get("components") or [{}])[0].get("parameters", [])]
    return tpl["name"], params


def body_of(msg: dict[str, Any]) -> str:
    if msg["type"] == "text":
        return msg["text"]["body"]
    if msg["type"] == "interactive":
        return msg["interactive"]["body"]["text"]
    if msg["type"] == "image":
        return msg["image"].get("caption", "")
    if msg["type"] == "template":
        return " | ".join(template_of(msg)[1])
    raise AssertionError(msg["type"])


__all__ = ["A", "ALL_TEMPLATES", "APP_SECRET", "B", "CONTACT", "KEYS", "MEDIA", "ORDER", "ORDER_TOTAL",
           "PIDS", "PID_A", "PID_B", "STACK_BACKENDS", "STRANGER", "TESTER", "VERIFY", "Stack",
           "body_of", "build_root", "build_stack", "channels", "charge_body", "paystack_sig",
           "set_env", "template_of", "write_channels"]
