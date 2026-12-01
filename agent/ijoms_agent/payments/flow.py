"""The payment flow (architecture Phase 2/3 section 8).

1. Turn listener (``on_turn``): a turn that confirmed a ``pending_payment`` order (test/live) enqueues
   two ``payment_confirmation`` jobs and returns at once: ``link`` now, ``expire`` at created + TTL.
2. ``link`` job: Paystack ``transaction/initialize`` with the STORED order total in kobo,
   reference = order_id, metadata {business_id, order_id}, callback_url from channels.json; then
   enqueues ``send_link`` (holding the authorization_url) and stores the reference.
3. ``send_link`` job: free text inside the 24-hour window, the ``payment_link`` template outside.
4. Webhook (``process_webhook``): signature with the right business's key BEFORE parsing,
   ``charge.success`` only, verify again with Paystack (status success, NGN, amount == stored total,
   same reference), ``mark_paid`` (idempotent), ``events.emit_order_paid`` exactly once, then a
   ``paid`` job tells the customer (``order_paid`` template outside the window) and the business.
   A mismatch never marks paid: it is logged and handed over. Refund and dispute events are handed
   over only (no API calls).
5. ``expire`` job: still ``pending_payment`` after the TTL -> ``expired`` and a friendly note (free
   text inside the window; outside it the optional ``order_expired`` template when named, else none).

Logs carry ids, codes and outcomes only: never keys, bodies, names, phones or message text.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from .. import channels_config as cc
from ..logging_setup import LOGGER_NAME, get_logger, log_event
from ..models import Business, SessionState, TurnResult
from ..webhooks import WebhookRejected, verify_signature
from . import messages as msg
from .provider import (
    PaymentConfigError,
    PaymentError,
    PaymentProviderError,
    naira_to_kobo,
    parse_metadata,
)
from .runtime import PaymentsRuntime, get_runtime

logger = get_logger(f"{LOGGER_NAME}.payments")

JOB_KIND = "payment_confirmation"
LINK, SEND_LINK, EXPIRE, PAID = "link", "send_link", "expire", "paid"
ACTIONS = (LINK, SEND_LINK, EXPIRE, PAID)
PAYABLE_MODES = ("test", "live")
HANDOVER_EVENT_PREFIXES = ("refund.", "charge.dispute.")


class PermanentPaymentError(Exception):
    """Retrying cannot help; ``jobs.py`` maps it to ``worker.PermanentJobError``."""


# --------------------------------------------------------------------------- helpers


def placeholder_email(order_id: str, cfg: cc.ChannelsConfig, rt: PaymentsRuntime) -> str:
    """``order-<id>@<business-domain>``: the callback_url host, else PAYSTACK_EMAIL_DOMAIN."""
    host = urlsplit(cfg.paystack.callback_url).hostname if cfg.paystack.callback_url else None
    domain = (host or rt.settings.paystack_email_domain or "").strip().lower()
    if not domain or "." not in domain:
        raise PaymentConfigError("no_email_domain")
    return f"order-{order_id.lower()}@{domain}"


def _load_cfg(rt: PaymentsRuntime, business_id: str) -> cc.ChannelsConfig:
    return cc.load_channels(business_id, rt.data_dir)


async def _channel_of(rt: PaymentsRuntime, repos: Any, business_id: str, customer_id: str) -> str:
    customers = getattr(repos, "customers", None)
    if customers is None:
        return "whatsapp"
    c = await customers.get(business_id, customer_id)
    return c.channel if c is not None and c.channel else "whatsapp"


async def _send(rt: PaymentsRuntime, repos: Any, business_id: str, customer_id: str, *, text: str,
                template_key: str | None, params: list[str], dedupe_key: str) -> str:
    """Free text inside the 24-hour window, else the template (when there is one).
    Returns an outcome code: sent | not_sent:<reason> | skipped_outside_window."""
    channel = await _channel_of(rt, repos, business_id, customer_id)
    m = rt.messenger(channel)
    if await m.within_window(business_id, customer_id):
        res = await m.send_text(business_id, customer_id, text, None, dedupe_key=dedupe_key)
    elif template_key:
        res = await m.send_template(business_id, customer_id, template_key, params,
                                    dedupe_key=dedupe_key)
    else:
        return "skipped_outside_window"
    return "sent" if res.sent else f"not_sent:{res.reason or 'unknown'}"


async def _emit_order_paid(business_id: str, order_id: str) -> None:
    from .. import events  # noqa: PLC0415

    fn = getattr(events, "emit_order_paid", None)
    if fn is None:
        log_event(logger, "order_paid_event_unavailable", logging.WARNING, business_id=business_id,
                  order_id=order_id)
        return
    try:
        await fn(business_id, order_id)
    except Exception as exc:  # noqa: BLE001  (the payment is recorded; a listener must not undo it)
        log_event(logger, "order_paid_event_failed", logging.WARNING, business_id=business_id,
                  order_id=order_id, error=type(exc).__name__)


# --------------------------------------------------------------------------- 1. turn listener


async def enqueue_payment_jobs(rt: PaymentsRuntime, business_id: str, order_id: str,
                               created_at: Any = None) -> None:
    repos = await rt.get_repos()
    start = created_at or rt.clock()
    await repos.jobs.enqueue(business_id, JOB_KIND, {"action": LINK, "order_id": order_id},
                             dedupe_key=f"pay-link:{order_id}")
    await repos.jobs.enqueue(business_id, JOB_KIND, {"action": EXPIRE, "order_id": order_id},
                             run_at=start + timedelta(hours=rt.settings.payment_link_ttl_h),
                             dedupe_key=f"pay-expire:{order_id}")


async def on_turn(business: Business, state: SessionState, result: TurnResult) -> None:
    rec = result.order_record
    if rec is None or rec.status != "pending_payment" or rec.mode not in PAYABLE_MODES:
        return
    await enqueue_payment_jobs(get_runtime(), business.business_id, rec.order_id, rec.created_at)
    log_event(logger, "payment_jobs_queued", business_id=business.business_id, order_id=rec.order_id)


# --------------------------------------------------------------------------- 2/3. link


async def create_link(rt: PaymentsRuntime, business_id: str, order_id: str) -> str:
    """The ``link`` job. Returns an outcome code."""
    repos = await rt.get_repos()
    order = await repos.orders.get(business_id, order_id)
    if order is None:
        raise PermanentPaymentError("order_not_found")
    if order.status != "pending_payment":
        return f"skipped_{order.status}"
    if order.paystack_reference:
        return "already_initialized"
    cfg = _load_cfg(rt, business_id)
    try:
        if order.mode != cfg.mode:
            raise PaymentConfigError("order_mode_differs_from_business_mode")
        provider = rt.provider_for(business_id, cfg)
        link = await provider.initialize(
            amount_kobo=naira_to_kobo(order.total_ngn),  # the STORED total, never the model's
            email=placeholder_email(order_id, cfg, rt),
            reference=order_id,
            metadata={"business_id": business_id, "order_id": order_id},
            callback_url=cfg.paystack.callback_url,
            subaccount=cfg.paystack.subaccount,
        )
        if link.reference != order_id:
            raise PaymentProviderError("reference_changed")
    except PaymentError as exc:
        if exc.retryable:
            raise
        log_event(logger, "payment_link_failed", logging.WARNING, business_id=business_id,
                  order_id=order_id, error=exc.code)
        await rt.notify_business(business_id, msg.business_link_failed_text(order_id, exc.code),
                                 f"pay-link-failed:{order_id}")
        raise PermanentPaymentError(exc.code) from exc
    await repos.jobs.enqueue(business_id, JOB_KIND,
                             {"action": SEND_LINK, "order_id": order_id, "url": link.authorization_url},
                             dedupe_key=f"pay-send:{order_id}")
    await repos.orders.set_reference(business_id, order_id, order_id)
    log_event(logger, "payment_link_created", business_id=business_id, order_id=order_id,
              mode=cfg.mode)
    return "created"


async def send_link(rt: PaymentsRuntime, business_id: str, order_id: str, url: str) -> str:
    """The ``send_link`` job."""
    repos = await rt.get_repos()
    order = await repos.orders.get(business_id, order_id)
    if order is None:
        raise PermanentPaymentError("order_not_found")
    if order.status != "pending_payment":
        return f"skipped_{order.status}"
    if not isinstance(url, str) or not url.startswith("https://"):
        raise PermanentPaymentError("bad_url")
    if not order.customer_id:
        await rt.notify_business(business_id, msg.business_link_failed_text(order_id, "no customer"),
                                 f"pay-link-failed:{order_id}")
        outcome = "no_customer"
    else:
        outcome = await _send(
            rt, repos, business_id, order.customer_id,
            text=msg.link_text(order_id, order.total_ngn, url, order.mode,
                               rt.settings.payment_link_ttl_h),
            template_key="payment_link",
            params=msg.link_template_params(order_id, order.total_ngn, url),
            dedupe_key=f"pay-link-msg:{order_id}")
    log_event(logger, "payment_link_sent", business_id=business_id, order_id=order_id, outcome=outcome)
    return outcome


# --------------------------------------------------------------------------- 5. expiry


async def expire_order(rt: PaymentsRuntime, business_id: str, order_id: str) -> str:
    """The ``expire`` job: only a still-unpaid order expires."""
    repos = await rt.get_repos()
    changed = await repos.orders.set_status(business_id, order_id, "expired",
                                            only_from=("pending_payment",))
    if not changed:
        return "not_pending"
    order = await repos.orders.get(business_id, order_id)
    outcome = "no_customer"
    if order is not None and order.customer_id:
        try:  # the optional order_expired template is used outside the window when it is named
            named = bool(_load_cfg(rt, business_id).whatsapp.templates.order_expired)
        except cc.ChannelsConfigError:
            named = False
        outcome = await _send(rt, repos, business_id, order.customer_id,
                              text=msg.expired_text(order_id),
                              template_key="order_expired" if named else None,
                              params=msg.expired_template_params(order_id),
                              dedupe_key=f"pay-expired-msg:{order_id}")
    log_event(logger, "payment_order_expired", business_id=business_id, order_id=order_id,
              outcome=outcome)
    return "expired"


# --------------------------------------------------------------------------- 4. paid notices


async def notify_paid(rt: PaymentsRuntime, business_id: str, order_id: str) -> str:
    """The ``paid`` job: confirmation to the customer and a notice to the business."""
    repos = await rt.get_repos()
    order = await repos.orders.get(business_id, order_id)
    if order is None or order.status != "paid":
        raise PermanentPaymentError("order_not_paid")
    outcome = "no_customer"
    if order.customer_id:
        outcome = await _send(rt, repos, business_id, order.customer_id,
                              text=msg.paid_text(order_id, order.total_ngn, order.mode),
                              template_key="order_paid",
                              params=msg.paid_template_params(order_id, order.total_ngn),
                              dedupe_key=f"pay-paid-msg:{order_id}")
    await rt.notify_business(business_id, msg.business_paid_text(order_id, order.total_ngn, order.mode),
                             f"pay-paid-biz:{order_id}")
    log_event(logger, "payment_paid_notified", business_id=business_id, order_id=order_id,
              outcome=outcome)
    return outcome


# --------------------------------------------------------------------------- 4. webhook


@dataclass(frozen=True)
class WebhookOutcome:
    status_code: int
    result: str
    business_id: str | None = None
    order_id: str | None = None


def signed_by(rt: PaymentsRuntime, body: bytes, signature: str | None) -> list[tuple[str, cc.ChannelsConfig]]:
    """Every payable business whose OWN key (of the right kind for its mode) signed ``body``.
    Nothing in the body is read for this."""
    if not signature:
        return []
    out = []
    for bid in cc.business_ids(rt.data_dir):
        try:
            cfg = _load_cfg(rt, bid)
        except cc.ChannelsConfigError:
            continue
        if cfg.mode not in PAYABLE_MODES or not cfg.paystack.enabled:
            continue
        sec = cc.resolve_secrets(bid, cfg, rt.environ)
        if sec.paystack_secret is None or sec.paystack_key_kind != cfg.mode:
            continue
        if verify_signature(body, sec.paystack_secret.get_secret_value(), signature,
                            algorithm="sha512"):
            out.append((bid, cfg))
    return out


async def _handover(rt: PaymentsRuntime, bid: str, order_id: str | None, reason: str,
                    reference: str) -> WebhookOutcome:
    log_event(logger, "payment_mismatch", logging.WARNING, business_id=bid, order_id=order_id,
              reason=reason)
    await rt.notify_business(bid, msg.business_check_text(order_id, reason),
                             f"pay-check:{reference}:{reason}")
    return WebhookOutcome(200, "handover", bid, order_id)


async def process_webhook(rt: PaymentsRuntime, body: bytes, signature: str | None) -> WebhookOutcome:
    """Raises ``WebhookRejected`` (401) for a bad or missing signature; otherwise returns what to
    answer. 503 asks Paystack to retry (storage or the verify call is temporarily unavailable)."""
    signers = signed_by(rt, body, signature)
    if not signers:
        log_event(logger, "paystack_webhook_rejected", logging.WARNING)
        raise WebhookRejected()
    # ---- trusted from here: the body was signed with at least one business's key
    try:
        event = json.loads(body)
    except ValueError:
        return WebhookOutcome(200, "ignored_bad_json")
    if not isinstance(event, dict):
        return WebhookOutcome(200, "ignored_bad_json")
    kind = str(event.get("event") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    meta = parse_metadata(data.get("metadata"))
    reference = str(data.get("reference") or "")
    meta_bid = meta.get("business_id")
    ids = [b for b, _ in signers]
    if meta_bid in ids:
        bid = meta_bid
    elif len(signers) == 1 and meta_bid is None:
        bid = ids[0]
    else:
        log_event(logger, "paystack_webhook_business_mismatch", logging.WARNING, signers=len(ids))
        return WebhookOutcome(200, "ignored_business_mismatch")
    cfg = dict(signers)[bid]
    meta_order = meta.get("order_id") if isinstance(meta.get("order_id"), str) else None

    if kind.startswith(HANDOVER_EVENT_PREFIXES):  # refunds and disputes: hand over, no API calls
        oid = meta_order or reference or None
        log_event(logger, "payment_refund_or_dispute", business_id=bid, order_id=oid,
                  paystack_event=kind)
        await rt.notify_business(bid, msg.business_refund_text(oid, kind),
                                 f"pay-{kind}:{reference or oid}")
        return WebhookOutcome(200, "handover", bid, oid)
    if kind != "charge.success":
        log_event(logger, "paystack_webhook_ignored", business_id=bid, paystack_event=kind[:40])
        return WebhookOutcome(200, "ignored_event", bid)
    if not reference:
        return await _handover(rt, bid, meta_order, "no reference", "none")

    try:
        repos = await rt.get_repos()
    except Exception as exc:  # noqa: BLE001
        log_event(logger, "paystack_webhook_unavailable", logging.WARNING, business_id=bid,
                  error=type(exc).__name__)
        return WebhookOutcome(503, "unavailable", bid)
    order = await repos.orders.get_by_reference(bid, reference)
    if order is None:
        log_event(logger, "paystack_webhook_unknown_reference", logging.WARNING, business_id=bid)
        return WebhookOutcome(200, "ignored_unknown_reference", bid)
    oid = order.order_id
    if meta_order is not None and meta_order != oid:
        return await _handover(rt, bid, oid, "metadata order differs", reference)
    if order.status == "paid":  # idempotent on reference: a redelivery changes nothing
        await repos.jobs.enqueue(bid, JOB_KIND, {"action": PAID, "order_id": oid},
                                 dedupe_key=f"pay-paid:{oid}")
        log_event(logger, "paystack_webhook_duplicate", business_id=bid, order_id=oid)
        return WebhookOutcome(200, "duplicate", bid, oid)
    if order.mode != cfg.mode:
        return await _handover(rt, bid, oid, "order mode differs from business mode", reference)

    try:
        tx = await rt.provider_for(bid, cfg).verify(reference)
    except PaymentError as exc:
        if exc.retryable:
            log_event(logger, "paystack_verify_unavailable", logging.WARNING, business_id=bid,
                      order_id=oid, error=exc.code)
            return WebhookOutcome(503, "verify_unavailable", bid, oid)
        return await _handover(rt, bid, oid, f"verify failed ({exc.code})", reference)

    if tx.status != "success":
        return await _handover(rt, bid, oid, "Paystack status is not success", reference)
    if tx.currency != "NGN":
        return await _handover(rt, bid, oid, "currency is not NGN", reference)
    if tx.reference != reference:
        return await _handover(rt, bid, oid, "reference differs", reference)
    if tx.amount_kobo != naira_to_kobo(order.total_ngn):
        return await _handover(rt, bid, oid, "amount differs from the order total", reference)
    if order.status != "pending_payment":
        return await _handover(rt, bid, oid, f"paid while the order was {order.status}", reference)

    if await repos.orders.mark_paid(bid, oid, paid_at=rt.clock()):
        log_event(logger, "payment_marked_paid", business_id=bid, order_id=oid, mode=order.mode)
        await _emit_order_paid(bid, oid)
        result = "paid"
    else:
        result = "duplicate"  # a concurrent delivery won the race
    await repos.jobs.enqueue(bid, JOB_KIND, {"action": PAID, "order_id": oid},
                             dedupe_key=f"pay-paid:{oid}")
    return WebhookOutcome(200, result, bid, oid)


# --------------------------------------------------------------------------- job dispatch


async def run_job(rt: PaymentsRuntime, business_id: str, payload: dict[str, Any]) -> str:
    action = payload.get("action")
    order_id = payload.get("order_id")
    if action not in ACTIONS or not isinstance(order_id, str) or not order_id:
        raise PermanentPaymentError("bad_payload")
    if action == LINK:
        return await create_link(rt, business_id, order_id)
    if action == SEND_LINK:
        return await send_link(rt, business_id, order_id, payload.get("url", ""))
    if action == EXPIRE:
        return await expire_order(rt, business_id, order_id)
    return await notify_paid(rt, business_id, order_id)


__all__ = ["ACTIONS", "EXPIRE", "JOB_KIND", "LINK", "PAID", "SEND_LINK", "PermanentPaymentError",
           "WebhookOutcome", "create_link", "enqueue_payment_jobs", "expire_order", "notify_paid",
           "on_turn", "placeholder_email", "process_webhook", "run_job", "send_link", "signed_by"]
