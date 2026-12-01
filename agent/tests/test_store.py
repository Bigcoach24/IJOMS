"""InMemorySessionStore: keying, copies, TTL, LRU bound, per-session locks."""

from __future__ import annotations

import anyio
import pytest

from ijoms_agent.models import SessionState
from ijoms_agent.store import InMemorySessionStore

SID = "session_abcdefghij01"
SID2 = "session_abcdefghij02"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def st(bid: str = "demo", sid: str = SID, turns: int = 0) -> SessionState:
    return SessionState(business_id=bid, session_id=sid, turn_count=turns)


@pytest.mark.anyio
async def test_save_get_delete() -> None:
    s = InMemorySessionStore()
    assert await s.get("demo", SID) is None
    await s.save(st(turns=3))
    got = await s.get("demo", SID)
    assert got is not None and got.turn_count == 3
    await s.delete("demo", SID)
    assert await s.get("demo", SID) is None
    await s.delete("demo", SID)  # deleting twice is fine


@pytest.mark.anyio
async def test_keyed_by_business_and_session() -> None:
    s = InMemorySessionStore()
    await s.save(st("demo", SID, turns=1))
    await s.save(st("demo2", SID, turns=7))
    a, b = await s.get("demo", SID), await s.get("demo2", SID)
    assert a and b and a.turn_count == 1 and b.turn_count == 7
    assert await s.get("other", SID) is None
    await s.delete("demo2", SID)
    assert await s.get("demo", SID) is not None


@pytest.mark.anyio
async def test_returns_copies() -> None:
    s = InMemorySessionStore()
    original = st()
    await s.save(original)
    original.turn_count = 99  # mutate after save
    got = await s.get("demo", SID)
    assert got is not None and got.turn_count == 0
    got.add_turn("user", "hello")
    again = await s.get("demo", SID)
    assert again is not None and again.turns == []


@pytest.mark.anyio
async def test_ttl_is_sliding() -> None:
    clock = Clock()
    s = InMemorySessionStore(ttl_s=100, clock=clock)
    await s.save(st())
    clock.t += 90
    assert await s.get("demo", SID) is not None  # read refreshes
    clock.t += 90
    assert await s.get("demo", SID) is not None
    clock.t += 101
    assert await s.get("demo", SID) is None
    assert len(s) == 0


@pytest.mark.anyio
async def test_max_sessions_evicts_expired_then_lru() -> None:
    clock = Clock()
    s = InMemorySessionStore(ttl_s=100, max_sessions=2, clock=clock)
    await s.save(st(sid=SID))
    clock.t += 1
    await s.save(st(sid=SID2))
    clock.t += 1
    await s.get("demo", SID)  # SID is now most recently used
    await s.save(st(sid="session_abcdefghij03"))
    assert len(s) == 2
    assert await s.get("demo", SID2) is None  # LRU evicted
    assert await s.get("demo", SID) is not None


@pytest.mark.anyio
async def test_lock_serialises_one_session_only() -> None:
    s = InMemorySessionStore()
    events: list[str] = []

    async def worker(sid: str, tag: str) -> None:
        async with s.lock("demo", sid):
            events.append(f"{tag}-in")
            await anyio.sleep(0.02)
            events.append(f"{tag}-out")

    async with anyio.create_task_group() as tg:
        tg.start_soon(worker, SID, "a")
        tg.start_soon(worker, SID, "b")
    # same session: never interleaved
    assert events in (["a-in", "a-out", "b-in", "b-out"], ["b-in", "b-out", "a-in", "a-out"])

    events.clear()
    async with anyio.create_task_group() as tg:
        tg.start_soon(worker, SID, "a")
        tg.start_soon(worker, SID2, "b")
    assert events[:2] == ["a-in", "b-in"]  # different sessions run in parallel
    assert len(s._locks) == 0  # locks are released and dropped


def test_old_supabase_stub_is_gone() -> None:
    import ijoms_agent.store as store_mod
    from ijoms_agent.repos import PostgresSessionStore, session_store_from_settings  # noqa: F401

    assert not hasattr(store_mod, "SupabaseSessionStore")


def test_rejects_bad_limits() -> None:
    with pytest.raises(ValueError):
        InMemorySessionStore(ttl_s=0)
