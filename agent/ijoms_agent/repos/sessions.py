"""Session storage in Postgres (table ``sessions``), implementing ``store.SessionStore``.

The in-memory implementation stays ``store.InMemorySessionStore`` (re-exported here).

``lock()`` serialises the turns of one session ACROSS machines: a process-local asyncio lock first
(so waiters in one process do not each hold a pool connection), then a Postgres session-level
advisory lock on a hash of (business_id, session_id), held on one pooled connection for the whole
turn and released in ``finally`` (or by Postgres if that connection dies).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta

from ..db import Database
from ..models import SessionState
from ..store import InMemorySessionStore, SessionStore, _SessionLocks
from .base import Clock, check_bid, utcnow

__all__ = ["InMemorySessionStore", "PostgresSessionStore", "SessionStore"]

_LOCK_SQL = "select pg_advisory_lock(hashtextextended($1, 0))"
_UNLOCK_SQL = "select pg_advisory_unlock(hashtextextended($1, 0))"


def _lock_key(business_id: str, session_id: str) -> str:
    return f"session:{business_id}:{session_id}"


class PostgresSessionStore:
    """Sliding TTL like the in-memory store: every save and every successful get extends
    ``expires_at`` to now + ttl. Expired rows read as absent and are removed by ``purge_expired``."""

    def __init__(self, db: Database, ttl_s: int = 7200, clock: Clock = utcnow,
                 channel: str = "web") -> None:
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        self._db = db
        self._ttl = timedelta(seconds=ttl_s)
        self._clock = clock
        self._channel = channel
        self._local = _SessionLocks()

    @property
    def database(self) -> Database:
        """The ``Database`` (pool) this store uses: the public way for other code in the same
        process (the WhatsApp webhook's repos, the reminders runtime) to share the pool."""
        return self._db

    async def get(self, business_id: str, session_id: str) -> SessionState | None:
        bid = check_bid(business_id)
        now = self._clock()
        async with self._db.acquire() as conn:
            r = await conn.fetchrow(
                "update sessions set expires_at=$3 where business_id=$1 and session_id=$2"
                " and expires_at > $4 returning state",
                bid, session_id, now + self._ttl, now)
        if r is None:
            return None
        return SessionState.model_validate(r["state"])

    async def save(self, state: SessionState) -> None:
        bid = check_bid(state.business_id)
        now = self._clock()
        async with self._db.acquire() as conn:
            await conn.execute(
                "insert into sessions (business_id, session_id, channel, state, updated_at, expires_at)"
                " values ($1,$2,$3,$4,$5,$6) on conflict (business_id, session_id) do update set"
                " state=excluded.state, updated_at=excluded.updated_at, expires_at=excluded.expires_at",
                bid, state.session_id, self._channel, state.model_dump(mode="json"), now, now + self._ttl)

    async def delete(self, business_id: str, session_id: str) -> None:
        async with self._db.acquire() as conn:
            await conn.execute("delete from sessions where business_id=$1 and session_id=$2",
                               check_bid(business_id), session_id)

    async def link_customer(self, business_id: str, session_id: str, customer_id: str,
                            channel: str) -> None:
        """Ties a (channel) session to a customer row; the session must have been saved first."""
        async with self._db.acquire() as conn:
            await conn.execute(
                "update sessions set customer_id=$3, channel=$4 where business_id=$1 and session_id=$2",
                check_bid(business_id), session_id, customer_id, channel)

    async def delete_for_customer(self, business_id: str, customer_id: str) -> int:
        """Delete every session linked to this customer (NDPA erasure: sessions hold the chat)."""
        async with self._db.acquire() as conn:
            res = await conn.execute("delete from sessions where business_id=$1 and customer_id=$2",
                                     check_bid(business_id), customer_id)
        return int(res.split()[-1])

    def lock(self, business_id: str, session_id: str) -> AbstractAsyncContextManager[None]:
        return self._hold(check_bid(business_id), session_id)

    @asynccontextmanager
    async def _hold(self, bid: str, session_id: str) -> AsyncIterator[None]:
        key = _lock_key(bid, session_id)
        async with self._local.hold((bid, session_id)), self._db.acquire() as conn:
            await conn.execute(_LOCK_SQL, key)
            try:
                yield
            finally:
                # The pool's reset on release also runs pg_advisory_unlock_all(); if even the
                # explicit unlock fails, drop the connection so Postgres frees the lock.
                try:
                    await conn.execute(_UNLOCK_SQL, key)
                except BaseException:
                    conn.terminate()
                    raise

    async def purge_expired(self) -> int:
        async with self._db.acquire() as conn:
            status = await conn.execute("delete from sessions where expires_at <= $1", self._clock())
        return int(status.split()[-1])

