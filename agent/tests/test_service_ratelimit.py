"""Sliding-window limiter, daily cap and the combined Limits object (no sleeping: fake clocks)."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from ijoms_agent.ratelimit import DailyCap, Limits, SlidingWindowLimiter


class Clock:
    def __init__(self) -> None:
        self.t = 5000.0

    def __call__(self) -> float:
        return self.t


def test_sliding_window_allows_then_refuses_with_retry_after() -> None:
    clock = Clock()
    lim = SlidingWindowLimiter(3, 60, clock)
    assert all(lim.hit("ip").allowed for _ in range(3))
    clock.t += 10
    d = lim.hit("ip")
    assert not d.allowed and d.retry_after_s == 50
    assert lim.hit("other").allowed  # keys are independent


def test_window_slides() -> None:
    clock = Clock()
    lim = SlidingWindowLimiter(2, 60, clock)
    lim.hit("k")
    clock.t += 30
    lim.hit("k")
    assert not lim.hit("k").allowed
    clock.t += 30.5  # first event left the window
    assert lim.hit("k").allowed
    assert not lim.hit("k").allowed


def test_refused_hits_are_not_recorded() -> None:
    clock = Clock()
    lim = SlidingWindowLimiter(1, 60, clock)
    lim.hit("k")
    for _ in range(50):
        clock.t += 1
        lim.hit("k")
    clock.t += 10  # 60s after the only recorded event
    assert lim.hit("k").allowed


def test_retry_after_is_at_least_one() -> None:
    clock = Clock()
    lim = SlidingWindowLimiter(1, 60, clock)
    lim.hit("k")
    clock.t += 59.99
    assert lim.hit("k").retry_after_s == 1


def test_idle_keys_are_pruned() -> None:
    clock = Clock()
    lim = SlidingWindowLimiter(5, 60, clock, prune_every=10)
    for i in range(9):
        lim.hit(f"ip{i}")
    clock.t += 61
    lim.hit("fresh")  # 10th call triggers pruning
    assert len(lim) == 1


def test_thread_safe_counts_exactly() -> None:
    lim = SlidingWindowLimiter(100, 60)
    allowed: list[bool] = []
    guard = threading.Lock()

    def worker() -> None:
        for _ in range(50):
            ok = lim.hit("shared").allowed
            with guard:
                allowed.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(allowed) == 100 and len(allowed) == 400


def test_daily_cap_and_utc_reset() -> None:
    now = [datetime(2026, 11, 26, 23, 59, 0, tzinfo=timezone.utc)]
    cap = DailyCap(5, lambda: now[0])
    assert not cap.exhausted()
    cap.add(3)
    cap.add(0)
    cap.add(-4)  # ignored
    assert cap.used == 3 and not cap.exhausted()
    cap.add(2)
    assert cap.exhausted()
    assert cap.seconds_until_reset() == 60
    now[0] += timedelta(minutes=2)  # new UTC day
    assert not cap.exhausted() and cap.used == 0


def test_zero_cap_means_closed() -> None:
    assert DailyCap(0).exhausted()


def test_limits_ip_checked_before_session() -> None:
    clock = Clock()
    lim = Limits(ip_per_min=2, session_per_min=10, daily_ai_call_cap=10, clock=clock)
    assert lim.check_chat("1.1.1.1", "demo", "s1").allowed
    assert lim.check_chat("1.1.1.1", "demo", "s2").allowed
    assert not lim.check_chat("1.1.1.1", "demo", "s3").allowed
    # session bucket is per (business, session)
    lim2 = Limits(ip_per_min=100, session_per_min=1, daily_ai_call_cap=10, clock=clock)
    assert lim2.check_chat("a", "demo", "s").allowed
    assert not lim2.check_chat("b", "demo", "s").allowed
    assert lim2.check_chat("b", "demo2", "s").allowed


@pytest.mark.parametrize("bad", [0, -1])
def test_limiter_rejects_bad_config(bad: int) -> None:
    with pytest.raises(ValueError):
        SlidingWindowLimiter(bad, 60)
