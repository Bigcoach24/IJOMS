"""The answer to the restock-reminder question (asked once, after payment).

The WhatsApp inbound handler calls, BEFORE the engine (after its own STOP/START/HUMAN commands):

    from ijoms_agent.reminders.consent import handle_consent_reply
    reply = await handle_consent_reply(business_id, customer_id, text)
    if reply is not None:
        send reply as text; do not run the engine for this message

It returns None (let the engine answer) unless ALL of these hold:
  * the text is a clear yes or no ("YES", "yes please", "No thanks", ...);
  * the session has no order being collected or awaiting confirmation (pass ``state``): a "yes" to
    an order summary is the ORDER's yes and must reach the engine (P23-BUG-1);
  * the customer was asked the question (message_log entry ``reminder_consent_request``) within the
    last ``REPLY_WINDOW``, and this reply comes DIRECTLY after it: nothing was sent to the customer
    since and no other message of theirs came in between (only the current one may be logged);
  * the customer has not answered since and has not opted out.
YES -> consent_reminders on (timestamped). NO -> consent recorded as declined and the customer's
pending reorder reminders are cancelled (``consent_declined``). STOP is not handled here.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from ..logging_setup import log_event
from . import messages
from .runtime import ensure_runtime, logger
from .sender import CONSENT_REPLY_KIND

REPLY_WINDOW = timedelta(hours=72)

YES = {"yes", "y", "yes please", "yes remind me", "please remind me", "remind me", "yeah", "yep",
       "ok", "okay", "sure", "yes o", "yes na", "i agree", "agree", "ok remind me"}
NO = {"no", "n", "no thanks", "no thank you", "nope", "not now", "no need", "no o", "no remind"}


def classify(text: str) -> str | None:
    """'yes', 'no' or None. Only short, clear answers count."""
    t = re.sub(r"[^\w\s]", " ", (text or "").casefold())
    t = re.sub(r"\s+", " ", t).strip()
    if t in YES:
        return "yes"
    if t in NO:
        return "no"
    return None


OPEN_ORDER_STATUSES = ("collecting", "awaiting_confirmation")
LOG_SCAN_LIMIT = 100_000


async def handle_consent_reply(business_id: str, customer_id: str, text: str,
                               state: Any = None) -> str | None:
    answer = classify(text)
    if answer is None:
        return None
    order = getattr(state, "order", None)
    if order is not None and getattr(order, "status", None) in OPEN_ORDER_STATUSES:
        return None  # an order is open: this yes/no is about the order
    rt = await ensure_runtime()
    if rt is None:
        return None
    c = await rt.repos.customers.get(business_id, customer_id)
    if c is None or c.opted_out:
        return None
    log = await rt.repos.message_log.list_for_customer(business_id, customer_id, LOG_SCAN_LIMIT)
    asked = [e for e in log if e.direction == "out" and e.kind == CONSENT_REPLY_KIND]
    if not asked:
        return None
    last = max(asked, key=lambda e: e.id)
    asked_at = last.created_at
    if rt.clock() - asked_at > REPLY_WINDOW:
        return None
    after = [e for e in log if e.id > last.id]
    if any(e.direction == "out" for e in after) or sum(e.direction == "in" for e in after) > 1:
        return None  # another turn happened since the question: not a direct answer
    if c.consent_updated_at is not None and c.consent_updated_at >= asked_at:
        return None  # already answered
    if answer == "yes":
        await rt.repos.customers.set_consent(business_id, customer_id, reminders=True)
        log_event(logger, "reminder_consent_given", business_id=business_id)
        return messages.CONSENT_YES_REPLY
    await rt.repos.customers.set_consent(business_id, customer_id, reminders=False)
    n = await rt.repos.reminders.cancel_for_customer(business_id, customer_id, "consent_declined",
                                                     kinds=("reorder_reminder",))
    log_event(logger, "reminder_consent_declined", business_id=business_id, cancelled=n)
    return messages.CONSENT_NO_REPLY


__all__ = ["NO", "REPLY_WINDOW", "YES", "classify", "handle_consent_reply"]
