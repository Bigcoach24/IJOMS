"""Fixed payment texts (code, never the model), in the voice of docs/agent/VOICE_GUIDE.md: short,
warm, plain, no pressure, no promises of when anyone will reply. Test mode always says TEST.

Templates (outside the 24-hour window) take positional params; the approved template text on Meta's
side must match: ``payment_link`` -> [order_id, total, url]; ``order_paid`` -> [order_id, total];
``order_expired`` (optional) -> [order_id].
"""

from __future__ import annotations


def naira(total_ngn: int) -> str:
    return f"₦{total_ngn:,}"


def link_text(order_id: str, total_ngn: int, url: str, mode: str, ttl_h: int = 24) -> str:
    text = (f"Here's your secure Paystack link to pay {naira(total_ngn)} for order {order_id}: {url} "
            f"It stays open for {ttl_h} hours.")
    if mode == "test":
        text += " This is a TEST payment, so use Paystack's test card. No real money moves."
    return text


def link_template_params(order_id: str, total_ngn: int, url: str) -> list[str]:
    return [order_id, naira(total_ngn), url]


def paid_text(order_id: str, total_ngn: int, mode: str) -> str:
    text = (f"Thank you, we've received your payment of {naira(total_ngn)} for order {order_id}. "
            "Your order is now with the team.")
    if mode == "test":
        text += " This was a TEST payment, so nothing will be delivered."
    return text


def paid_template_params(order_id: str, total_ngn: int) -> list[str]:
    return [order_id, naira(total_ngn)]


def expired_text(order_id: str) -> str:
    return (f"The payment link for order {order_id} has now closed, so we've cancelled that order. "
            "No money was taken. Whenever you're ready, just send a message and we can set it up again.")


def expired_template_params(order_id: str) -> list[str]:
    return [order_id]


# ---- for the business's handover contact (ids and amounts only, never customer details)

def business_paid_text(order_id: str, total_ngn: int, mode: str) -> str:
    tag = " (TEST)" if mode == "test" else ""
    return f"Order {order_id} is paid{tag}: {naira(total_ngn)} via Paystack, verified."


def business_check_text(order_id: str | None, reason: str) -> str:
    ref = f"order {order_id}" if order_id else "a payment"
    return (f"Payment check needed for {ref}: {reason}. It has NOT been marked paid. "
            "Please review it in your Paystack dashboard.")


def business_refund_text(order_id: str | None, event: str) -> str:
    ref = f"order {order_id}" if order_id else "a payment"
    return (f"Paystack reported {event} for {ref}. Refunds and disputes are handled by the team: "
            "please deal with it in your Paystack dashboard.")


def business_link_failed_text(order_id: str, reason: str) -> str:
    return (f"The payment link for order {order_id} could not be sent ({reason}). "
            "Please contact the customer.")
