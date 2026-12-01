"""Payments (Phase 3): Paystack payment links and the signed webhook. Switched on by ENABLE_PAYSTACK
(default off); while off, nothing in this package is imported.

What goes here (architecture Phase 2/3 section 8):
  - a ``PaymentProvider`` interface with Paystack as the only implementation (Flutterwave: seam only).
  - a module exposing ``router`` (fastapi.APIRouter) with POST /v1/payments/paystack/webhook.
    Verify x-paystack-signature (HMAC SHA512) on the RAW body before parsing:
    ``webhooks.raw_body`` + ``webhooks.verify_signature(..., algorithm="sha512")``.
  - optionally ``jobs.py`` with ``register(worker)`` for the ``payment_confirmation`` job.
Orders come from ``order_sink.RepoOrderSink`` (status pending_payment, totals computed by code);
mark paid with ``repos.orders.mark_paid`` (idempotent) only after the verify call matches the stored
total. Use ``channels_config.resolve_secrets`` for the business's key.
"""
