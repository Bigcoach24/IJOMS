"""Sending due follow-ups and reorder reminders (architecture Phase 2/3 section 7).

Scheduler hook (every WORKER_SCHEDULER_INTERVAL_S): due ``planned`` rows become one job each
(``send_followup`` / ``send_reminder``, dedupe key ``reminder:<id>``), so with several workers a
row is still handled by exactly one of them. A row whose job died is cancelled (``send_failed``).

Job handler, before EVERY send, re-checks in code (and cancels with the reason when one fails):

    mode_demo / config_invalid      the business is demo (never sends) or its channels.json is bad
    customer_missing / opted_out    customer gone, or STOP
    no_reminder_consent             reorder reminders need consent_reminders
    no_followup_consent             follow-ups need an inbound in the last 7 days, or consent_marketing
    newer_inbound / newer_order     the customer came back or ordered since it was planned
    reordered / order_not_paid      reorder: a newer order has this SKU / the source order is not paid
    max_followups                   follow-ups already sent since the customer's last message
    no_template                     no approved template configured for this kind
then quiet hours (business timezone, default Africa/Lagos): the row is moved to the end of the window
(cancelled ``rescheduled_quiet_hours`` and re-planned; the send dedupe key stays the same). Finally
it sends through the OutboundMessenger: free text inside the 24-hour window, the template outside it.
A send the messenger declines (``sent=False``) cancels the row with ``not_sent:<reason>``; an
exception retries the job (the dedupe key makes the retry safe). Logs: ids, kind, outcome only.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..logging_setup import log_event
from ..repos import ALL_BUSINESSES, Job
from ..repos.customers import Customer
from ..repos.reminders import PlannedReminder
from . import messages
from .planning import CONSENT_JOB_ACTION, FOLLOWUP_KINDS
from .quiet import next_allowed
from .runtime import Runtime, current, logger

FOLLOWUP_CONSENT_WINDOW = timedelta(days=7)
MOOT_GRACE = timedelta(minutes=5)  # the inbound that triggered the planning turn is not "newer"
CONSENT_REPLY_KIND = "reminder_consent_request"
DUE_BATCH = 100


def job_kind(reminder_kind: str) -> str:
    return "send_reminder" if reminder_kind == "reorder_reminder" else "send_followup"


def base_key(r: PlannedReminder) -> str:
    """Stable across quiet-hours rescheduling (which appends ``|q...``)."""
    return (r.dedupe_key or f"id:{r.id}").split("|", 1)[0]


def send_key(r: PlannedReminder) -> str:
    return f"reminder:{r.business_id}:{base_key(r)}"


# --------------------------------------------------------------------------- checks


async def _moot(rt: Runtime, r: PlannedReminder, c: Customer) -> str | None:
    orders = await rt.repos.orders.list_for_customer(r.business_id, r.customer_id)
    if r.kind in FOLLOWUP_KINDS:
        since = (r.created_at or r.due_at) + MOOT_GRACE
        if c.last_inbound_at is not None and c.last_inbound_at > since:
            return "newer_inbound"
        if any(o.created_at and r.created_at and o.created_at > r.created_at
               and o.status not in ("cancelled", "expired") for o in orders):
            return "newer_order"
        return None
    source = next((o for o in orders if o.order_id == r.order_id), None)
    if source is None and r.order_id:
        source = await rt.repos.orders.get(r.business_id, r.order_id)
    if source is None or source.status != "paid":
        return "order_not_paid"
    for o in orders:
        if (o.order_id != source.order_id and o.status in ("paid", "pending_payment")
                and o.created_at and source.created_at and o.created_at > source.created_at
                and any(isinstance(i, dict) and i.get("sku") == r.sku for i in o.items)):
            return "reordered"
    return None


async def _followups_since_last_inbound(rt: Runtime, r: PlannedReminder, c: Customer) -> int:
    rows = await rt.repos.reminders.list_for_customer(r.business_id, r.customer_id)
    since = c.last_inbound_at
    return sum(1 for x in rows if x.kind in FOLLOWUP_KINDS and x.status == "sent"
               and (since is None or (x.sent_at is not None and x.sent_at >= since)))


async def check(rt: Runtime, r: PlannedReminder, c: Customer | None, now: datetime) -> str | None:
    """The reason this reminder must not be sent, or None. Quiet hours are handled separately."""
    from ..channels_config import ChannelsConfigError  # noqa: PLC0415

    try:
        cfg = rt.channels(r.business_id)
    except ChannelsConfigError:
        return "config_invalid"
    if cfg.mode == "demo":
        return "mode_demo"
    if c is None:
        return "customer_missing"
    if c.opted_out:
        return "opted_out"
    if r.kind == "reorder_reminder":
        if not c.consent_reminders:
            return "no_reminder_consent"
    else:
        recent = c.last_inbound_at is not None and now - c.last_inbound_at <= FOLLOWUP_CONSENT_WINDOW
        if not (recent or c.consent_marketing):
            return "no_followup_consent"
    moot = await _moot(rt, r, c)
    if moot:
        return moot
    if r.kind in FOLLOWUP_KINDS and (
            await _followups_since_last_inbound(rt, r, c) >= cfg.reminders.max_followups):
        return "max_followups"
    if not getattr(cfg.whatsapp.templates, r.kind, None):
        return "no_template"
    return None


# --------------------------------------------------------------------------- content


def _content(rt: Runtime, r: PlannedReminder, c: Customer) -> tuple[str, list[str]]:
    business = rt.catalogue.get_business(r.business_id)
    assistant = business.assistant_name if business else None
    brand = business.brand_name if business else None
    product = rt.catalogue.get_product(r.business_id, r.sku) if r.sku else None
    pname = product.name if product else None
    name = messages.first_name(c.name)
    if r.kind == "followup_enquiry":
        return (messages.followup_enquiry_text(c.name, pname, assistant=assistant, brand=brand),
                [name, pname or "our products"])
    if r.kind == "followup_unfinished_order":
        return (messages.followup_unfinished_order_text(c.name, assistant=assistant, brand=brand),
                [name])
    days = product.reorder_interval_days if product and product.reorder_interval_days else 30
    pname = pname or "last order"
    return (messages.reorder_text(c.name, pname, days, assistant=assistant, brand=brand),
            [name, pname, messages.time_since(days)])


# --------------------------------------------------------------------------- processing


async def _cancel(rt: Runtime, r: PlannedReminder, reason: str) -> str:
    await rt.repos.reminders.cancel(r.business_id, r.id, reason)
    log_event(logger, "reminder_cancelled", business_id=r.business_id, reminder_id=r.id,
              kind=r.kind, reason=reason.split(":", 1)[0])
    return f"cancelled:{reason}"


async def process_reminder(rt: Runtime, business_id: str, reminder_id: int) -> str:
    """Re-check, then send, reschedule or cancel one planned row. Returns the outcome."""
    r = await rt.repos.reminders.get(business_id, reminder_id)
    if r is None or r.status != "planned":
        return "skipped"
    now = rt.clock()
    c = await rt.repos.customers.get(business_id, r.customer_id)
    reason = await check(rt, r, c, now)
    if reason:
        return await _cancel(rt, r, reason)
    assert c is not None
    cfg = rt.channels(business_id)
    later = next_allowed(now, cfg.reminders.quiet_hours, cfg.reminders.timezone)
    if later is not None:
        new_key = f"{base_key(r)}|q{int(later.timestamp())}"
        await rt.repos.reminders.cancel(business_id, r.id, "rescheduled_quiet_hours")
        new_id = await rt.repos.reminders.plan(
            business_id, r.customer_id, r.kind, later, sku=r.sku, order_id=r.order_id,
            template_name=r.template_name, dedupe_key=new_key)
        log_event(logger, "reminder_rescheduled", business_id=business_id, reminder_id=r.id,
                  new_reminder_id=new_id, kind=r.kind, reason="quiet_hours")
        return "rescheduled"

    text, params = _content(rt, r, c)
    messenger = rt.get_messenger()
    key = send_key(r)
    if await messenger.within_window(business_id, r.customer_id):
        res = await messenger.send_text(business_id, r.customer_id, text, None, dedupe_key=key)
        via = "text"
    else:
        res = await messenger.send_template(business_id, r.customer_id, r.kind, params,
                                            dedupe_key=key)
        via = "template"
    if not getattr(res, "sent", False):
        return await _cancel(rt, r, f"not_sent:{getattr(res, 'reason', None) or 'unknown'}")
    await rt.repos.reminders.mark_sent(business_id, r.id, now)
    log_event(logger, "reminder_sent", business_id=business_id, reminder_id=r.id, kind=r.kind,
              via=via)
    return f"sent:{via}"


async def process_consent_request(rt: Runtime, business_id: str, customer_id: str) -> str:
    """Ask once, after payment, whether the customer wants restock reminders."""
    if rt.mode(business_id) == "demo":
        return "skipped:mode_demo"
    c = await rt.repos.customers.get(business_id, customer_id)
    if c is None or c.opted_out or c.consent_reminders or c.consent_updated_at is not None:
        return "skipped:not_needed"
    pending = [x for x in await rt.repos.reminders.list_for_customer(business_id, customer_id)
               if x.kind == "reorder_reminder" and x.status == "planned"]
    if not pending:
        return "skipped:nothing_to_remind"
    messenger = rt.get_messenger()
    if not await messenger.within_window(business_id, customer_id):
        return "skipped:outside_window"  # free text only; there is no consent template
    policies = rt.catalogue.policies(business_id)
    text = messages.consent_text(policies.consent_text)
    res = await messenger.send_text(business_id, customer_id, text, list(messages.CONSENT_BUTTONS),
                                    dedupe_key=f"consent:{business_id}:{customer_id}")
    if not getattr(res, "sent", False):
        return f"not_sent:{getattr(res, 'reason', None) or 'unknown'}"
    await rt.repos.message_log.log(business_id, direction="out", kind=CONSENT_REPLY_KIND,
                                   status="sent", customer_id=customer_id)
    log_event(logger, "reminder_consent_asked", business_id=business_id)
    return "sent"


# --------------------------------------------------------------------------- worker glue


def _rt() -> Runtime:
    rt = current()
    if rt is None:
        raise RuntimeError("reminders runtime is not configured")
    return rt


async def handle_job(job: Job) -> None:
    rt = _rt()
    payload: dict[str, Any] = job.payload or {}
    if payload.get("action") == CONSENT_JOB_ACTION:
        await process_consent_request(rt, job.business_id, str(payload.get("customer_id") or ""))
        return
    rid = payload.get("reminder_id")
    if not isinstance(rid, int):
        from ..worker import PermanentJobError  # noqa: PLC0415

        raise PermanentJobError("bad payload")
    await process_reminder(rt, job.business_id, rid)


async def schedule_due() -> int:
    """Scheduler hook: one job per due row. Returns how many new jobs were queued."""
    rt = _rt()
    queued = 0
    for r in await rt.repos.reminders.list_due(ALL_BUSINESSES, rt.clock(), limit=DUE_BATCH):
        res = await rt.repos.jobs.enqueue(r.business_id, job_kind(r.kind), {"reminder_id": r.id},
                                          run_at=rt.clock(), dedupe_key=f"reminder:{r.id}")
        if res.created:
            queued += 1
            continue
        job = await rt.repos.jobs.get(r.business_id, res.job_id)
        if job is not None and job.status in ("dead", "done"):
            # done but still planned: the handler could not finish (e.g. raised then gave up)
            await _cancel(rt, r, "send_failed")
    if queued:
        log_event(logger, "reminders_due_queued", count=queued)
    return queued


__all__ = ["CONSENT_REPLY_KIND", "FOLLOWUP_CONSENT_WINDOW", "MOOT_GRACE", "base_key", "check",
           "handle_job", "job_kind", "process_consent_request", "process_reminder", "schedule_due",
           "send_key"]
