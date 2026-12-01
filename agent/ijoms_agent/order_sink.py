"""Where a confirmed order goes: the ``OrderSink`` seam the engine calls on the confirmation turn.

    record = await sink.create_order(business, state, order_draft, mode)    # -> OrderRecord

* ``SimulatedOrderSink`` (the engine's default): Phase 1 behaviour. Nothing is stored; the record
  carries the SIM- id the confirm tool generated. Demo mode only.
* ``RepoOrderSink``: writes the ``orders`` repo. Status ``pending_payment`` in test and live
  (``simulated`` in demo), mode recorded, items and totals computed by CODE from the catalogue (never
  from the model). Idempotent per (business, session, turn): a turn retried after a failed save
  gets the same order id and the existing row back, never a second order.

The customer-facing wording for each mode is here too (``confirmation_reply`` and ``order_notice``),
in the voice of docs/agent/VOICE_GUIDE.md: demo keeps the "simulated" text; test and live say
"order received", and test also says TEST.

Callers: the website (service.py) always runs demo with the default sink. A channel worker builds
``RepoOrderSink(repos.orders, catalogue, customer_id=...)`` per turn and passes it with the
business's mode: ``run_turn(..., order_sink=sink, mode=cfg.mode)``.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Protocol

from .catalogue import CatalogueRepo
from .models import (
    BUSINESS_MODES,
    SIMULATED_ORDER_NOTICE,
    Business,
    BusinessMode,
    OrderDraft,
    OrderRecord,
    SessionState,
)

if TYPE_CHECKING:  # pragma: no cover
    from .repos.orders import OrderRepo

TEST_ORDER_NOTICE = "TEST order: no real money is taken and nothing will be delivered."
LIVE_ORDER_NOTICE = "No payment has been taken yet."


def demo_confirmation_reply(order_id: str) -> str:
    """The Phase 1 text (engine.confirmed_reply is this function)."""
    return (
        f"Thank you, all done! Your demo order {order_id} is recorded as a simulation only. "
        "No real order was placed and no payment was taken."
    )


def confirmation_reply(order_id: str, mode: BusinessMode) -> str:
    """The fixed reply on the turn an order is confirmed. Code, never the model."""
    if mode == "demo":
        return demo_confirmation_reply(order_id)
    if mode == "test":
        return (f"Thank you, your order {order_id} is received. This is a TEST order, so no real "
                "money is taken and nothing will be delivered.")
    if mode == "live":
        return (f"Thank you, your order {order_id} is received. No payment has been taken yet; "
                "the payment details come next.")
    raise ValueError("unknown mode")


def order_notice(mode: BusinessMode) -> str:
    """The label under the order summary (OrderView.notice)."""
    return {"demo": SIMULATED_ORDER_NOTICE, "test": TEST_ORDER_NOTICE, "live": LIVE_ORDER_NOTICE}[mode]


class OrderSink(Protocol):
    async def create_order(self, business: Business, state: SessionState, order_draft: OrderDraft,
                           mode: BusinessMode) -> OrderRecord:
        """Record a confirmed order and return it. ``state`` is the turn's updated state (its
        ``turn_count`` is the confirming turn); ``order_draft`` is ``state.order``. Raise on any
        failure: the engine turns it into ``AgentUnavailable("order_failed")`` and nothing is saved."""
        ...


def check_mode(mode: str) -> BusinessMode:
    if mode not in BUSINESS_MODES:
        raise ValueError("mode must be demo, test or live")
    return mode  # type: ignore[return-value]


class SimulatedOrderSink:
    """Phase 1: nothing is stored. Refuses any mode but demo (a test/live business must never get a
    simulated order by accident)."""

    async def create_order(self, business: Business, state: SessionState, order_draft: OrderDraft,
                           mode: BusinessMode) -> OrderRecord:
        if mode != "demo":
            raise ValueError("SimulatedOrderSink is for demo mode only")
        if not order_draft.simulated_order_id:
            raise ValueError("the confirm tool did not set a simulated order id")
        return OrderRecord(order_id=order_draft.simulated_order_id, mode="demo", status="simulated")


SIMULATED_SINK = SimulatedOrderSink()


def order_id_for(business_id: str, session_id: str, turn: int) -> str:
    """Deterministic per confirming turn, so a retried turn finds its own order instead of a twin."""
    digest = hashlib.sha256(f"{business_id}:{session_id}:{turn}".encode()).hexdigest()
    return "ORD-" + digest[:10].upper()


class RepoOrderSink:
    """Writes the orders repo. ``customer_id`` ties the order to a customers row (channel callers
    know it; the website does not)."""

    def __init__(self, orders: OrderRepo, catalogue: CatalogueRepo, *,
                 customer_id: str | None = None) -> None:
        self.orders = orders
        self.catalogue = catalogue
        self.customer_id = customer_id

    def with_customer(self, customer_id: str | None) -> RepoOrderSink:
        return RepoOrderSink(self.orders, self.catalogue, customer_id=customer_id)

    async def create_order(self, business: Business, state: SessionState, order_draft: OrderDraft,
                           mode: BusinessMode) -> OrderRecord:
        from .engine import order_view  # noqa: PLC0415  (engine imports this module)
        from .repos.orders import Order, OrderExists  # noqa: PLC0415

        check_mode(mode)
        bid = business.business_id
        if state.business_id != bid:
            raise ValueError("session belongs to a different business")
        view = order_view(order_draft, self.catalogue, bid)
        if not view.items or view.missing or view.delivery_fee_ngn is None:
            raise ValueError("order is not complete")
        if len(view.items) != len(order_draft.items):
            raise ValueError("an item has no confirmed price")
        order = Order(
            business_id=bid,
            order_id=order_id_for(bid, state.session_id, state.turn_count),
            status="simulated" if mode == "demo" else "pending_payment",
            mode=mode,
            subtotal_ngn=view.subtotal_ngn,
            delivery_fee_ngn=view.delivery_fee_ngn,
            total_ngn=view.total_ngn,
            items=[line.model_dump() for line in view.items],
            delivery=view.customer.model_dump(),
            customer_id=self.customer_id,
            session_id=state.session_id,
        )
        try:
            stored = await self.orders.create(bid, order)
        except OrderExists:
            existing = await self.orders.get(bid, order.order_id)
            if existing is None or existing.session_id != state.session_id:
                raise
            stored = existing
        return OrderRecord(order_id=stored.order_id, mode=stored.mode,  # type: ignore[arg-type]
                           status=stored.status,  # type: ignore[arg-type]
                           subtotal_ngn=stored.subtotal_ngn, delivery_fee_ngn=stored.delivery_fee_ngn,
                           total_ngn=stored.total_ngn, created_at=stored.created_at)


__all__ = ["LIVE_ORDER_NOTICE", "SIMULATED_SINK", "TEST_ORDER_NOTICE", "OrderSink", "RepoOrderSink",
           "SimulatedOrderSink", "check_mode", "confirmation_reply", "demo_confirmation_reply",
           "order_id_for", "order_notice"]
