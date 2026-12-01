"""The SHARED outbound interface: how any package sends a message to a customer.

The reminders and payments packages code against this file only:

    from ijoms_agent.channels.outbound import get_messenger

    m = get_messenger()                                     # "whatsapp"
    if await m.within_window(bid, cid): ...
    r = await m.send_text(bid, cid, "Hello", buttons=["Yes", "No"], dedupe_key="pay:ORD-1:link")
    r = await m.send_template(bid, cid, "payment_link", [order_id, total, url],
                              dedupe_key="pay:ORD-1:tpl")    # total like "₦12,500"
    if not r.sent: log r.reason                             # never raises for a refusal

``template_key`` is a key of channels.json ``whatsapp.templates``: followup_enquiry,
followup_unfinished_order, reorder_reminder, payment_link, order_paid, and the optional
order_expired (handover_alert is used by ``notify_number`` only). The approved template NAME and
language come from the business's channels.json.

Rules enforced IN CODE on every send (``SendResult.reason`` when refused):
    channel_disabled        WhatsApp is switched off (ENABLE_WHATSAPP=false): the NullMessenger
    demo_business           the business is in demo mode: never sends anything
    not_allow_listed        test mode and the customer's number is not in whatsapp.test_recipients
    outside_window          send_text more than 24 h after the customer's last inbound message
    opted_out               a non-transactional template (followup_*, reorder_reminder) to a
                            customer who opted out (STOP). payment_link/order_paid still go.
    unknown_template        template_key is not a channels.json template key
    template_not_configured the business has no approved template name for that key
    unknown_customer / not_whatsapp_customer / config_invalid / no_token / no_phone_number_id
    send_failed             Meta refused or never answered (after retries)
Template parameters, in order (the approved templates' body variables):
    followup_enquiry [first_name, product]; followup_unfinished_order [first_name];
    reorder_reminder [first_name, product, "about 9 weeks"]; payment_link, order_paid and
    order_expired [order_id]: see payments; handover_alert [notice, one line].
``notify_number(business_id, phone_e164, text, *, dedupe_key)`` (NotifyingMessenger) reaches the
business's handover contact under the same demo and test-mode rules, and the 24-hour rule: free text
when that number wrote to the business number in the last 24 h, else the ``handover_alert``
template, else refused with ``outside_window``.
``dedupe_key`` makes a send idempotent per business: a second call with the same key sends nothing
and returns ``sent=True, reason="duplicate"``. Use a key derived from your job (e.g. the reminder id).
"""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Protocol

from ..config import load_settings

NON_TRANSACTIONAL_TEMPLATES = ("followup_enquiry", "followup_unfinished_order", "reorder_reminder")
TRANSACTIONAL_TEMPLATES = ("payment_link", "order_paid", "order_expired")
WINDOW_HOURS = 24


@dataclass(frozen=True)
class SendResult:
    sent: bool
    reason: str | None = None
    provider_message_id: str | None = None


class OutboundMessenger(Protocol):
    async def send_text(self, business_id: str, customer_id: str, text: str,
                        buttons: list[str] | None = None, *, dedupe_key: str) -> SendResult: ...

    async def send_template(self, business_id: str, customer_id: str, template_key: str,
                            params: list[str], *, dedupe_key: str) -> SendResult: ...

    def within_window(self, business_id: str, customer_id: str) -> Awaitable[bool]: ...


class NotifyingMessenger(OutboundMessenger, Protocol):
    """Also reaches a number that is not a customer: the business's handover contact
    (channels.json ``handover.whatsapp_notify_e164``). Demo refuses (demo_business); test mode only
    to allow-listed numbers (not_allow_listed). Both real and Null messengers provide it."""

    async def notify_number(self, business_id: str, phone_e164: str, text: str, *,
                            dedupe_key: str) -> SendResult: ...


class NullMessenger:
    """Used when the channel is switched off: every send is refused with ``channel_disabled``."""

    async def send_text(self, business_id: str, customer_id: str, text: str,
                        buttons: list[str] | None = None, *, dedupe_key: str) -> SendResult:
        return SendResult(False, "channel_disabled", None)

    async def send_template(self, business_id: str, customer_id: str, template_key: str,
                            params: list[str], *, dedupe_key: str) -> SendResult:
        return SendResult(False, "channel_disabled", None)

    async def within_window(self, business_id: str, customer_id: str) -> bool:
        return False

    async def notify_number(self, business_id: str, phone_e164: str, text: str, *,
                            dedupe_key: str) -> SendResult:
        return SendResult(False, "channel_disabled", None)


NULL_MESSENGER = NullMessenger()
_registry: dict[str, OutboundMessenger] = {}


def set_messenger(channel: str, messenger: OutboundMessenger | None) -> None:
    """Install the messenger for ``channel`` (tests, and the worker's ``register``). None removes it."""
    if messenger is None:
        _registry.pop(channel, None)
    else:
        _registry[channel] = messenger


def clear_messengers() -> None:
    """Tests only."""
    _registry.clear()


def get_messenger(channel: str = "whatsapp") -> OutboundMessenger:
    """The installed messenger; else, for "whatsapp" with ENABLE_WHATSAPP on, the real WhatsApp
    messenger (built once); else the NullMessenger (``channel_disabled``)."""
    found = _registry.get(channel)
    if found is not None:
        return found
    if channel == "whatsapp" and load_settings().enable_whatsapp:
        from .messenger import WhatsAppMessenger  # noqa: PLC0415  (only when switched on)

        m = WhatsAppMessenger()
        _registry[channel] = m
        return m
    return NULL_MESSENGER


__all__ = ["NON_TRANSACTIONAL_TEMPLATES", "NULL_MESSENGER", "NotifyingMessenger", "TRANSACTIONAL_TEMPLATES", "WINDOW_HOURS",
           "NullMessenger", "OutboundMessenger", "SendResult", "clear_messengers", "get_messenger",
           "set_messenger"]
