"""In-process turn events: the seam the reminders package uses to plan follow-ups.

    from ijoms_agent import events

    @events.add_turn_listener
    async def plan_followups(business, state, result) -> None: ...

    await events.emit_turn_complete(business, state, result)     # callers, AFTER saving the turn

``on_turn_complete`` is a plain list of listeners ``(business: Business, state: SessionState,
result: TurnResult) -> Awaitable[None] | None``. ``state`` is the SAVED state (``result.state``).
``result.order_record`` is set on the turn that confirmed an order.

Who emits: whoever saves the turn. The website (``service.py`` POST /v1/chat) emits after
``store.save``; a channel worker must do the same after its own save. A turn that failed (nothing
saved) emits nothing.

Rules for listeners: they run in registration order, each under ``LISTENER_TIMEOUT_S``. A listener
that raises or times out is logged (listener name and exception TYPE only) and skipped; it never
changes the reply or fails the turn. With no listeners registered nothing happens at all. Never log
message text from a listener.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Union

from .logging_setup import LOGGER_NAME, get_logger, log_event
from .models import Business, SessionState, TurnResult

logger = get_logger(f"{LOGGER_NAME}.events")

TurnListener = Callable[[Business, SessionState, TurnResult], Union[Awaitable[None], None]]

LISTENER_TIMEOUT_S = 5.0

on_turn_complete: list[TurnListener] = []


def add_turn_listener(fn: TurnListener) -> TurnListener:
    """Register ``fn`` once (usable as a decorator). Registering the same function twice is a no-op."""
    if fn not in on_turn_complete:
        on_turn_complete.append(fn)
    return fn


def remove_turn_listener(fn: TurnListener) -> None:
    if fn in on_turn_complete:
        on_turn_complete.remove(fn)


def clear_turn_listeners() -> None:
    """Tests only."""
    on_turn_complete.clear()


def _name(fn: object) -> str:
    return getattr(fn, "__qualname__", None) or type(fn).__name__


async def emit_turn_complete(business: Business, state: SessionState, result: TurnResult, *,
                             timeout_s: float = LISTENER_TIMEOUT_S) -> int:
    """Run every listener. Returns how many finished without error. Never raises (except
    cancellation)."""
    ok = 0
    for fn in list(on_turn_complete):
        try:
            value = fn(business, state, result)
            if inspect.isawaitable(value):
                await asyncio.wait_for(value, timeout=timeout_s)
            ok += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  (a listener must never break a turn)
            log_event(logger, "turn_listener_failed", logging.WARNING,
                      business_id=business.business_id, listener=_name(fn),
                      error=type(exc).__name__)
    return ok


# --------------------------------------------------------------------------- order paid
#
#     events.add_order_paid_listener(fn)          # fn(business_id, order_id) -> Awaitable[None] | None
#     await events.emit_order_paid(business_id, order_id)   # payments, AFTER mark_paid succeeded
#
# Emit once per order, after ``orders.mark_paid`` returned True (the order row is ``paid`` with
# ``paid_at`` set). Same rules as turn listeners: registration order, each under
# ``LISTENER_TIMEOUT_S``, failures logged (listener name and exception TYPE) and skipped, never raised.

OrderPaidListener = Callable[[str, str], Union[Awaitable[None], None]]

on_order_paid: list[OrderPaidListener] = []


def add_order_paid_listener(fn: OrderPaidListener) -> None:
    """Register ``fn`` once. Registering the same function twice is a no-op."""
    if fn not in on_order_paid:
        on_order_paid.append(fn)


def remove_order_paid_listener(fn: OrderPaidListener) -> None:
    if fn in on_order_paid:
        on_order_paid.remove(fn)


def clear_order_paid_listeners() -> None:
    """Tests only."""
    on_order_paid.clear()


async def emit_order_paid(business_id: str, order_id: str, *,
                          timeout_s: float = LISTENER_TIMEOUT_S) -> None:
    """Run every order-paid listener. Never raises (except cancellation)."""
    for fn in list(on_order_paid):
        try:
            value = fn(business_id, order_id)
            if inspect.isawaitable(value):
                await asyncio.wait_for(value, timeout=timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  (a listener must never break the payment flow)
            log_event(logger, "order_paid_listener_failed", logging.WARNING,
                      business_id=business_id, listener=_name(fn), error=type(exc).__name__)


__all__ = ["LISTENER_TIMEOUT_S", "OrderPaidListener", "TurnListener", "add_order_paid_listener",
           "add_turn_listener", "clear_order_paid_listeners", "clear_turn_listeners",
           "emit_order_paid", "emit_turn_complete", "on_order_paid", "on_turn_complete",
           "remove_order_paid_listener", "remove_turn_listener"]
