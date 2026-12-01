"""Session storage: conversation memory and the order draft, keyed by (business_id, session_id).

The key is ALWAYS the pair, never the session id alone, so two businesses can never read each
other's sessions even when a client reuses an id.

``InMemorySessionStore`` is the Phase 1 store (STORE=memory): one process, lost on restart, bounded
by a TTL and a maximum number of sessions, so the web app must then run exactly ONE machine (see
fly.toml). ``repos.sessions.PostgresSessionStore`` (STORE=postgres) keeps sessions in Postgres and
locks them across machines; ``repos.session_store_from_settings`` picks one.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Protocol

from .models import SessionState

Key = tuple[str, str]


class SessionStore(Protocol):
    async def get(self, business_id: str, session_id: str) -> SessionState | None: ...
    async def save(self, state: SessionState) -> None: ...
    async def delete(self, business_id: str, session_id: str) -> None: ...

    def lock(self, business_id: str, session_id: str) -> AbstractAsyncContextManager[None]:
        """Serialises the turns of ONE session (an addition to architecture section 6)."""
        ...


class _SessionLocks:
    """One asyncio.Lock per key, created on demand and dropped when nobody holds or waits on it."""

    def __init__(self) -> None:
        self._locks: dict[Key, list] = {}  # key -> [lock, users]

    @asynccontextmanager
    async def hold(self, key: Key) -> AsyncIterator[None]:
        entry = self._locks.get(key)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._locks[key] = entry
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._locks.get(key) is entry:
                del self._locks[key]

    def __len__(self) -> int:
        return len(self._locks)


class InMemorySessionStore:
    """Process-local store with a sliding TTL (since last save/read) and LRU eviction.

    ``get`` and ``save`` copy the state, so a caller mutating its object never changes the stored
    one until it saves. Use ``lock()`` around a whole turn (get -> engine -> save).
    """

    def __init__(
        self,
        ttl_s: int = 7200,
        max_sessions: int = 5000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_s <= 0 or max_sessions <= 0:
            raise ValueError("ttl_s and max_sessions must be positive")
        self._ttl = ttl_s
        self._max = max_sessions
        self._clock = clock
        self._data: OrderedDict[Key, tuple[SessionState, float]] = OrderedDict()
        self._locks = _SessionLocks()
        self._customers: dict[Key, str] = {}  # (business, session) -> customer (channel sessions)

    # ---- protocol
    async def get(self, business_id: str, session_id: str) -> SessionState | None:
        key = (business_id, session_id)
        item = self._data.get(key)
        if item is None:
            return None
        state, touched = item
        now = self._clock()
        if now - touched > self._ttl:
            del self._data[key]
            return None
        self._data[key] = (state, now)
        self._data.move_to_end(key)
        return state.model_copy(deep=True)

    async def save(self, state: SessionState) -> None:
        key = (state.business_id, state.session_id)
        now = self._clock()
        if key not in self._data and len(self._data) >= self._max:
            self._purge_expired(now)
            while len(self._data) >= self._max:
                self._data.popitem(last=False)  # least recently used
        self._data[key] = (state.model_copy(deep=True), now)
        self._data.move_to_end(key)

    async def delete(self, business_id: str, session_id: str) -> None:
        self._data.pop((business_id, session_id), None)
        self._customers.pop((business_id, session_id), None)

    async def link_customer(self, business_id: str, session_id: str, customer_id: str,
                            channel: str) -> None:
        """Ties a channel session to a customer (as PostgresSessionStore does)."""
        self._customers[(business_id, session_id)] = customer_id

    async def delete_for_customer(self, business_id: str, customer_id: str) -> int:
        """Delete every session linked to this customer (NDPA erasure). Returns how many."""
        keys = [k for k, c in self._customers.items() if k[0] == business_id and c == customer_id]
        for k in keys:
            self._data.pop(k, None)
            self._customers.pop(k, None)
        return len(keys)

    def lock(self, business_id: str, session_id: str) -> AbstractAsyncContextManager[None]:
        return self._locks.hold((business_id, session_id))

    # ---- housekeeping
    def _purge_expired(self, now: float) -> int:
        dead = [k for k, (_, t) in self._data.items() if now - t > self._ttl]
        for k in dead:
            del self._data[k]
        return len(dead)

    def purge_expired(self) -> int:
        return self._purge_expired(self._clock())

    def __len__(self) -> int:
        return len(self._data)
