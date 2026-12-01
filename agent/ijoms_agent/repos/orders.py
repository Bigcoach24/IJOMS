"""Orders (table ``orders``). Totals are computed by code before ``create``; this repo stores them.

``mark_paid`` is the idempotent step of the Paystack webhook: it moves ``pending_payment -> paid``
exactly once and reports whether THIS call made the change.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ..db import Database
from .base import Clock, aware, check_bid, utcnow

ORDER_STATUSES = ("pending_payment", "paid", "cancelled", "expired", "simulated")
MODES = ("demo", "test", "live")


@dataclass(frozen=True)
class Order:
    business_id: str
    order_id: str
    status: str
    mode: str
    subtotal_ngn: int
    total_ngn: int
    items: list[dict[str, Any]] = field(default_factory=list)
    delivery_fee_ngn: int | None = None
    delivery: dict[str, Any] = field(default_factory=dict)  # personal data
    customer_id: str | None = None
    session_id: str | None = None
    paystack_reference: str | None = None
    paid_at: datetime | None = None
    created_at: datetime | None = None  # set by the repo

    def __repr__(self) -> str:
        return f"Order({self.business_id}/{self.order_id}, {self.status}, total={self.total_ngn})"


class OrderRepo(Protocol):
    async def create(self, business_id: str, order: Order) -> Order: ...
    async def get(self, business_id: str, order_id: str) -> Order | None: ...
    async def get_by_reference(self, business_id: str, reference: str) -> Order | None: ...
    async def set_reference(self, business_id: str, order_id: str, reference: str) -> Order | None: ...
    async def mark_paid(self, business_id: str, order_id: str,
                        paid_at: datetime | None = None) -> bool: ...
    async def set_status(self, business_id: str, order_id: str, status: str, *,
                         only_from: tuple[str, ...] = ("pending_payment",)) -> bool: ...
    async def list_for_customer(self, business_id: str, customer_id: str) -> list[Order]: ...
    async def list_since(self, business_id: str, since: datetime) -> list[Order]: ...
    async def erase_personal_data(self, business_id: str, *, customer_id: str | None = None,
                                  phone_e164: str | None = None) -> int:
        """NDPA erasure: strip name, phone and address from the ``delivery`` of this business's orders
        that belong to ``customer_id`` or carry ``phone_e164``. Totals, items and the city stay
        (anonymised). Returns how many orders changed."""
        ...


def anonymised_delivery(delivery: dict[str, Any]) -> dict[str, Any]:
    city = delivery.get("city") if isinstance(delivery, dict) else None
    return {"city": city, "erased": True}


class OrderExists(ValueError):
    pass


def _validate(business_id: str, order: Order) -> None:
    check_bid(business_id)
    if order.business_id != business_id:
        raise ValueError("order.business_id does not match business_id")
    if order.status not in ORDER_STATUSES:
        raise ValueError("unknown order status")
    if order.mode not in MODES:
        raise ValueError("unknown mode")
    if not order.order_id:
        raise ValueError("order_id is required")


# --------------------------------------------------------------------------- in memory


class InMemoryOrderRepo:
    def __init__(self, clock: Clock = utcnow) -> None:
        self._clock = clock
        self._rows: dict[tuple[str, str], Order] = {}

    async def create(self, business_id: str, order: Order) -> Order:
        _validate(business_id, order)
        key = (business_id, order.order_id)
        if key in self._rows:
            raise OrderExists(order.order_id)
        if order.paystack_reference and any(
                o.paystack_reference == order.paystack_reference for o in self._rows.values()):
            raise OrderExists("paystack_reference")
        stored = dataclasses.replace(order, created_at=order.created_at or self._clock())
        self._rows[key] = stored
        return stored

    async def get(self, business_id: str, order_id: str) -> Order | None:
        return self._rows.get((check_bid(business_id), order_id))

    async def get_by_reference(self, business_id: str, reference: str) -> Order | None:
        bid = check_bid(business_id)
        for o in self._rows.values():
            if o.business_id == bid and o.paystack_reference == reference:
                return o
        return None

    async def set_reference(self, business_id: str, order_id: str, reference: str) -> Order | None:
        bid = check_bid(business_id)
        o = self._rows.get((bid, order_id))
        if o is None:
            return None
        if any(x.paystack_reference == reference and x is not o for x in self._rows.values()):
            raise OrderExists("paystack_reference")
        o = dataclasses.replace(o, paystack_reference=reference)
        self._rows[(bid, order_id)] = o
        return o

    async def mark_paid(self, business_id: str, order_id: str,
                        paid_at: datetime | None = None) -> bool:
        bid = check_bid(business_id)
        o = self._rows.get((bid, order_id))
        if o is None or o.status != "pending_payment":
            return False
        self._rows[(bid, order_id)] = dataclasses.replace(
            o, status="paid", paid_at=aware(paid_at) if paid_at else self._clock())
        return True

    async def set_status(self, business_id: str, order_id: str, status: str, *,
                         only_from: tuple[str, ...] = ("pending_payment",)) -> bool:
        bid = check_bid(business_id)
        if status not in ORDER_STATUSES:
            raise ValueError("unknown order status")
        o = self._rows.get((bid, order_id))
        if o is None or o.status not in only_from:
            return False
        self._rows[(bid, order_id)] = dataclasses.replace(o, status=status)
        return True

    async def list_for_customer(self, business_id: str, customer_id: str) -> list[Order]:
        bid = check_bid(business_id)
        rows = [o for o in self._rows.values() if o.business_id == bid and o.customer_id == customer_id]
        return sorted(rows, key=lambda o: (o.created_at, o.order_id))  # type: ignore[arg-type,return-value]

    async def list_since(self, business_id: str, since: datetime) -> list[Order]:
        bid = check_bid(business_id)
        rows = [o for o in self._rows.values()
                if o.business_id == bid and o.created_at is not None and o.created_at >= since]
        return sorted(rows, key=lambda o: (o.created_at, o.order_id))  # type: ignore[arg-type,return-value]

    async def erase_personal_data(self, business_id: str, *, customer_id: str | None = None,
                                  phone_e164: str | None = None) -> int:
        bid = check_bid(business_id)
        if not customer_id and not phone_e164:
            return 0
        n = 0
        for key, o in list(self._rows.items()):
            if o.business_id != bid or o.delivery.get("erased"):
                continue
            if (customer_id and o.customer_id == customer_id) or (
                    phone_e164 and o.delivery.get("phone") == phone_e164):
                self._rows[key] = dataclasses.replace(o, delivery=anonymised_delivery(o.delivery))
                n += 1
        return n


# --------------------------------------------------------------------------- postgres

_COLS = ("business_id, order_id, status, mode, subtotal_ngn, total_ngn, items, delivery_fee_ngn, "
         "delivery, customer_id, session_id, paystack_reference, paid_at, created_at")


def _row(r: Any) -> Order | None:
    return None if r is None else Order(**dict(r))


class PostgresOrderRepo:
    def __init__(self, db: Database, clock: Clock = utcnow) -> None:
        self._db = db
        self._clock = clock

    async def create(self, business_id: str, order: Order) -> Order:
        _validate(business_id, order)
        import asyncpg  # noqa: PLC0415

        o = order
        try:
            async with self._db.acquire() as conn:
                r = await conn.fetchrow(
                    f"insert into orders ({_COLS}) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)"
                    f" returning {_COLS}",
                    business_id, o.order_id, o.status, o.mode, o.subtotal_ngn, o.total_ngn, o.items,
                    o.delivery_fee_ngn, o.delivery, o.customer_id, o.session_id, o.paystack_reference,
                    o.paid_at, o.created_at or self._clock())
        except asyncpg.UniqueViolationError as exc:
            raise OrderExists(o.order_id) from exc
        return _row(r)  # type: ignore[return-value]

    async def get(self, business_id: str, order_id: str) -> Order | None:
        async with self._db.acquire() as conn:
            return _row(await conn.fetchrow(
                f"select {_COLS} from orders where business_id=$1 and order_id=$2",
                check_bid(business_id), order_id))

    async def get_by_reference(self, business_id: str, reference: str) -> Order | None:
        async with self._db.acquire() as conn:
            return _row(await conn.fetchrow(
                f"select {_COLS} from orders where business_id=$1 and paystack_reference=$2",
                check_bid(business_id), reference))

    async def set_reference(self, business_id: str, order_id: str, reference: str) -> Order | None:
        import asyncpg  # noqa: PLC0415

        try:
            async with self._db.acquire() as conn:
                return _row(await conn.fetchrow(
                    f"update orders set paystack_reference=$3 where business_id=$1 and order_id=$2"
                    f" returning {_COLS}", check_bid(business_id), order_id, reference))
        except asyncpg.UniqueViolationError as exc:
            raise OrderExists("paystack_reference") from exc

    async def mark_paid(self, business_id: str, order_id: str,
                        paid_at: datetime | None = None) -> bool:
        async with self._db.acquire() as conn:
            status = await conn.execute(
                "update orders set status='paid', paid_at=$3 where business_id=$1 and order_id=$2"
                " and status='pending_payment'",
                check_bid(business_id), order_id, aware(paid_at) if paid_at else self._clock())
        return status.endswith(" 1")

    async def set_status(self, business_id: str, order_id: str, status: str, *,
                         only_from: tuple[str, ...] = ("pending_payment",)) -> bool:
        if status not in ORDER_STATUSES:
            raise ValueError("unknown order status")
        async with self._db.acquire() as conn:
            res = await conn.execute(
                "update orders set status=$3 where business_id=$1 and order_id=$2"
                " and status = any($4::text[])",
                check_bid(business_id), order_id, status, list(only_from))
        return res.endswith(" 1")

    async def list_for_customer(self, business_id: str, customer_id: str) -> list[Order]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"select {_COLS} from orders where business_id=$1 and customer_id=$2"
                f" order by created_at, order_id", check_bid(business_id), customer_id)
        return [_row(r) for r in rows]  # type: ignore[misc]

    async def list_since(self, business_id: str, since: datetime) -> list[Order]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"select {_COLS} from orders where business_id=$1 and created_at >= $2"
                f" order by created_at, order_id", check_bid(business_id), aware(since))
        return [_row(r) for r in rows]  # type: ignore[misc]

    async def erase_personal_data(self, business_id: str, *, customer_id: str | None = None,
                                  phone_e164: str | None = None) -> int:
        bid = check_bid(business_id)
        if not customer_id and not phone_e164:
            return 0
        async with self._db.acquire() as conn:
            res = await conn.execute(
                "update orders set delivery = jsonb_build_object('city', delivery->'city', 'erased', true)"
                " where business_id=$1 and not coalesce((delivery->>'erased')::boolean, false)"
                " and ((customer_id is not null and customer_id = $2)"
                " or ($3::text is not null and delivery->>'phone' = $3))",
                bid, customer_id, phone_e164)
        return int(res.split()[-1])
