"""Job runner and scheduler loop: the ``worker`` process group (same image as ``web``).

    python -m ijoms_agent.worker          # needs STORE=postgres and DATABASE_URL (idles on memory)

Loop: claim up to WORKER_CONCURRENCY due jobs (FOR UPDATE SKIP LOCKED, lease WORKER_LEASE_S), run each
with its handler under a WORKER_JOB_TIMEOUT_S timeout, then ``complete`` it or ``fail`` it (retry
with exponential backoff, ``dead`` after max_attempts). Sleep WORKER_POLL_INTERVAL_S when idle.
Every WORKER_SCHEDULER_INTERVAL_S the scheduler hooks run (the reminders package plugs in there).

Graceful shutdown (SIGTERM from Fly, Ctrl+C locally): stop claiming, let in-flight jobs finish (each
bounded by its timeout), close the pool. A job cut off by a crash is re-claimed after its lease.

Logs: job id, kind, business id, attempt, outcome, exception TYPE. Never the payload or any text.

Housekeeping (``Worker.from_settings``): a built-in scheduler hook reduces the payloads of done and
dead jobs older than JOB_PAYLOAD_RETENTION_DAYS (default 7; 0 turns it off) to ids only.

Plugging in (channels, reminders): a module listed in ``PLUGIN_MODULES`` that exists is imported and
its ``register(worker)`` is called; it can ``worker.registry.register(kind, handler)`` and
``worker.add_scheduler(hook)``, and use ``worker.repos``.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import logging
import os
import signal
import socket
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from .config import Settings, load_settings
from .logging_setup import get_logger, log_event, setup_logging
from .repos import ALL_BUSINESSES, JOB_KINDS, Job, JobRepo, Repos

logger = get_logger("ijoms_agent.worker")

JobHandler = Callable[[Job], Awaitable[None]]
SchedulerHook = Callable[[], Awaitable[None]]

# Optional plugin modules; missing ones are skipped. Each defines ``register(worker: Worker)``.
# Each is gated by its package's setting (plugins.FEATURE_PACKAGES): ENABLE_WHATSAPP for channels,
# ENABLE_PAYSTACK for payments, ENABLE_REMINDERS for reminders. All off by default.
PLUGIN_MODULES: tuple[str, ...] = ("ijoms_agent.channels.jobs", "ijoms_agent.payments.jobs",
                                   "ijoms_agent.reminders")


class PermanentJobError(Exception):
    """Raise from a handler when retrying cannot help (bad payload, business not live...):
    the job goes straight to ``dead``."""


class HandlerRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, JobHandler] = {}

    def register(self, kind: str, handler: JobHandler) -> None:
        if kind not in JOB_KINDS:
            raise ValueError(f"unknown job kind: {kind}")
        if kind in self._handlers:
            raise ValueError(f"a handler for {kind} is already registered")
        self._handlers[kind] = handler

    def handler(self, kind: str) -> Callable[[JobHandler], JobHandler]:
        """Decorator form of ``register``."""
        def deco(fn: JobHandler) -> JobHandler:
            self.register(kind, fn)
            return fn
        return deco

    def get(self, kind: str) -> JobHandler | None:
        return self._handlers.get(kind)

    def kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))


class Worker:
    def __init__(
        self,
        jobs: JobRepo,
        registry: HandlerRegistry | None = None,
        *,
        repos: Repos | None = None,
        worker_id: str | None = None,
        poll_interval_s: float = 1.0,
        concurrency: int = 4,
        job_timeout_s: float = 60.0,
        lease_s: float = 120.0,
        scheduler_interval_s: float = 60.0,
        payload_retention_days: float = 0.0,
        clock: Callable[[], Any] | None = None,
    ) -> None:
        if lease_s <= job_timeout_s:
            raise ValueError("WORKER_LEASE_S must be greater than WORKER_JOB_TIMEOUT_S")
        self.jobs = jobs
        self.repos = repos
        self.registry = registry or HandlerRegistry()
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self.poll_interval_s = max(0.01, poll_interval_s)
        self.concurrency = max(1, concurrency)
        self.job_timeout_s = job_timeout_s
        self.lease_s = lease_s
        self.scheduler_interval_s = scheduler_interval_s
        self._schedulers: list[SchedulerHook] = []
        self.payload_retention_days = max(0.0, payload_retention_days)
        self._clock = clock
        if self.payload_retention_days > 0:
            self._schedulers.append(self.housekeeping)
        self._stop = asyncio.Event()
        self.stats = {"done": 0, "retried": 0, "dead": 0, "lost": 0}

    @classmethod
    def from_settings(cls, settings: Settings, repos: Repos,
                      registry: HandlerRegistry | None = None) -> Worker:
        return cls(repos.jobs, registry, repos=repos,
                   poll_interval_s=settings.worker_poll_interval_s,
                   concurrency=settings.worker_concurrency,
                   job_timeout_s=settings.worker_job_timeout_s,
                   lease_s=settings.worker_lease_s,
                   scheduler_interval_s=settings.worker_scheduler_interval_s,
                   payload_retention_days=settings.job_payload_retention_days)

    async def housekeeping(self) -> int:
        """Reduce done/dead job payloads older than the retention to ids. Returns jobs changed."""
        from datetime import UTC, datetime, timedelta  # noqa: PLC0415

        clock = self._clock or getattr(self.jobs, "clock", None) or (lambda: datetime.now(UTC))
        cutoff = clock() - timedelta(days=self.payload_retention_days)
        n = await self.jobs.redact_finished_before(ALL_BUSINESSES, cutoff)
        if n:
            log_event(logger, "job_payloads_redacted", count=n)
        return n

    # ---- plugging in
    def add_scheduler(self, hook: SchedulerHook) -> None:
        self._schedulers.append(hook)

    # ---- control
    def request_stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    # ---- one job
    async def _run_job(self, job: Job) -> str:
        fields: dict[str, Any] = {"job_id": job.id, "kind": job.kind, "business_id": job.business_id,
                                  "attempt": job.attempts}
        handler = self.registry.get(job.kind)
        error: str | None
        retry = True
        if handler is None:
            error, retry = "no_handler", False
        else:
            try:
                await asyncio.wait_for(handler(job), timeout=self.job_timeout_s)
            except TimeoutError:
                error = "timeout"
            except PermanentJobError as exc:
                error, retry = type(exc).__name__, False
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001  (any handler failure is a job failure)
                error = type(exc).__name__
            else:
                ok = await self.jobs.complete(job.business_id, job.id, job.claim_token or "")
                outcome = "done" if ok else "lost"  # lost: lease expired and someone re-claimed it
                self.stats[outcome] += 1
                log_event(logger, "job_" + outcome, **fields)
                return outcome
        status = await self.jobs.fail(job.business_id, job.id, job.claim_token or "", error, retry=retry)
        outcome = {"queued": "retried", "dead": "dead"}.get(status or "", "lost")
        self.stats[outcome] += 1
        log_event(logger, "job_" + outcome, logging.WARNING, error=error, **fields)
        return outcome

    async def run_once(self) -> int:
        """Claim and run one batch. Returns how many jobs were claimed."""
        batch = await self.jobs.claim(ALL_BUSINESSES, self.worker_id, limit=self.concurrency,
                                      lease_s=self.lease_s)
        if batch:
            await asyncio.gather(*(self._run_job(j) for j in batch))
        return len(batch)

    async def run_schedulers(self) -> None:
        for hook in self._schedulers:
            try:
                await asyncio.wait_for(hook(), timeout=max(self.scheduler_interval_s, 1.0))
            except Exception as exc:  # noqa: BLE001  (one bad hook must not stop the worker)
                log_event(logger, "scheduler_failed", logging.WARNING,
                          hook=getattr(hook, "__name__", "hook"), error=type(exc).__name__)

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)

    async def _job_loop(self) -> None:
        while not self._stop.is_set():
            try:
                claimed = await self.run_once()
            except Exception as exc:  # noqa: BLE001  (DB blip: back off and try again)
                log_event(logger, "worker_poll_failed", logging.WARNING, error=type(exc).__name__)
                claimed = 0
                await self._sleep(min(30.0, self.poll_interval_s * 5))
            if claimed < self.concurrency:  # queue drained: wait; a full batch polls again at once
                await self._sleep(self.poll_interval_s)

    async def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            await self.run_schedulers()
            await self._sleep(self.scheduler_interval_s)

    async def run(self) -> None:
        """Run until ``request_stop()``. In-flight jobs always finish before this returns."""
        log_event(logger, "worker_started", worker_id=self.worker_id, kinds=list(self.registry.kinds()),
                  schedulers=len(self._schedulers), concurrency=self.concurrency)
        loops = [asyncio.create_task(self._job_loop())]
        if self._schedulers:
            loops.append(asyncio.create_task(self._scheduler_loop()))
        try:
            await asyncio.gather(*loops)
        finally:
            for t in loops:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*loops, return_exceptions=True)
            log_event(logger, "worker_stopped", worker_id=self.worker_id, **self.stats)


def load_plugins(worker: Worker, modules: tuple[str, ...] = PLUGIN_MODULES,
                 settings: Settings | None = None) -> list[str]:
    """Import each existing, ENABLED module and call its ``register(worker)``. A disabled feature
    module is never imported. Modules outside the feature packages are not gated."""
    from .plugins import is_enabled  # noqa: PLC0415

    settings = settings or load_settings()
    loaded = []
    for name in modules:
        if not is_enabled(name, settings):
            continue
        try:
            spec = importlib.util.find_spec(name)
        except ModuleNotFoundError:
            spec = None
        if spec is None:
            continue
        mod = importlib.import_module(name)
        register = getattr(mod, "register", None)
        if callable(register):
            register(worker)
            loaded.append(name)
    return loaded


def _install_signal_handlers(stop: Callable[[], None]) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop)
        except (NotImplementedError, RuntimeError, ValueError):  # Windows: no loop signal handlers
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop))


async def amain(settings: Settings | None = None, idle_stop: asyncio.Event | None = None) -> int:
    """Entry point. STORE=memory (Phase 1 default): there is no shared queue, so the worker IDLES
    until stopped (exit 0) instead of crash-looping a Fly machine. STORE=postgres without
    DATABASE_URL, or an unknown STORE: refuse (exit 2)."""
    settings = settings or load_settings()
    setup_logging(settings.log_level)
    if settings.store == "memory":
        log_event(logger, "worker_idle", logging.WARNING,
                  reason="STORE=memory: no job queue to work on; set STORE=postgres and DATABASE_URL")
        stop = idle_stop or asyncio.Event()
        if idle_stop is None:
            _install_signal_handlers(stop.set)
        await stop.wait()
        return 0
    if settings.store != "postgres" or not settings.database_url:
        log_event(logger, "worker_refused", logging.ERROR,
                  reason="the worker needs STORE=postgres and DATABASE_URL")
        return 2
    from . import channels_config  # noqa: PLC0415
    from .db import Database  # noqa: PLC0415
    from .repos import postgres_repos  # noqa: PLC0415

    try:
        channels_config.assert_all_startable(settings.data_dir)
    except (channels_config.StartupRefused, channels_config.ChannelsConfigError) as exc:
        log_event(logger, "worker_refused", logging.ERROR, reason="business_not_startable")
        print(f"worker refused to start: {exc}", file=sys.stderr)
        return 2
    db = Database(settings.database_url, settings.db_pool_min, settings.db_pool_max)
    await db.connect()
    try:
        worker = Worker.from_settings(settings, postgres_repos(db, settings))
        plugins = load_plugins(worker, settings=settings)
        log_event(logger, "worker_plugins", plugins=plugins)
        _install_signal_handlers(worker.request_stop)
        await worker.run()
    finally:
        await db.close()
    return 0


def main() -> int:
    return asyncio.run(amain())


if __name__ == "__main__":
    sys.exit(main())
