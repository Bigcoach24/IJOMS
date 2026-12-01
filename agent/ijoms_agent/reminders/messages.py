"""Customer-facing wording for follow-ups, reorder reminders and the consent question.

Voice (docs/agent/VOICE_GUIDE.md): warm, short, plain text, one next step, never pushy. An invitation,
never pressure: no urgency, no "only a few left", and never a claim that the product HAS run out
("you may be running low soon" is the most we say). No prices. Every unprompted message says how to
stop them.

Free text is used inside the 24-hour window. Outside it the approved WhatsApp template is sent with
``template_params``: positional body parameters, in this order:

    followup_enquiry            [first_name, product_name]
    followup_unfinished_order   [first_name]
    reorder_reminder            [first_name, product_name, time_since]   e.g. ["Ada", "Soft Cloud Moisturiser", "about 8 weeks"]

``first_name`` is "there" when unknown. Nothing in this module logs.
"""

from __future__ import annotations

from ..channels_config import PLACEHOLDER_MARKER

STOP_HINT = "Reply STOP any time to stop these messages."
DEFAULT_CONSENT_TEXT = ("Would you like a reminder when it may be time to restock? Reply YES. "
                        "You can reply STOP any time.")
CONSENT_BUTTONS = ["YES", "No thanks"]
CONSENT_YES_REPLY = ("Lovely, you're all set. We'll send a gentle reminder when it may be time to "
                     "restock. Reply STOP any time to turn reminders off.")
CONSENT_NO_REPLY = ("No problem, we won't send restock reminders. Whenever you need anything, just "
                    "message us here.")


def first_name(name: str | None) -> str:
    if not name or not name.strip():
        return "there"
    return name.strip().split()[0][:40]


def time_since(days: int) -> str:
    """60 -> "about 8 weeks"; 10 -> "about 10 days"."""
    if days >= 14:
        return f"about {round(days / 7)} weeks"
    return f"about {days} days" if days != 1 else "about a day"


def _sender(assistant: str | None, brand: str | None) -> str:
    if assistant and brand:
        return f"it's {assistant} from {brand}"
    if brand:
        return f"it's {brand}"
    return "it's us"


def followup_enquiry_text(name: str | None, product: str | None, *, assistant: str | None = None,
                          brand: str | None = None) -> str:
    about = f"the {product}" if product else "a few products"
    return (f"Hi {first_name(name)}, {_sender(assistant, brand)}. You were looking at {about} "
            "earlier. If any questions came up, or you'd like help choosing, just reply here. "
            f"No rush at all. {STOP_HINT}")


def followup_unfinished_order_text(name: str | None, *, assistant: str | None = None,
                                   brand: str | None = None) -> str:
    return (f"Hi {first_name(name)}, {_sender(assistant, brand)}. You started an order with us "
            "earlier. If you'd still like it, reply here and I'll help you finish it, or answer any "
            f"questions first. {STOP_HINT}")


def reorder_text(name: str | None, product: str, days: int, *, assistant: str | None = None,
                 brand: str | None = None) -> str:
    return (f"Hi {first_name(name)}, {_sender(assistant, brand)}. It's been {time_since(days)} since "
            f"your {product}, so you may be running low soon. Would you like to reorder? Just reply "
            f"here whenever you're ready. {STOP_HINT}")


def consent_text(policy_text: str | None) -> str:
    """The business's approved opt-in question, or the default while it is still a placeholder."""
    if policy_text and policy_text.strip() and not policy_text.strip().startswith(PLACEHOLDER_MARKER):
        return policy_text.strip()
    return DEFAULT_CONSENT_TEXT


__all__ = ["CONSENT_BUTTONS", "CONSENT_NO_REPLY", "CONSENT_YES_REPLY", "DEFAULT_CONSENT_TEXT",
           "STOP_HINT", "consent_text", "first_name", "followup_enquiry_text",
           "followup_unfinished_order_text", "reorder_text", "time_since"]
