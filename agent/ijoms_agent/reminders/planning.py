"""Planning follow-ups and reorder reminders from events (architecture Phase 2/3 section 7).

* Turn listener (``events.add_turn_listener``), for test/live businesses only:
  - the confirming turn (``result.order_record``) cancels pending follow-ups (the order makes them moot);
  - a handover cancels them (a person takes over);
  - an order left ``collecting`` / ``awaiting_confirmation`` plans ``followup_unfinished_order`` at
    now + ``followup_order_after_h``;
  - otherwise an enquiry turn with product cards plans ``followup_enquiry`` at now +
    ``followup_enquiry_after_h``.
  Every turn is newer activity: the customer's pending follow-up is REPLACED (cancelled with
  ``replaced_by_newer_activity``), never stacked. A listener re-run for the same turn is a no-op.
* Order-paid listener (``events.add_order_paid_listener``): one ``reorder_reminder`` per consumable
  item (product with ``reorder_interval_days``) at ``paid_at + interval``; a pending reorder reminder
  for the same SKU from an older order is replaced. Then, if the customer has never answered the
  reminder question, a ``send_reminder`` job asks for consent once (shortly after, so it follows the
  payment confirmation).

Listeners are quick (a few repo calls), log ids and counts only, and never raise into the turn.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from .. import events
from ..logging_setup import log_event
from ..models import Business, SessionState, TurnResult
from .runtime import Runtime, ensure_runtime, logger, scoped_customer

FOLLOWUP_KINDS = ("followup_enquiry", "followup_unfinished_order")
OPEN_ORDER_STATUSES = ("collecting", "awaiting_confirmation")
CONSENT_ASK_DELAY = timedelta(minutes=2)
CONSENT_JOB_ACTION = "consent_request"


def consent_job_key(customer_id: str) -> str:
    return f"consent:{customer_id}"


async def _resolve_customer(rt: Runtime, business_id: str, state: SessionState,
                            result: TurnResult) -> str | None:
    cid = scoped_customer()
    if cid:
        return cid
    if result.order_record is not None:
        order = await rt.repos.orders.get(business_id, result.order_record.order_id)
        if order is not None and order.customer_id:
            return order.customer_id
    try:
        return await rt.customer_for_session(business_id, state.session_id)
    except Exception as exc:  # noqa: BLE001
        log_event(logger, "reminders_customer_lookup_failed", logging.WARNING,
                  business_id=business_id, error=type(exc).__name__)
        return None


async def _replace_followups(rt: Runtime, bid: str, cid: str, reason: str,
                             keep_key: str | None = None) -> tuple[int, bool]:
    """Cancel the customer's planned follow-ups except the one with ``keep_key``.
    Returns (cancelled, kept)."""
    cancelled, kept = 0, False
    for r in await rt.repos.reminders.list_for_customer(bid, cid):
        if r.status != "planned" or r.kind not in FOLLOWUP_KINDS:
            continue
        if keep_key is not None and r.dedupe_key == keep_key:
            kept = True
            continue
        cancelled += await rt.repos.reminders.cancel(bid, r.id, reason)
    return cancelled, kept


async def plan_on_turn(business: Business, state: SessionState, result: TurnResult) -> None:
    rt = await ensure_runtime()
    if rt is None:
        return
    bid = business.business_id
    cfg = rt.channels(bid)
    if cfg.mode == "demo":
        return  # the website demo never plans real messages (it shows a preview instead)
    cid = await _resolve_customer(rt, bid, state, result)
    if not cid:
        log_event(logger, "reminders_turn_skipped", business_id=bid, reason="no_customer")
        return

    if result.order_record is not None:
        n, _ = await _replace_followups(rt, bid, cid, "order_confirmed")
        log_event(logger, "reminders_planned", business_id=bid, kind=None, cancelled=n,
                  reason="order_confirmed")
        return
    if result.handover is not None or state.handover_open:
        n, _ = await _replace_followups(rt, bid, cid, "handover")
        log_event(logger, "reminders_planned", business_id=bid, kind=None, cancelled=n,
                  reason="handover")
        return

    order = state.order
    kind: str | None = None
    sku: str | None = None
    if order is not None and order.status in OPEN_ORDER_STATUSES:
        kind = "followup_unfinished_order"
        after_h = cfg.reminders.followup_order_after_h
        sku = order.items[0].sku if order.items else None
    elif result.cards:
        kind = "followup_enquiry"
        after_h = cfg.reminders.followup_enquiry_after_h
        sku = result.cards[0].sku
    if kind is None or cfg.reminders.max_followups <= 0:
        n, _ = await _replace_followups(rt, bid, cid, "replaced_by_newer_activity")
        log_event(logger, "reminders_planned", business_id=bid, kind=None, cancelled=n)
        return

    key = f"fu:{cid}:{state.session_id}:{state.turn_count}"
    n, kept = await _replace_followups(rt, bid, cid, "replaced_by_newer_activity", keep_key=key)
    planned = None
    if not kept:
        planned = await rt.repos.reminders.plan(
            bid, cid, kind, rt.clock() + timedelta(hours=after_h), sku=sku,
            template_name=getattr(cfg.whatsapp.templates, kind), dedupe_key=key)
    log_event(logger, "reminders_planned", business_id=bid, kind=kind, cancelled=n,
              reminder_id=planned)


async def plan_on_order_paid(business_id: str, order_id: str) -> None:
    rt = await ensure_runtime()
    if rt is None:
        return
    cfg = rt.channels(business_id)
    if cfg.mode == "demo":
        return
    order = await rt.repos.orders.get(business_id, order_id)
    if order is None or order.status != "paid" or not order.customer_id:
        log_event(logger, "reminders_paid_skipped", business_id=business_id,
                  reason="not_paid_or_no_customer")
        return
    cid = order.customer_id
    paid_at = order.paid_at or rt.clock()
    await _replace_followups(rt, business_id, cid, "order_paid")

    existing = await rt.repos.reminders.list_for_customer(business_id, cid)
    planned: list[int] = []
    seen: set[str] = set()
    for item in order.items:
        sku = item.get("sku") if isinstance(item, dict) else None
        if not sku or sku in seen:
            continue
        seen.add(sku)
        product = rt.catalogue.get_product(business_id, sku)
        if product is None or not product.reorder_interval_days:
            continue  # not a consumable: nothing to remind about
        for r in existing:  # a newer purchase replaces the older pending reminder for this SKU
            if (r.status == "planned" and r.kind == "reorder_reminder" and r.sku == sku
                    and r.order_id != order_id):
                await rt.repos.reminders.cancel(business_id, r.id, "replaced_by_newer_order")
        rid = await rt.repos.reminders.plan(
            business_id, cid, "reorder_reminder",
            paid_at + timedelta(days=product.reorder_interval_days), sku=sku, order_id=order_id,
            template_name=cfg.whatsapp.templates.reorder_reminder,
            dedupe_key=f"rr:{order_id}:{sku}")
        if rid is not None:
            planned.append(rid)
    log_event(logger, "reminders_planned", business_id=business_id, kind="reorder_reminder",
              count=len(planned))

    customer = await rt.repos.customers.get(business_id, cid)
    if (planned and customer is not None and not customer.consent_reminders
            and not customer.opted_out and customer.consent_updated_at is None):
        await rt.repos.jobs.enqueue(
            business_id, "send_reminder", {"action": CONSENT_JOB_ACTION, "customer_id": cid},
            run_at=rt.clock() + CONSENT_ASK_DELAY, dedupe_key=consent_job_key(cid))


def install() -> None:
    """Register both listeners (idempotent). Runs at import."""
    events.add_turn_listener(plan_on_turn)
    events.add_order_paid_listener(plan_on_order_paid)


install()

__all__ = ["CONSENT_ASK_DELAY", "CONSENT_JOB_ACTION", "FOLLOWUP_KINDS",
           "consent_job_key", "install", "plan_on_order_paid", "plan_on_turn"]
