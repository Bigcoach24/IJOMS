"""``WhatsAppMessenger``: the real ``OutboundMessenger`` (see outbound.py for the rules it enforces).

Besides the shared interface it has two helpers the inbound job uses:

    await m.send_payloads(bid, cid, [payload, ...], dedupe_key="in:<wamid>")   # free-form replies
    await m.notify_number(bid, "+234...", text, dedupe_key="handover:<wamid>")  # handover contact

Every send goes through ``_gate`` (mode, allow-list, window, consent, template) and ``_deliver``
(dedupe, token, Graph call, message_log metadata). Nothing here logs text, phones or tokens.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from .. import channels_config
from ..channels_config import ALL_TEMPLATE_KINDS, ChannelsConfig, ChannelsConfigError
from ..logging_setup import LOGGER_NAME, get_logger, log_event
from ..repos import Customer
from .graph_client import GraphClient, GraphError
from .outbound import NON_TRANSACTIONAL_TEMPLATES, WINDOW_HOURS, SendResult
from .runtime import Runtime, get_runtime

logger = get_logger(f"{LOGGER_NAME}.whatsapp")

MAX_TEXT = 4096
MAX_BUTTON_BODY = 1024
MAX_BUTTON_TITLE = 20
MAX_BUTTONS = 3
PROVIDER = "whatsapp"


def _cut(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def text_payload(text: str) -> dict[str, Any]:
    return {"type": "text", "text": {"body": _cut(text, MAX_TEXT), "preview_url": False}}


def button_id(text: str) -> str:
    """Reply-button / list-row ids carry the text fed back to the engine when tapped."""
    return "q:" + " ".join(text.split())[:200]


def buttons_payload(body: str, buttons: list[str] | list[tuple[str, str]]) -> dict[str, Any]:
    """Up to 3 reply buttons. Each button is a text, or (title shown, text sent back when tapped)."""
    out, seen = [], set()
    for b in buttons:
        title, back = (b, b) if isinstance(b, str) else b
        title = _cut(" ".join(title.split()), MAX_BUTTON_TITLE)
        if not title or title.lower() in seen:
            continue
        seen.add(title.lower())
        out.append({"type": "reply", "reply": {"id": button_id(back), "title": title}})
        if len(out) == MAX_BUTTONS:
            break
    if not out:
        return text_payload(body)
    return {"type": "interactive", "interactive": {
        "type": "button", "body": {"text": _cut(body, MAX_BUTTON_BODY)}, "action": {"buttons": out}}}


def template_payload(name: str, language: str, params: list[str]) -> dict[str, Any]:
    tpl: dict[str, Any] = {"name": name, "language": {"code": language}}
    if params:
        tpl["components"] = [{"type": "body", "parameters": [
            {"type": "text", "text": _cut(str(p), 1024)} for p in params]}]
    return {"type": "template", "template": tpl}


def wa_to(phone_e164: str) -> str:
    return phone_e164.lstrip("+")


def customer_phone(c: Customer) -> str | None:
    if c.phone_e164:
        return c.phone_e164
    uid = c.channel_user_id or ""
    return "+" + uid if uid.isdigit() else None


class WhatsAppMessenger:
    def __init__(self, runtime: Runtime | None = None, client: GraphClient | None = None, *,
                 environ: Any = None) -> None:
        self._runtime = runtime
        self._client = client
        self._environ = environ  # tests: a dict instead of os.environ for the token lookup

    async def _rt(self) -> Runtime:
        return self._runtime if self._runtime is not None else await get_runtime()

    def _graph(self, rt: Runtime) -> GraphClient:
        if self._client is None:
            self._client = GraphClient(rt.settings)
        return self._client

    # ---------------------------------------------------------------- checks

    def _config(self, rt: Runtime, business_id: str) -> ChannelsConfig:
        return channels_config.load_channels(business_id, rt.settings.data_dir)

    async def within_window(self, business_id: str, customer_id: str) -> bool:
        rt = await self._rt()
        c = await rt.repos.customers.get(business_id, customer_id)
        return self._in_window(rt, c)

    @staticmethod
    def _in_window(rt: Runtime, c: Customer | None) -> bool:
        if c is None or c.last_inbound_at is None:
            return False
        return rt.clock() - c.last_inbound_at < timedelta(hours=WINDOW_HOURS)

    def _refuse(self, business_id: str, reason: str, kind: str) -> SendResult:
        log_event(logger, "whatsapp_send_refused", business_id=business_id, reason=reason, kind=kind)
        return SendResult(False, reason, None)

    async def _gate(self, rt: Runtime, business_id: str, customer_id: str, *, kind: str,
                    template_key: str | None = None
                    ) -> tuple[ChannelsConfig, Customer, str] | SendResult:
        try:
            cfg = self._config(rt, business_id)
        except ChannelsConfigError:
            return self._refuse(business_id, "config_invalid", kind)
        if cfg.mode == "demo":
            return self._refuse(business_id, "demo_business", kind)
        c = await rt.repos.customers.get(business_id, customer_id)
        if c is None:
            return self._refuse(business_id, "unknown_customer", kind)
        phone = customer_phone(c) if c.channel == "whatsapp" else None
        if phone is None:
            return self._refuse(business_id, "not_whatsapp_customer", kind)
        if cfg.mode == "test" and phone not in cfg.whatsapp.test_recipients:
            return self._refuse(business_id, "not_allow_listed", kind)
        if template_key is not None:
            if template_key not in ALL_TEMPLATE_KINDS:
                return self._refuse(business_id, "unknown_template", kind)
            if c.opted_out and template_key in NON_TRANSACTIONAL_TEMPLATES:
                return self._refuse(business_id, "opted_out", kind)
            if not getattr(cfg.whatsapp.templates, template_key):
                return self._refuse(business_id, "template_not_configured", kind)
        elif not self._in_window(rt, c):
            return self._refuse(business_id, "outside_window", kind)
        return cfg, c, phone

    # ---------------------------------------------------------------- delivery

    async def _deliver(self, rt: Runtime, business_id: str, cfg: ChannelsConfig, phone: str,
                       payload: dict[str, Any], *, dedupe_key: str, kind: str,
                       customer_id: str | None) -> SendResult:
        if not dedupe_key:
            raise ValueError("dedupe_key is required")
        event_id = "out:" + dedupe_key
        if await rt.repos.channel_events.seen(business_id, PROVIDER, event_id):
            return SendResult(True, "duplicate", None)
        pid = cfg.whatsapp.phone_number_id
        if not pid:
            return self._refuse(business_id, "no_phone_number_id", kind)
        secrets = channels_config.resolve_secrets(business_id, cfg, self._environ)
        if secrets.whatsapp_token is None:
            return self._refuse(business_id, "no_token", kind)
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": wa_to(phone),
                **payload}
        try:
            mid = await self._graph(rt).send(pid, secrets.whatsapp_token, body, business_id=business_id)
        except GraphError as exc:
            await rt.repos.message_log.log(business_id, direction="out", kind=kind, status="failed",
                                           customer_id=customer_id)
            log_event(logger, "whatsapp_send_failed", logging.WARNING, business_id=business_id,
                      kind=kind, status=exc.status, code=exc.code)
            return SendResult(False, "send_failed", None)
        await rt.repos.channel_events.record(business_id, PROVIDER, event_id)
        await rt.repos.message_log.log(business_id, direction="out", kind=kind, status="sent",
                                       customer_id=customer_id, provider_message_id=mid)
        log_event(logger, "whatsapp_sent", business_id=business_id, kind=kind)
        return SendResult(True, None, mid)

    # ---------------------------------------------------------------- the shared interface

    async def send_text(self, business_id: str, customer_id: str, text: str,
                        buttons: list[str] | None = None, *, dedupe_key: str) -> SendResult:
        rt = await self._rt()
        gate = await self._gate(rt, business_id, customer_id, kind="text")
        if isinstance(gate, SendResult):
            return gate
        cfg, c, phone = gate
        payload = buttons_payload(text, buttons) if buttons else text_payload(text)
        return await self._deliver(rt, business_id, cfg, phone, payload, dedupe_key=dedupe_key,
                                   kind=payload["type"], customer_id=c.customer_id)

    async def send_template(self, business_id: str, customer_id: str, template_key: str,
                            params: list[str], *, dedupe_key: str) -> SendResult:
        rt = await self._rt()
        gate = await self._gate(rt, business_id, customer_id, kind="template",
                                template_key=template_key)
        if isinstance(gate, SendResult):
            return gate
        cfg, c, phone = gate
        name = getattr(cfg.whatsapp.templates, template_key)
        payload = template_payload(name, cfg.whatsapp.language_code, list(params))
        return await self._deliver(rt, business_id, cfg, phone, payload, dedupe_key=dedupe_key,
                                   kind=f"template:{template_key}", customer_id=c.customer_id)

    # ---------------------------------------------------------------- helpers for the inbound job

    async def send_payloads(self, business_id: str, customer_id: str, payloads: list[dict[str, Any]],
                            *, dedupe_key: str) -> list[SendResult]:
        """Free-form messages (text, image, interactive) in order, each under the window rule.
        Message ``i`` uses dedupe key ``<dedupe_key>:<i>``. Stops at the first refusal or failure."""
        rt = await self._rt()
        results: list[SendResult] = []
        for i, payload in enumerate(payloads):
            gate = await self._gate(rt, business_id, customer_id, kind=payload.get("type", "text"))
            if isinstance(gate, SendResult):
                results.append(gate)
                break
            cfg, c, phone = gate
            r = await self._deliver(rt, business_id, cfg, phone, payload, dedupe_key=f"{dedupe_key}:{i}",
                                    kind=payload.get("type", "text"), customer_id=c.customer_id)
            results.append(r)
            if not r.sent:
                break
        return results

    async def notify_number(self, business_id: str, phone_e164: str, text: str, *,
                            dedupe_key: str) -> SendResult:
        """A notice to a number that is not a customer (the business's handover contact).
        Demo never sends; test mode only to allow-listed numbers. The 24-hour rule applies here too:
        free text only when that number messaged the business number in the last 24 hours (it has a
        customers row with a recent inbound); otherwise the ``handover_alert`` template with the
        notice as its one body parameter, or nothing (``outside_window``) when no template is named."""
        rt = await self._rt()
        try:
            cfg = self._config(rt, business_id)
        except ChannelsConfigError:
            return self._refuse(business_id, "config_invalid", "notify")
        if cfg.mode == "demo":
            return self._refuse(business_id, "demo_business", "notify")
        if not phone_e164:
            return self._refuse(business_id, "no_handover_contact", "notify")
        if cfg.mode == "test" and phone_e164 not in cfg.whatsapp.test_recipients:
            return self._refuse(business_id, "not_allow_listed", "notify")
        contact = await rt.repos.customers.find_by_channel_user(business_id, PROVIDER, wa_to(phone_e164))
        if self._in_window(rt, contact):
            payload, kind = text_payload(text), "notify"
        elif cfg.whatsapp.templates.handover_alert:
            payload = template_payload(cfg.whatsapp.templates.handover_alert, cfg.whatsapp.language_code,
                                       [alert_param(text)])
            kind = "template:handover_alert"
        else:
            return self._refuse(business_id, "outside_window", "notify")
        return await self._deliver(rt, business_id, cfg, phone_e164, payload,
                                   dedupe_key=dedupe_key, kind=kind, customer_id=None)


def alert_param(text: str) -> str:
    """Template parameters may not hold new lines, tabs or more than four spaces in a row (Meta):
    the notice becomes one line."""
    return _cut(" ".join((text or "").split()), 1024)


__all__ = ["WhatsAppMessenger", "alert_param", "button_id", "buttons_payload", "customer_phone", "template_payload",
           "text_payload", "wa_to"]
