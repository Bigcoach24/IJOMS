"""TurnResult -> WhatsApp Graph message payloads (architecture Phase 2/3 section 6, outbound mapping).

* reply -> text. A safety notice is added under it.
* order awaiting confirmation -> the reply, then an order summary block with Confirm / Change buttons.
* product cards: up to 3 -> the reply (with up to 3 quick-reply buttons) then one image message per
  card with a caption (name, size, price, why); a card without a usable JPEG/PNG https image is sent
  as a text card. More than 3 cards -> one interactive list.
* quick replies -> up to 3 reply buttons on the reply.
Every price here comes from the card or the order view, which code computed from the catalogue.
The engine already writes the fixed handover text for the business mode (``safety.handover_reply``
with ``mode``); ``handover_text`` only guards against a demo sentence reaching a real chat.
"""

from __future__ import annotations

from typing import Any

from .. import safety
from ..config import Settings
from ..models import BusinessMode, OrderView, ProductCard, TurnResult
from .messenger import _cut, button_id, buttons_payload, text_payload

MAX_LIST_ROWS = 10
IMAGE_EXTS = (".jpg", ".jpeg", ".png")
CONFIRM_BUTTONS = [("Confirm", "Yes, confirm"), ("Change", "Change something")]
REAL_HANDOVER_NOTE = safety.HANDOVER_LIVE_NOTE
TEST_HANDOVER_NOTE = safety.HANDOVER_TEST_NOTE


def naira(n: int | None) -> str:
    return "" if n is None else f"₦{n:,}"


def image_url(image: str | None, settings: Settings) -> str | None:
    """A public https JPEG/PNG URL for the card image, or None (WhatsApp cannot show SVG)."""
    if not image:
        return None
    url = image.strip()
    if url.startswith("/") and settings.whatsapp_media_base_url.startswith("https://"):
        url = settings.whatsapp_media_base_url + url
    if not url.startswith("https://"):
        return None
    if not url.lower().split("?", 1)[0].endswith(IMAGE_EXTS):
        return None
    return url


def card_caption(card: ProductCard) -> str:
    head = card.name + (f" ({card.size})" if card.size else "")
    lines = [head]
    if card.price_ngn is not None:
        lines.append(naira(card.price_ngn))
    if card.why_recommended:
        lines.append(card.why_recommended)
    elif card.blurb:
        lines.append(card.blurb)
    return "\n".join(lines)


def card_payload(card: ProductCard, settings: Settings) -> dict[str, Any]:
    url = image_url(card.image, settings)
    if url is None:
        return text_payload(card_caption(card))
    return {"type": "image", "image": {"link": url, "caption": _cut(card_caption(card), 1024)}}


def list_payload(body: str, cards: list[ProductCard]) -> dict[str, Any]:
    rows = []
    for c in cards[:MAX_LIST_ROWS]:
        desc = " ".join(x for x in (c.size, naira(c.price_ngn)) if x)
        row: dict[str, Any] = {"id": button_id(f"Tell me more about {c.name}"), "title": _cut(c.name, 24)}
        if desc:
            row["description"] = _cut(desc, 72)
        rows.append(row)
    return {"type": "interactive", "interactive": {
        "type": "list", "body": {"text": _cut(body, 1024)},
        "action": {"button": "See products", "sections": [{"title": "Products", "rows": rows}]}}}


def order_summary(order: OrderView) -> str:
    lines = ["Order summary"]
    for line in order.items:
        lines.append(f"{line.qty} x {line.name}: {naira(line.line_total_ngn)}")
    cust = order.customer
    if order.delivery_fee_ngn is not None:
        where = f" ({cust.city})" if cust.city else ""
        lines.append(f"Delivery{where}: {naira(order.delivery_fee_ngn)}")
    lines.append(f"Total: {naira(order.total_ngn)}")
    details = [x for x in (cust.name, cust.phone, ", ".join(y for y in (cust.address, cust.city) if y))
               if x]
    if details:
        lines.append("Deliver to: " + "; ".join(details))
    if order.notice:
        lines.append(order.notice)
    lines.append("Tap Confirm if it all looks right, or Change to fix something.")
    return "\n".join(lines)


def handover_text(reply: str, mode: BusinessMode) -> str:
    """The reply with the mode's handover note. Demo text is left alone; in test/live any demo
    ("simulated") sentence is swapped for ``safety.handover_note(mode)``, using only safety's public
    wording, so a reply built for the website can never tell a real customer nobody will contact them."""
    if mode == "demo":
        return reply
    note = safety.handover_note(mode)
    for sentence in safety.HANDOVER_DEMO_NOTES:
        if sentence in reply:
            return reply.replace(sentence, note)
    return reply


def render(result: TurnResult, mode: BusinessMode, settings: Settings) -> list[dict[str, Any]]:
    """The Graph payloads (without the recipient) for one turn, in send order."""
    reply = result.reply
    if result.handover is not None:
        reply = handover_text(reply, mode)
    if result.safety_notice and result.safety_notice not in reply:
        reply = f"{reply}\n\n{result.safety_notice}"
    order = result.order
    if order is not None and order.status == "awaiting_confirmation" and order.items:
        return [text_payload(reply), buttons_payload(order_summary(order), CONFIRM_BUTTONS)]
    cards = list(result.cards)
    if len(cards) > 3:
        return [list_payload(reply, cards)]
    quick = [q for q in result.quick_replies if q][:3]
    first = buttons_payload(reply, quick) if quick else text_payload(reply)
    return [first, *(card_payload(c, settings) for c in cards)]


__all__ = ["CONFIRM_BUTTONS", "card_caption", "card_payload", "handover_text", "image_url",
           "list_payload", "naira", "order_summary", "render"]
