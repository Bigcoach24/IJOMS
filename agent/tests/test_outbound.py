"""The shared outbound interface (channels/outbound.py) and the Graph client: every refusal reason,
dedupe, the NullMessenger registry, retries on 429/5xx, and no token or text in logs."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from ijoms_agent.channels import outbound
from ijoms_agent.channels.graph_client import GraphClient, GraphError
from ijoms_agent.channels.messenger import WhatsAppMessenger
from ijoms_agent.channels.outbound import NullMessenger, SendResult, get_messenger, set_messenger
from ijoms_agent.config import Settings
from tests.test_whatsapp_channel import (  # noqa: F401  (fixtures)
    CONTACT, TESTER, Env, Graph, _clean, _no_sleep, anyio_backend, channels, root, write_channels,
)

pytestmark = pytest.mark.anyio


async def _customer(env: Env, phone: str = TESTER, inbound: bool = True) -> str:
    c = await env.repos.customers.get_or_create("demo", "whatsapp", phone.lstrip("+"), phone_e164=phone)
    if inbound:
        await env.repos.customers.touch_inbound("demo", c.customer_id)
    return c.customer_id


# --------------------------------------------------------------------------- registry


async def test_null_messenger_when_whatsapp_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    outbound.clear_messengers()
    monkeypatch.setenv("ENABLE_WHATSAPP", "false")
    m = get_messenger()
    assert isinstance(m, NullMessenger)
    assert await m.send_text("demo", "C-1", "hi", dedupe_key="k") == SendResult(False, "channel_disabled", None)
    assert (await m.send_template("demo", "C-1", "order_paid", [], dedupe_key="k")).reason == "channel_disabled"
    assert await m.within_window("demo", "C-1") is False
    assert isinstance(get_messenger("sms"), NullMessenger)


async def test_enabled_gives_the_whatsapp_messenger_and_set_messenger_overrides(
        monkeypatch: pytest.MonkeyPatch) -> None:
    outbound.clear_messengers()
    monkeypatch.setenv("ENABLE_WHATSAPP", "true")
    assert isinstance(get_messenger(), WhatsAppMessenger)
    fake = NullMessenger()
    set_messenger("whatsapp", fake)
    assert get_messenger() is fake
    set_messenger("whatsapp", None)
    assert get_messenger() is not fake


# --------------------------------------------------------------------------- refusals


async def test_send_text_and_buttons_inside_window(root: Path) -> None:
    env = Env(root)
    cid = await _customer(env)
    r = await env.messenger.send_text("demo", cid, "Your link is ready", buttons=["Pay now", "Later"],
                                      dedupe_key="b1")
    assert r.sent and r.provider_message_id == "wamid.OUT1"
    [msg] = env.graph.sent
    assert msg["to"] == TESTER.lstrip("+") and msg["interactive"]["type"] == "button"
    assert [b["reply"]["title"] for b in msg["interactive"]["action"]["buttons"]] == ["Pay now", "Later"]
    [log] = await env.repos.message_log.list_for_customer("demo", cid)
    assert (log.direction, log.status, log.provider_message_id) == ("out", "sent", "wamid.OUT1")


async def test_dedupe_key_sends_once(root: Path) -> None:
    env = Env(root)
    cid = await _customer(env)
    a = await env.messenger.send_template("demo", cid, "payment_link", ["x"], dedupe_key="pay:ORD-1")
    b = await env.messenger.send_template("demo", cid, "payment_link", ["x"], dedupe_key="pay:ORD-1")
    assert a.sent and (b.sent, b.reason) == (True, "duplicate") and env.graph.calls == 1
    # the key is per business
    other = await env.repos.customers.get_or_create("demo2", "whatsapp", TESTER.lstrip("+"), phone_e164=TESTER)
    c = await env.messenger.send_template("demo2", other.customer_id, "payment_link", ["x"], dedupe_key="pay:ORD-1")
    assert c.sent and c.reason is None and env.graph.calls == 2


@pytest.mark.parametrize("key,reason", [("not_a_template", "unknown_template")])
async def test_unknown_template(root: Path, key: str, reason: str) -> None:
    env = Env(root)
    cid = await _customer(env)
    assert (await env.messenger.send_template("demo", cid, key, [], dedupe_key="t")).reason == reason


async def test_template_not_configured_unknown_customer_and_no_token(root: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = channels("test")
    cfg["whatsapp"]["templates"]["order_paid"] = None
    write_channels(root, "demo", cfg)
    env = Env(root)
    cid = await _customer(env)
    r = await env.messenger.send_template("demo", cid, "order_paid", [], dedupe_key="t1")
    assert r.reason == "template_not_configured"
    assert (await env.messenger.send_text("demo", "C-NOPE", "x", dedupe_key="t2")).reason == "unknown_customer"
    monkeypatch.delenv("WHATSAPP_TOKEN__DEMO")
    assert (await env.messenger.send_text("demo", cid, "x", dedupe_key="t3")).reason == "no_token"
    assert env.graph.calls == 0


async def test_opted_out_blocks_only_non_transactional(root: Path) -> None:
    env = Env(root)
    cid = await _customer(env)
    await env.repos.customers.opt_out("demo", cid)
    for key in ("followup_enquiry", "followup_unfinished_order", "reorder_reminder"):
        r = await env.messenger.send_template("demo", cid, key, [], dedupe_key=key)
        assert (r.sent, r.reason) == (False, "opted_out")
    for key in ("payment_link", "order_paid"):
        assert (await env.messenger.send_template("demo", cid, key, ["a"], dedupe_key=key)).sent


async def test_outside_window_and_not_allow_listed_and_live_mode(root: Path) -> None:
    env = Env(root)
    cid = await _customer(env, inbound=False)
    assert (await env.messenger.send_text("demo", cid, "x", dedupe_key="o1")).reason == "outside_window"
    stranger = await _customer(env, "+2348039999999")
    assert (await env.messenger.send_text("demo", stranger, "x", dedupe_key="o2")).reason == "not_allow_listed"
    write_channels(root, "demo", channels("live"))  # live: no allow-list
    assert (await env.messenger.send_text("demo", stranger, "x", dedupe_key="o3")).sent


async def test_notify_number_rules(root: Path) -> None:
    env = Env(root)
    # the exact call the payments package makes
    r = await env.messenger.notify_number("demo", CONTACT, "Order ORD-1 paid", dedupe_key="n1")
    assert r.sent and env.graph.sent[-1]["to"] == CONTACT.lstrip("+")
    # the contact has not written to the business number: outside the window, the template goes
    assert env.graph.sent[-1]["type"] == "template"
    assert env.graph.sent[-1]["template"]["name"] == "handover_alert_v1"
    assert (await env.messenger.notify_number("demo", CONTACT, "again", dedupe_key="n1")).reason == "duplicate"
    r = await env.messenger.notify_number("demo", "+2348039999999", "x", dedupe_key="n2")
    assert (r.sent, r.reason) == (False, "not_allow_listed")
    write_channels(root, "demo", channels("live"))
    assert (await env.messenger.notify_number("demo", "+2348039999999", "x", dedupe_key="n3")).sent
    write_channels(root, "demo", channels("demo"))
    r = await env.messenger.notify_number("demo", CONTACT, "x", dedupe_key="n4")
    assert (r.sent, r.reason) == (False, "demo_business")
    assert (await NullMessenger().notify_number("demo", CONTACT, "x", dedupe_key="n5")).reason == "channel_disabled"


async def test_notify_number_free_text_only_inside_the_contacts_window(root: Path) -> None:
    env = Env(root)
    contact = await env.repos.customers.get_or_create("demo", "whatsapp", CONTACT.lstrip("+"),
                                                      phone_e164=CONTACT)
    await env.repos.customers.touch_inbound("demo", contact.customer_id)
    assert (await env.messenger.notify_number("demo", CONTACT, "line 1\nline 2", dedupe_key="w1")).sent
    assert env.graph.sent[-1]["type"] == "text" and env.graph.sent[-1]["text"]["body"] == "line 1\nline 2"
    env.clock.advance(hours=25)
    assert (await env.messenger.notify_number("demo", CONTACT, "line 1\nline 2", dedupe_key="w2")).sent
    tpl = env.graph.sent[-1]["template"]
    assert tpl["name"] == "handover_alert_v1"
    assert tpl["components"][0]["parameters"] == [{"type": "text", "text": "line 1 line 2"}]
    cfg = channels("test")
    del cfg["whatsapp"]["templates"]["handover_alert"]
    write_channels(root, "demo", cfg)
    r = await env.messenger.notify_number("demo", CONTACT, "x", dedupe_key="w3")
    assert (r.sent, r.reason) == (False, "outside_window") and len(env.graph.sent) == 2


async def test_send_failure_is_a_refusal_not_an_exception(root: Path) -> None:
    env = Env(root, graph=Graph(fail=[500, 500, 500]))
    cid = await _customer(env)
    r = await env.messenger.send_text("demo", cid, "x", dedupe_key="f1")
    assert (r.sent, r.reason) == (False, "send_failed") and env.graph.calls == 3
    [log] = await env.repos.message_log.list_for_customer("demo", cid)
    assert log.status == "failed"
    # not recorded as sent: the same key can be tried again later
    assert (await env.messenger.send_text("demo", cid, "x", dedupe_key="f1")).sent


# --------------------------------------------------------------------------- graph client


def _client(handler, **kw) -> GraphClient:  # type: ignore[no-untyped-def]
    s = Settings(whatsapp_retry_base_s=0, whatsapp_graph_version="v99.0", **kw)
    return GraphClient(s, transport=httpx.MockTransport(handler), sleep=_no_sleep)


async def test_graph_retries_429_and_5xx_then_succeeds(caplog: pytest.LogCaptureFixture) -> None:
    seen: list[httpx.Request] = []
    codes = [429, 503]

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if codes:
            return httpx.Response(codes.pop(0), json={"error": {"code": 80007, "message": "secret text"}})
        return httpx.Response(200, json={"messages": [{"id": "wamid.X"}]})

    caplog.set_level(logging.DEBUG)
    mid = await _client(handler).send("123", SecretStr("TOKEN-xyz"), {"to": "234", "text": {"body": "PRIVATE"}})
    assert mid == "wamid.X" and len(seen) == 3
    assert str(seen[0].url) == "https://graph.facebook.com/v99.0/123/messages"
    assert seen[0].headers["authorization"] == "Bearer TOKEN-xyz"
    logs = caplog.text + "".join(str(r.__dict__) for r in caplog.records)
    assert "TOKEN-xyz" not in logs and "PRIVATE" not in logs and "secret text" not in logs


async def test_graph_does_not_retry_other_4xx() -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json={"error": {"code": 131047}})

    with pytest.raises(GraphError) as ei:
        await _client(handler).send("123", SecretStr("t"), {})
    assert calls == 1 and ei.value.status == 400 and ei.value.code == 131047


async def test_graph_network_errors_are_retried_then_raise() -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("down")

    with pytest.raises(GraphError) as ei:
        await _client(handler, whatsapp_send_attempts=2).send("123", SecretStr("t"), {})
    assert calls == 2 and ei.value.status == 0
