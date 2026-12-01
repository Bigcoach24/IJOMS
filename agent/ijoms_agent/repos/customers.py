"""Customers and their consent (table ``customers``). Personal data: never log fields of a Customer."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from ..db import Database
from .base import Clock, aware, check_bid, new_id, utcnow

Channel = Literal["whatsapp", "web"]
CHANNELS = ("whatsapp", "web")


@dataclass(frozen=True)
class Customer:
    business_id: str
    customer_id: str
    channel: str
    channel_user_id: str
    phone_e164: str | None
    name: str | None
    created_at: datetime
    last_inbound_at: datetime | None
    consent_marketing: bool
    consent_reminders: bool
    consent_updated_at: datetime | None
    opted_out_at: datetime | None

    def __repr__(self) -> str:  # keep personal data out of tracebacks and logs
        return f"Customer({self.business_id}/{self.customer_id}, channel={self.channel})"

    @property
    def opted_out(self) -> bool:
        return self.opted_out_at is not None

    @property
    def may_receive_reminders(self) -> bool:
        return self.consent_reminders and not self.opted_out

    @property
    def may_receive_marketing(self) -> bool:
        return self.consent_marketing and not self.opted_out


class CustomerRepo(Protocol):
    async def get_or_create(self, business_id: str, channel: str, channel_user_id: str, *,
                            phone_e164: str | None = None, name: str | None = None) -> Customer: ...
    async def get(self, business_id: str, customer_id: str) -> Customer | None: ...
    async def find_by_channel_user(self, business_id: str, channel: str,
                                   channel_user_id: str) -> Customer | None: ...
    async def find_by_phone(self, business_id: str, phone_e164: str) -> list[Customer]:
        """Every customer of ``business_id`` with this phone (one per channel at most), oldest
        first. Empty list when none. Never searches another business."""
        ...
    async def touch_inbound(self, business_id: str, customer_id: str,
                            at: datetime | None = None) -> None: ...
    async def set_consent(self, business_id: str, customer_id: str, *,
                          reminders: bool | None = None, marketing: bool | None = None) -> Customer | None: ...
    async def opt_out(self, business_id: str, customer_id: str) -> Customer | None: ...
    async def opt_in(self, business_id: str, customer_id: str) -> Customer | None: ...
    async def erase_pii(self, business_id: str, customer_id: str) -> bool: ...


def _check_channel(channel: str) -> str:
    if channel not in CHANNELS:
        raise ValueError("unknown channel")
    return channel


def _erased_user_id(customer_id: str) -> str:
    return f"erased:{customer_id}"


# --------------------------------------------------------------------------- in memory


class InMemoryCustomerRepo:
    def __init__(self, clock: Clock = utcnow) -> None:
        self._clock = clock
        self._rows: dict[tuple[str, str], Customer] = {}

    def _find(self, bid: str, channel: str, cuid: str) -> Customer | None:
        for c in self._rows.values():
            if c.business_id == bid and c.channel == channel and c.channel_user_id == cuid:
                return c
        return None

    async def get_or_create(self, business_id: str, channel: str, channel_user_id: str, *,
                            phone_e164: str | None = None, name: str | None = None) -> Customer:
        bid = check_bid(business_id)
        _check_channel(channel)
        if not channel_user_id:
            raise ValueError("channel_user_id is required")
        found = self._find(bid, channel, channel_user_id)
        if found is not None:
            return found
        c = Customer(bid, new_id("C"), channel, channel_user_id, phone_e164, name, self._clock(),
                     None, False, False, None, None)
        self._rows[(bid, c.customer_id)] = c
        return c

    async def get(self, business_id: str, customer_id: str) -> Customer | None:
        return self._rows.get((check_bid(business_id), customer_id))

    async def find_by_channel_user(self, business_id: str, channel: str,
                                   channel_user_id: str) -> Customer | None:
        return self._find(check_bid(business_id), channel, channel_user_id)

    async def find_by_phone(self, business_id: str, phone_e164: str) -> list[Customer]:
        bid = check_bid(business_id)
        if not phone_e164:
            return []
        rows = [c for c in self._rows.values() if c.business_id == bid and c.phone_e164 == phone_e164]
        return sorted(rows, key=lambda c: (c.created_at, c.customer_id))

    def _replace(self, bid: str, customer_id: str, **changes: object) -> Customer | None:
        c = self._rows.get((bid, customer_id))
        if c is None:
            return None
        c = dataclasses.replace(c, **changes)  # type: ignore[arg-type]
        self._rows[(bid, customer_id)] = c
        return c

    async def touch_inbound(self, business_id: str, customer_id: str,
                            at: datetime | None = None) -> None:
        self._replace(check_bid(business_id), customer_id,
                      last_inbound_at=aware(at) if at else self._clock())

    async def set_consent(self, business_id: str, customer_id: str, *,
                          reminders: bool | None = None, marketing: bool | None = None) -> Customer | None:
        bid = check_bid(business_id)
        changes: dict[str, object] = {"consent_updated_at": self._clock()}
        if reminders is not None:
            changes["consent_reminders"] = reminders
        if marketing is not None:
            changes["consent_marketing"] = marketing
        return self._replace(bid, customer_id, **changes)

    async def opt_out(self, business_id: str, customer_id: str) -> Customer | None:
        now = self._clock()
        return self._replace(check_bid(business_id), customer_id, opted_out_at=now,
                             consent_reminders=False, consent_marketing=False, consent_updated_at=now)

    async def opt_in(self, business_id: str, customer_id: str) -> Customer | None:
        now = self._clock()
        return self._replace(check_bid(business_id), customer_id, opted_out_at=None,
                             consent_reminders=True, consent_updated_at=now)

    async def erase_pii(self, business_id: str, customer_id: str) -> bool:
        return self._replace(check_bid(business_id), customer_id, phone_e164=None, name=None,
                             channel_user_id=_erased_user_id(customer_id)) is not None


# --------------------------------------------------------------------------- postgres

_COLS = ("business_id, customer_id, channel, channel_user_id, phone_e164, name, created_at, "
         "last_inbound_at, consent_marketing, consent_reminders, consent_updated_at, opted_out_at")


def _row(r: object) -> Customer | None:
    return None if r is None else Customer(**dict(r))  # type: ignore[call-overload]


class PostgresCustomerRepo:
    def __init__(self, db: Database, clock: Clock = utcnow) -> None:
        self._db = db
        self._clock = clock

    async def get_or_create(self, business_id: str, channel: str, channel_user_id: str, *,
                            phone_e164: str | None = None, name: str | None = None) -> Customer:
        bid = check_bid(business_id)
        _check_channel(channel)
        if not channel_user_id:
            raise ValueError("channel_user_id is required")
        async with self._db.acquire() as conn:
            r = await conn.fetchrow(
                f"insert into customers (business_id, customer_id, channel, channel_user_id, phone_e164,"
                f" name, created_at) values ($1,$2,$3,$4,$5,$6,$7)"
                f" on conflict (business_id, channel, channel_user_id) do nothing returning {_COLS}",
                bid, new_id("C"), channel, channel_user_id, phone_e164, name, self._clock())
            if r is None:
                r = await conn.fetchrow(
                    f"select {_COLS} from customers where business_id=$1 and channel=$2"
                    f" and channel_user_id=$3", bid, channel, channel_user_id)
        return _row(r)  # type: ignore[return-value]

    async def get(self, business_id: str, customer_id: str) -> Customer | None:
        async with self._db.acquire() as conn:
            return _row(await conn.fetchrow(
                f"select {_COLS} from customers where business_id=$1 and customer_id=$2",
                check_bid(business_id), customer_id))

    async def find_by_channel_user(self, business_id: str, channel: str,
                                   channel_user_id: str) -> Customer | None:
        async with self._db.acquire() as conn:
            return _row(await conn.fetchrow(
                f"select {_COLS} from customers where business_id=$1 and channel=$2"
                f" and channel_user_id=$3", check_bid(business_id), channel, channel_user_id))

    async def find_by_phone(self, business_id: str, phone_e164: str) -> list[Customer]:
        bid = check_bid(business_id)
        if not phone_e164:
            return []
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"select {_COLS} from customers where business_id=$1 and phone_e164=$2"
                f" order by created_at, customer_id", bid, phone_e164)
        return [_row(r) for r in rows]  # type: ignore[misc]

    async def _update(self, sql_set: str, bid: str, customer_id: str, *args: object) -> Customer | None:
        async with self._db.acquire() as conn:
            return _row(await conn.fetchrow(
                f"update customers set {sql_set} where business_id=$1 and customer_id=$2"
                f" returning {_COLS}", bid, customer_id, *args))

    async def touch_inbound(self, business_id: str, customer_id: str,
                            at: datetime | None = None) -> None:
        await self._update("last_inbound_at=$3", check_bid(business_id), customer_id,
                           aware(at) if at else self._clock())

    async def set_consent(self, business_id: str, customer_id: str, *,
                          reminders: bool | None = None, marketing: bool | None = None) -> Customer | None:
        return await self._update(
            "consent_reminders=coalesce($3, consent_reminders),"
            " consent_marketing=coalesce($4, consent_marketing), consent_updated_at=$5",
            check_bid(business_id), customer_id, reminders, marketing, self._clock())

    async def opt_out(self, business_id: str, customer_id: str) -> Customer | None:
        return await self._update(
            "opted_out_at=$3, consent_reminders=false, consent_marketing=false, consent_updated_at=$3",
            check_bid(business_id), customer_id, self._clock())

    async def opt_in(self, business_id: str, customer_id: str) -> Customer | None:
        return await self._update(
            "opted_out_at=null, consent_reminders=true, consent_updated_at=$3",
            check_bid(business_id), customer_id, self._clock())

    async def erase_pii(self, business_id: str, customer_id: str) -> bool:
        return await self._update(
            "phone_e164=null, name=null, channel_user_id=$3",
            check_bid(business_id), customer_id, _erased_user_id(customer_id)) is not None
