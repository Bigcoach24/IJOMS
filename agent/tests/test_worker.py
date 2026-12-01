"""The job runner: handlers, retries, dead jobs, timeouts, graceful shutdown, scheduler hooks, log
privacy, and two workers never running one job twice (InMemory and, when set up, Postgres)."""

from __future__ import annotations

import asyncio
import logging

import anyio
import pytest

from ijoms_agent import worker as worker_mod
from ijoms_agent.config import Settings
from ijoms_agent.repos import InMemoryJobRepo, Job
from ijoms_agent.worker import HandlerRegistry, PermanentJobError, Worker, load_plugins
from tests.conftest_pg import *  # noqa: F403
from tests.conftest_pg import Backend, FakeClock

pytestmark = pytest.mark.anyio

A, B = "biz-a", "biz-b"
SECRET_TEXT = "my phone is 08031234567 and I live at 5 Allen Avenue"


def make_worker(jobs, **kw) -> Worker:  # type: ignore[no-untyped-def]
    kw.setdefault("poll_interval_s", 0.01)
    kw.setdefault("job_timeout_s", 1.0)
    kw.setdefault("lease_s", 5.0)
    return Worker(jobs, kw.pop("registry", None) or HandlerRegistry(), **kw)


async def test_success_completes_the_job(backend: Backend) -> None:
    jobs = backend.repos.jobs
    seen: list[tuple[str, dict]] = []  # type: ignore[type-arg]
    w = make_worker(jobs)

    @w.registry.handler("inbound_message")
    async def handle(job: Job) -> None:
        seen.append((job.business_id, job.payload))

    jid = (await jobs.enqueue(A, "inbound_message", {"text": "hi"})).job_id
    assert await w.run_once() == 1
    assert seen == [(A, {"text": "hi"})]
    assert (await jobs.get(A, jid)).status == "done"  # type: ignore[union-attr]
    assert w.stats["done"] == 1


async def test_failure_retries_with_backoff_then_dead(backend: Backend) -> None:
    jobs, clock = backend.repos.jobs, backend.clock  # SETTINGS: 3 attempts, 10 s base
    calls = 0
    w = make_worker(jobs)

    @w.registry.handler("send_reminder")
    async def boom(job: Job) -> None:
        nonlocal calls
        calls += 1
        raise ConnectionError(SECRET_TEXT)

    jid = (await jobs.enqueue(A, "send_reminder", {"text": SECRET_TEXT})).job_id
    await w.run_once()
    job = await jobs.get(A, jid)
    assert job.status == "queued" and job.last_error == "ConnectionError"  # type: ignore[union-attr]
    assert (job.run_at - clock.now).total_seconds() == 10  # type: ignore[union-attr]
    assert await w.run_once() == 0  # backing off
    clock.advance(seconds=10)
    await w.run_once()
    clock.advance(seconds=20)
    await w.run_once()
    clock.advance(days=1)
    assert await w.run_once() == 0
    assert calls == 3 and (await jobs.get(A, jid)).status == "dead"  # type: ignore[union-attr]
    assert w.stats == {"done": 0, "retried": 2, "dead": 1, "lost": 0}


async def test_unknown_kind_and_permanent_error_go_dead_at_once(backend: Backend) -> None:
    jobs = backend.repos.jobs
    w = make_worker(jobs)

    @w.registry.handler("payment_confirmation")
    async def bad(job: Job) -> None:
        raise PermanentJobError("business not live")

    j1 = (await jobs.enqueue(A, "send_followup", {})).job_id  # no handler registered
    j2 = (await jobs.enqueue(A, "payment_confirmation", {})).job_id
    await w.run_once()
    one, two = await jobs.get(A, j1), await jobs.get(A, j2)
    assert one.status == "dead" and one.last_error == "no_handler" and one.attempts == 1  # type: ignore[union-attr]
    assert two.status == "dead" and two.last_error == "PermanentJobError"  # type: ignore[union-attr]


async def test_timeout_fails_the_job(backend: Backend) -> None:
    jobs = backend.repos.jobs
    w = make_worker(jobs, job_timeout_s=0.05)

    @w.registry.handler("inbound_message")
    async def slow(job: Job) -> None:
        await asyncio.sleep(5)

    jid = (await jobs.enqueue(A, "inbound_message", {})).job_id
    with anyio.fail_after(2):
        await w.run_once()
    job = await jobs.get(A, jid)
    assert job.status == "queued" and job.last_error == "timeout"  # type: ignore[union-attr]


async def test_two_workers_never_run_a_job_twice(backend: Backend) -> None:
    jobs = backend.repos.jobs
    runs: dict[int, int] = {}

    def build(name: str) -> Worker:
        w = make_worker(jobs, worker_id=name, concurrency=3)

        @w.registry.handler("inbound_message")
        async def h(job: Job) -> None:
            runs[job.id] = runs.get(job.id, 0) + 1
            await asyncio.sleep(0.001)
        return w

    for i in range(30):
        await jobs.enqueue(A if i % 2 else B, "inbound_message", {"i": i})
    w1, w2 = build("w1"), build("w2")

    async def drain(w: Worker) -> None:
        while await w.run_once():
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(drain, w1)
        tg.start_soon(drain, w2)
    assert sorted(runs) == list(range(1, 31)) and set(runs.values()) == {1}
    assert w1.stats["done"] + w2.stats["done"] == 30


async def test_graceful_shutdown_finishes_in_flight_jobs() -> None:
    jobs = InMemoryJobRepo()
    w = make_worker(jobs, job_timeout_s=2.0)
    started, finished = asyncio.Event(), []

    @w.registry.handler("inbound_message")
    async def slow(job: Job) -> None:
        started.set()
        await asyncio.sleep(0.2)
        finished.append(job.id)

    jid = (await jobs.enqueue(A, "inbound_message", {})).job_id
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(w.run)
            await started.wait()
            w.request_stop()  # SIGTERM arrives mid-job
    assert finished == [jid] and (await jobs.get(A, jid)).status == "done"  # type: ignore[union-attr]
    await jobs.enqueue(A, "inbound_message", {})  # nothing is claimed after stop
    assert w.stopping


async def test_scheduler_hooks_run_and_a_failing_hook_is_contained(caplog: pytest.LogCaptureFixture) -> None:
    w = make_worker(InMemoryJobRepo(), scheduler_interval_s=0.02)
    ticks: list[int] = []

    async def bad_hook() -> None:
        raise RuntimeError(SECRET_TEXT)

    async def good_hook() -> None:
        ticks.append(1)
        if len(ticks) >= 3:
            w.request_stop()

    w.add_scheduler(bad_hook)
    w.add_scheduler(good_hook)
    with caplog.at_level(logging.INFO), anyio.fail_after(5):
        await w.run()
    assert len(ticks) >= 3
    assert "scheduler_failed" in caplog.text and SECRET_TEXT not in caplog.text


async def test_logs_never_contain_payload_or_error_text(caplog: pytest.LogCaptureFixture) -> None:
    from ijoms_agent.logging_setup import JsonFormatter

    jobs = InMemoryJobRepo(FakeClock())
    w = make_worker(jobs)

    @w.registry.handler("inbound_message")
    async def fails(job: Job) -> None:
        raise ValueError(job.payload["text"])

    @w.registry.handler("send_reminder")
    async def ok(job: Job) -> None:
        return None

    await jobs.enqueue(A, "inbound_message", {"text": SECRET_TEXT})
    await jobs.enqueue(A, "send_reminder", {"text": SECRET_TEXT})
    with caplog.at_level(logging.DEBUG):
        await w.run_once()
    rendered = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    assert "job_retried" in rendered and "job_done" in rendered
    assert SECRET_TEXT not in rendered and "08031234567" not in rendered
    stored = (await jobs.list(A))[0]
    assert stored.last_error == "ValueError"


async def test_registry_rejects_unknown_and_duplicate_kinds() -> None:
    reg = HandlerRegistry()

    async def h(job: Job) -> None:
        return None

    reg.register("send_followup", h)
    with pytest.raises(ValueError):
        reg.register("send_followup", h)
    with pytest.raises(ValueError):
        reg.register("make_coffee", h)
    assert reg.kinds() == ("send_followup",)
    with pytest.raises(ValueError):
        Worker(InMemoryJobRepo(), job_timeout_s=60, lease_s=30)  # lease must outlive the timeout


async def test_plugins_missing_modules_are_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    w = make_worker(InMemoryJobRepo())
    mod = types.ModuleType("fake_ijoms_plugin")

    def register(worker: Worker) -> None:
        async def hook() -> None:
            return None
        worker.add_scheduler(hook)

    mod.register = register  # type: ignore[attr-defined]
    mod.__spec__ = types.SimpleNamespace(name="fake_ijoms_plugin")  # type: ignore[assignment]
    monkeypatch.setitem(sys.modules, "fake_ijoms_plugin", mod)
    loaded = load_plugins(w, ("ijoms_agent.no_such_pkg.jobs", "no_such_top_level", "fake_ijoms_plugin"))
    assert loaded == ["fake_ijoms_plugin"] and len(w._schedulers) == 1
    load_plugins(w)  # the default plugin list (packages not written yet) must not crash


async def test_entry_point_idles_on_memory_and_refuses_bad_postgres_config() -> None:
    stop = asyncio.Event()
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            async def run() -> None:
                assert await worker_mod.amain(Settings(store="memory"), idle_stop=stop) == 0
            tg.start_soon(run)
            await asyncio.sleep(0.05)
            stop.set()
    assert await worker_mod.amain(Settings(store="postgres", database_url="")) == 2
    assert await worker_mod.amain(Settings(store="mysql", database_url="x")) == 2


def test_worker_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from ijoms_agent.config import load_settings

    monkeypatch.setenv("WORKER_POLL_INTERVAL_S", "0.5")
    monkeypatch.setenv("WORKER_CONCURRENCY", "8")
    monkeypatch.setenv("WORKER_JOB_TIMEOUT_S", "45")
    monkeypatch.setenv("WORKER_LEASE_S", "90")
    monkeypatch.setenv("WORKER_MAX_ATTEMPTS", "7")
    monkeypatch.setenv("WORKER_BACKOFF_BASE_S", "bad")  # invalid -> default
    s = load_settings()
    assert (s.worker_poll_interval_s, s.worker_concurrency, s.worker_job_timeout_s, s.worker_lease_s,
            s.worker_max_attempts, s.worker_backoff_base_s) == (0.5, 8, 45.0, 90.0, 7, 30.0)
    w = Worker.from_settings(s, __import__("ijoms_agent.repos", fromlist=["x"]).memory_repos(s))
    assert w.concurrency == 8 and w.lease_s == 90.0
