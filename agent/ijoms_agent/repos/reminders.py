"""Planned follow-ups and reorder reminders (table ``planned_reminders``).

This repo only stores plans. The reminders package decides what to plan and re-checks consent,
quiet hours, window and mode before sending (architecture section 7); it marks each row ``sent`` or
``cancelled`` with a reason. ``list_due`` is the scheduler's read and, like job claiming, may span
every business via the explicit ``ALL_BUSINESSES`` scope.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from ..db import Database
from .base import BusinessScope, Clock, aware, check_bid, check_scope, utcnow

REMINDER_KINDS = ("followup_enquiry", "followup_unfinished_order", "reorder_reminder")
REMINDER_STATUSES = ("planned", "sent", "cancelled")


@dataclass(frozen=True)
class PlannedReminder:
    id: int
    business_id: str
    customer_id: str
    kind: str
    due_at: datetime
    status: str
    sku: str | None = None
    order_id: str | None = None
    sent_at: datetime | None = None
    template_name: str | None = None
    cancelled_reason: str | None = None
    dedupe_key: str | None = None
    created_at: datetime | None = None


class ReminderRepo(Protocol):
    async def plan(self, business_id: str, customer_id: str, kind: str, due_at: datetime, *,
                   sku: str | None = None, order_id: str | None = None,
                   template_name: str | None = None, dedupe_key: str | None = None) -> int | None: ...
    async def get(self, business_id: str, reminder_id: int) -> PlannedReminder | None: ...
    async def list_due(self, scope: BusinessScope, now: datetime | None = None,
                       limit: int = 100) -> list[PlannedReminder]: ...
    async def mark_sent(self, business_id: str, reminder_id: int,
                        at: datetime | None = None) -> bool: ...
    async def cancel(self, business_id: str, reminder_id: int, reason: str) -> bool: ...
    async def cancel_for_customer(self, business_id: str, customer_id: str, reason: str, *,
                                  kinds: tuple[str, ...] | None = None) -> int: ...
    async def list_for_customer(self, business_id: str, customer_id: str) -> list[PlannedReminder]: ...


def _check_kind(kind: str) -> str:
    if kind not in REMINDER_KINDS:
        raise ValueError("unknown reminder kind")
    return kind


# --------------------------------------------------------------------------- in memory


class InMemoryReminderRepo:
    def __init__(self, clock: Clock = utcnow) -> None:
        self._clock = clock
        self._rows: dict[int, PlannedReminder] = {}
        self._dedupe: set[tuple[str, str]] = set()
        self._next = 1

    async def plan(self, business_id: str, customer_id: str, kind: str, due_at: datetime, *,
                   sku: str | None = None, order_id: str | None = None,
                   template_name: str | None = None, dedupe_key: str | None = None) -> int | None:
        bid = check_bid(business_id)
        _check_kind(kind)
        if dedupe_key is not None:
            if (bid, dedupe_key) in self._dedupe:
                return None
            self._dedupe.add((bid, dedupe_key))
        r = PlannedReminder(self._next, bid, customer_id, kind, aware(due_at), "planned", sku, order_id,
                            None, template_name, None, dedupe_key, self._clock())
        self._rows[r.id] = r
        self._next += 1
        return r.id

    async def get(self, business_id: str, reminder_id: int) -> PlannedReminder | None:
        r = self._rows.get(reminder_id)
        return r if r is not None and r.business_id == check_bid(business_id) else None

    async def list_due(self, scope: BusinessScope, now: datetime | None = None,
                       limit: int = 100) -> list[PlannedReminder]:
        bid = check_scope(scope)
        now = now or self._clock()
        due = [r for r in self._rows.values() if r.status == "planned" and r.due_at <= now
               and (bid is None or r.business_id == bid)]
        return sorted(due, key=lambda r: (r.due_at, r.id))[:limit]

    def _set(self, bid: str, rid: int, **changes: Any) -> bool:
        r = self._rows.get(rid)
        if r is None or r.business_id != bid or r.status != "planned":
            return False
        self._rows[rid] = dataclasses.replace(r, **changes)
        return True

    async def mark_sent(self, business_id: str, reminder_id: int,
                        at: datetime | None = None) -> bool:
        return self._set(check_bid(business_id), reminder_id, status="sent",
                         sent_at=aware(at) if at else self._clock())

    async def cancel(self, business_id: str, reminder_id: int, reason: str) -> bool:
        return self._set(check_bid(business_id), reminder_id, status="cancelled", cancelled_reason=reason)

    async def cancel_for_customer(self, business_id: str, customer_id: str, reason: str, *,
                                  kinds: tuple[str, ...] | None = None) -> int:
        bid = check_bid(business_id)
        n = 0
        for r in list(self._rows.values()):
            if r.business_id == bid and r.customer_id == customer_id and (kinds is None or r.kind in kinds):
                n += self._set(bid, r.id, status="cancelled", cancelled_reason=reason)
        return n

    async def list_for_customer(self, business_id: str, customer_id: str) -> list[PlannedReminder]:
        bid = check_bid(business_id)
        return sorted((r for r in self._rows.values()
                       if r.business_id == bid and r.customer_id == customer_id), key=lambda r: r.id)


# --------------------------------------------------------------------------- postgres

_COLS = ("id, business_id, customer_id, kind, due_at, status, sku, order_id, sent_at, template_name, "
         "cancelled_reason, dedupe_key, created_at")


def _row(r: Any) -> PlannedReminder | None:
    return None if r is None else PlannedReminder(**dict(r))


class PostgresReminderRepo:
    def __init__(self, db: Database, clock: Clock = utcnow) -> None:
        self._db = db
        self._clock = clock

    async def plan(self, business_id: str, customer_id: str, kind: str, due_at: datetime, *,
                   sku: str | None = None, order_id: str | None = None,
                   template_name: str | None = None, dedupe_key: str | None = None) -> int | None:
        bid = check_bid(business_id)
        _check_kind(kind)
        async with self._db.acquire() as conn:
            r = await conn.fetchrow(
                "insert into planned_reminders (business_id, customer_id, kind, due_at, sku, order_id,"
                " template_name, dedupe_key, created_at) values ($1,$2,$3,$4,$5,$6,$7,$8,$9)"
                " on conflict (business_id, dedupe_key) do nothing returning id",
                bid, customer_id, kind, aware(due_at), sku, order_id, template_name, dedupe_key,
                self._clock())
        return None if r is None else r["id"]

    async def get(self, business_id: str, reminder_id: int) -> PlannedReminder | None:
        async with self._db.acquire() as conn:
            return _row(await conn.fetchrow(
                f"select {_COLS} from planned_reminders where business_id=$1 and id=$2",
                check_bid(business_id), reminder_id))

    async def list_due(self, scope: BusinessScope, now: datetime | None = None,
                       limit: int = 100) -> list[PlannedReminder]:
        bid = check_scope(scope)
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"select {_COLS} from planned_reminders where status='planned' and due_at <= $1"
                f" and ($2::text is null or business_id=$2) order by due_at, id limit $3",
                now or self._clock(), bid, limit)
        return [_row(r) for r in rows]  # type: ignore[misc]

    async def _set(self, sql_set: str, bid: str, rid: int, *args: Any) -> bool:
        async with self._db.acquire() as conn:
            res = await conn.execute(
                f"update planned_reminders set {sql_set} where business_id=$1 and id=$2"
                f" and status='planned'", bid, rid, *args)
        return res.endswith(" 1")

    async def mark_sent(self, business_id: str, reminder_id: int,
                        at: datetime | None = None) -> bool:
        return await self._set("status='sent', sent_at=$3", check_bid(business_id), reminder_id,
                               aware(at) if at else self._clock())

    async def cancel(self, business_id: str, reminder_id: int, reason: str) -> bool:
        return await self._set("status='cancelled', cancelled_reason=$3", check_bid(business_id),
                               reminder_id, reason)

    async def cancel_for_customer(self, business_id: str, customer_id: str, reason: str, *,
                                  kinds: tuple[str, ...] | None = None) -> int:
        async with self._db.acquire() as conn:
            res = await conn.execute(
                "update planned_reminders set status='cancelled', cancelled_reason=$3"
                " where business_id=$1 and customer_id=$2 and status='planned'"
                " and ($4::text[] is null or kind = any($4::text[]))",
                check_bid(business_id), customer_id, reason, list(kinds) if kinds is not None else None)
        return int(res.split()[-1])

    async def list_for_customer(self, business_id: str, customer_id: str) -> list[PlannedReminder]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"select {_COLS} from planned_reminders where business_id=$1 and customer_id=$2 order by id",
                check_bid(business_id), customer_id)
        return [_row(r) for r in rows]  # type: ignore[misc]
