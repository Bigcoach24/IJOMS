"""Webhook dedupe (table ``channel_events``) and the metadata-only message log (``message_log``).

``ChannelEventRepo.record`` answers "is this the first time we see this provider event?" atomically:
True exactly once per (business, provider, event id), however many deliveries race.

``MessageLogRepo`` stores ids, kinds and statuses only. It has no text field and never will.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from ..db import Database
from .base import Clock, check_bid, utcnow

PROVIDERS = ("whatsapp", "paystack")
DIRECTIONS = ("in", "out")


# --------------------------------------------------------------------------- channel events


class ChannelEventRepo(Protocol):
    async def record(self, business_id: str, provider: str, provider_event_id: str) -> bool: ...
    async def seen(self, business_id: str, provider: str, provider_event_id: str) -> bool: ...


def _check_provider(provider: str) -> str:
    if provider not in PROVIDERS:
        raise ValueError("unknown provider")
    return provider


class InMemoryChannelEventRepo:
    def __init__(self, clock: Clock = utcnow) -> None:
        self._clock = clock
        self._seen: dict[tuple[str, str, str], datetime] = {}

    async def record(self, business_id: str, provider: str, provider_event_id: str) -> bool:
        key = (check_bid(business_id), _check_provider(provider), provider_event_id)
        if not provider_event_id:
            raise ValueError("provider_event_id is required")
        if key in self._seen:
            return False
        self._seen[key] = self._clock()
        return True

    async def seen(self, business_id: str, provider: str, provider_event_id: str) -> bool:
        return (check_bid(business_id), provider, provider_event_id) in self._seen


class PostgresChannelEventRepo:
    def __init__(self, db: Database, clock: Clock = utcnow) -> None:
        self._db = db
        self._clock = clock

    async def record(self, business_id: str, provider: str, provider_event_id: str) -> bool:
        bid = check_bid(business_id)
        _check_provider(provider)
        if not provider_event_id:
            raise ValueError("provider_event_id is required")
        async with self._db.acquire() as conn:
            r = await conn.fetchrow(
                "insert into channel_events (business_id, provider, provider_event_id, received_at)"
                " values ($1,$2,$3,$4) on conflict do nothing returning 1",
                bid, provider, provider_event_id, self._clock())
        return r is not None

    async def seen(self, business_id: str, provider: str, provider_event_id: str) -> bool:
        async with self._db.acquire() as conn:
            return await conn.fetchval(
                "select exists(select 1 from channel_events where business_id=$1 and provider=$2"
                " and provider_event_id=$3)", check_bid(business_id), provider, provider_event_id)


# --------------------------------------------------------------------------- message log


@dataclass(frozen=True)
class MessageLogEntry:
    id: int
    business_id: str
    customer_id: str | None
    direction: str
    kind: str
    provider_message_id: str | None
    status: str
    created_at: datetime
    updated_at: datetime


class MessageLogRepo(Protocol):
    async def log(self, business_id: str, *, direction: str, kind: str, status: str,
                  customer_id: str | None = None, provider_message_id: str | None = None) -> int: ...
    async def update_status(self, business_id: str, provider_message_id: str, status: str) -> bool: ...
    async def list_for_customer(self, business_id: str, customer_id: str,
                                limit: int = 100) -> list[MessageLogEntry]: ...


def _check_direction(direction: str) -> str:
    if direction not in DIRECTIONS:
        raise ValueError("direction must be 'in' or 'out'")
    return direction


class InMemoryMessageLogRepo:
    def __init__(self, clock: Clock = utcnow) -> None:
        self._clock = clock
        self._rows: dict[int, MessageLogEntry] = {}
        self._next = 1

    async def log(self, business_id: str, *, direction: str, kind: str, status: str,
                  customer_id: str | None = None, provider_message_id: str | None = None) -> int:
        bid = check_bid(business_id)
        _check_direction(direction)
        if provider_message_id is not None:
            for e in self._rows.values():
                if e.business_id == bid and e.provider_message_id == provider_message_id:
                    return e.id  # idempotent per provider message id, like the unique index
        now = self._clock()
        e = MessageLogEntry(self._next, bid, customer_id, direction, kind, provider_message_id,
                            status, now, now)
        self._rows[e.id] = e
        self._next += 1
        return e.id

    async def update_status(self, business_id: str, provider_message_id: str, status: str) -> bool:
        bid = check_bid(business_id)
        for e in self._rows.values():
            if e.business_id == bid and e.provider_message_id == provider_message_id:
                self._rows[e.id] = dataclasses.replace(e, status=status, updated_at=self._clock())
                return True
        return False

    async def list_for_customer(self, business_id: str, customer_id: str,
                                limit: int = 100) -> list[MessageLogEntry]:
        bid = check_bid(business_id)
        rows = [e for e in self._rows.values() if e.business_id == bid and e.customer_id == customer_id]
        return sorted(rows, key=lambda e: e.id)[:limit]


_COLS = "id, business_id, customer_id, direction, kind, provider_message_id, status, created_at, updated_at"


def _row(r: Any) -> MessageLogEntry:
    return MessageLogEntry(**dict(r))


class PostgresMessageLogRepo:
    def __init__(self, db: Database, clock: Clock = utcnow) -> None:
        self._db = db
        self._clock = clock

    async def log(self, business_id: str, *, direction: str, kind: str, status: str,
                  customer_id: str | None = None, provider_message_id: str | None = None) -> int:
        bid = check_bid(business_id)
        _check_direction(direction)
        now = self._clock()
        async with self._db.acquire() as conn:
            r = await conn.fetchrow(
                "insert into message_log (business_id, customer_id, direction, kind, provider_message_id,"
                " status, created_at, updated_at) values ($1,$2,$3,$4,$5,$6,$7,$7)"
                " on conflict (business_id, provider_message_id) where provider_message_id is not null"
                " do nothing returning id",
                bid, customer_id, direction, kind, provider_message_id, status, now)
            if r is None:
                r = await conn.fetchrow(
                    "select id from message_log where business_id=$1 and provider_message_id=$2",
                    bid, provider_message_id)
        return r["id"]

    async def update_status(self, business_id: str, provider_message_id: str, status: str) -> bool:
        async with self._db.acquire() as conn:
            res = await conn.execute(
                "update message_log set status=$3, updated_at=$4 where business_id=$1"
                " and provider_message_id=$2", check_bid(business_id), provider_message_id, status,
                self._clock())
        return res.endswith(" 1")

    async def list_for_customer(self, business_id: str, customer_id: str,
                                limit: int = 100) -> list[MessageLogEntry]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"select {_COLS} from message_log where business_id=$1 and customer_id=$2"
                f" order by id limit $3", check_bid(business_id), customer_id, limit)
        return [_row(r) for r in rows]
