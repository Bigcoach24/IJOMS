"""In-memory abuse and cost limits: sliding-window rate limits and the daily global AI-call cap.

All state lives in this process (one Fly machine in Phase 1). Every class is thread-safe and takes
an injectable clock so tests never sleep.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Protocol


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after_s: int = 0  # whole seconds, >= 1 when refused (value for the Retry-After header)


class SlidingWindowLimiter:
    """At most ``limit`` events per ``window_s`` seconds per key (true sliding window log).

    A refused attempt is not recorded, so a client that waits ``retry_after_s`` gets through.
    Keys whose window is empty are pruned so memory stays bounded by active clients.
    """

    def __init__(
        self,
        limit: int,
        window_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        prune_every: int = 1000,
    ) -> None:
        if limit <= 0 or window_s <= 0:
            raise ValueError("limit and window_s must be positive")
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._calls = 0
        self._prune_every = prune_every

    def hit(self, key: str) -> Decision:
        now = self._clock()
        with self._lock:
            self._calls += 1
            if self._calls % self._prune_every == 0:
                self._prune(now)
            q = self._events.get(key)
            if q is None:
                q = self._events[key] = deque()
            cutoff = now - self.window_s
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.limit:
                wait = q[0] + self.window_s - now
                return Decision(False, max(1, math.ceil(wait)))
            q.append(now)
            return Decision(True)

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        for k in [k for k, q in self._events.items() if not q or q[-1] <= cutoff]:
            del self._events[k]

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


class DailyCap:
    """Global count of AI (model) calls per UTC day. ``exhausted()`` is checked before a turn,
    ``add()`` records the turn's real ``llm_calls`` after it. One turn may overshoot the cap by
    at most ``MAX_LLM_CALLS`` because the cost of a turn is only known afterwards.
    """

    def __init__(
        self, cap: int, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    ) -> None:
        self.cap = cap
        self._now = now
        self._day: date = now().date()
        self._used = 0
        self._lock = threading.Lock()

    def _roll(self) -> None:
        today = self._now().date()
        if today != self._day:
            self._day = today
            self._used = 0

    def exhausted(self) -> bool:
        with self._lock:
            self._roll()
            return self.cap <= 0 or self._used >= self.cap

    def add(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            self._roll()
            self._used += n

    @property
    def used(self) -> int:
        with self._lock:
            self._roll()
            return self._used

    def seconds_until_reset(self) -> int:
        now = self._now()
        midnight = datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp() + 86400
        return max(1, math.ceil(midnight - now.timestamp()))


class BusinessLimits(Protocol):
    """What ``channels_config.effective_limits`` returns (``EffectiveLimits``)."""

    daily_ai_call_cap: int
    rate_limit_per_min: int


class Limits:
    """Everything the service needs, built from Settings.

    Global: per-IP and per-session chat windows and the daily AI-call cap for the whole process.
    Per business (when ``business_limits`` is given, e.g. ``channels_config.effective_limits``):
    a per-minute window over ALL of that business's turns and its own daily AI-call cap, so one
    busy vendor cannot starve the others. A business's limits are resolved once, on first use
    (channels.json changes need a restart, like a mode change).
    """

    def __init__(
        self,
        ip_per_min: int,
        session_per_min: int,
        daily_ai_call_cap: int,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        business_limits: Callable[[str], BusinessLimits] | None = None,
    ) -> None:
        self._clock = clock
        self._now = now
        self._business_limits = business_limits
        self._per_business: dict[str, tuple[SlidingWindowLimiter, DailyCap]] = {}
        self._biz_lock = threading.Lock()
        self.chat_ip = SlidingWindowLimiter(ip_per_min, 60.0, clock)
        self.chat_session = SlidingWindowLimiter(session_per_min, 60.0, clock)
        # Cheap endpoints (public profile, reset) get their own, looser per-IP bucket so a page
        # reload never eats into the chat allowance.
        self.light_ip = SlidingWindowLimiter(max(ip_per_min * 3, 30), 60.0, clock)
        self.daily = DailyCap(daily_ai_call_cap, now)

    def check_chat(self, ip: str, business_id: str, session_id: str) -> Decision:
        d = self.chat_ip.hit(ip)
        if not d.allowed:
            return d
        return self.chat_session.hit(f"{business_id}:{session_id}")

    def check_light(self, ip: str) -> Decision:
        return self.light_ip.hit(ip)

    # ---- per business
    def _business(self, business_id: str) -> tuple[SlidingWindowLimiter, DailyCap] | None:
        if self._business_limits is None:
            return None
        with self._biz_lock:
            entry = self._per_business.get(business_id)
            if entry is None:
                lim = self._business_limits(business_id)
                entry = (SlidingWindowLimiter(lim.rate_limit_per_min, 60.0, self._clock),
                         DailyCap(lim.daily_ai_call_cap, self._now))
                self._per_business[business_id] = entry
            return entry

    def check_business(self, business_id: str) -> Decision:
        """One turn of ``business_id`` against its per-minute limit (always allowed when no
        per-business limits are configured)."""
        entry = self._business(business_id)
        return Decision(True) if entry is None else entry[0].hit(business_id)

    def daily_for(self, business_id: str) -> DailyCap | None:
        """The business's own daily AI-call cap, or None when not configured."""
        entry = self._business(business_id)
        return None if entry is None else entry[1]

    def cap_reached(self, business_id: str) -> DailyCap | None:
        """The cap that is exhausted (the global one first), or None when the turn may run."""
        if self.daily.exhausted():
            return self.daily
        own = self.daily_for(business_id)
        return own if own is not None and own.exhausted() else None

    def add_ai_calls(self, business_id: str, n: int) -> None:
        """Count a turn's model calls against the global and the business's cap."""
        self.daily.add(n)
        own = self.daily_for(business_id)
        if own is not None:
            own.add(n)
