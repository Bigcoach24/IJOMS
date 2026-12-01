"""Repositories for Phase 2/3 storage (architecture Phase 2/3 section 4).

Each repo has a Protocol plus two implementations: InMemory (fast unit tests, STORE=memory) and
Postgres (STORE=postgres). ``business_id`` is a required argument on every method; the only reads
that span businesses (job claiming, due reminders) need the explicit ``ALL_BUSINESSES`` scope.

    repos = memory_repos(settings)                  # or
    repos = postgres_repos(db, settings)            # db: ijoms_agent.db.Database (connected at startup)
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Settings
from ..db import Database
from ..store import InMemorySessionStore, SessionStore
from .base import ALL_BUSINESSES, BusinessScope, Clock, utcnow
from .customers import Customer, CustomerRepo, InMemoryCustomerRepo, PostgresCustomerRepo
from .events import (
    ChannelEventRepo,
    InMemoryChannelEventRepo,
    InMemoryMessageLogRepo,
    MessageLogEntry,
    MessageLogRepo,
    PostgresChannelEventRepo,
    PostgresMessageLogRepo,
)
from .jobs import JOB_KINDS, EnqueueResult, InMemoryJobRepo, Job, JobRepo, PostgresJobRepo
from .orders import InMemoryOrderRepo, Order, OrderExists, OrderRepo, PostgresOrderRepo
from .reminders import InMemoryReminderRepo, PlannedReminder, PostgresReminderRepo, ReminderRepo
from .sessions import PostgresSessionStore


@dataclass(frozen=True)
class Repos:
    customers: CustomerRepo
    sessions: SessionStore
    orders: OrderRepo
    jobs: JobRepo
    reminders: ReminderRepo
    channel_events: ChannelEventRepo
    message_log: MessageLogRepo


def _job_kwargs(settings: Settings) -> dict[str, float | int]:
    return {"max_attempts": settings.worker_max_attempts,
            "backoff_base_s": settings.worker_backoff_base_s,
            "backoff_max_s": settings.worker_backoff_max_s}


def memory_repos(settings: Settings, clock: Clock = utcnow) -> Repos:
    return Repos(
        customers=InMemoryCustomerRepo(clock),
        sessions=InMemorySessionStore(settings.session_ttl_s, settings.max_sessions),
        orders=InMemoryOrderRepo(clock),
        jobs=InMemoryJobRepo(clock, **_job_kwargs(settings)),  # type: ignore[arg-type]
        reminders=InMemoryReminderRepo(clock),
        channel_events=InMemoryChannelEventRepo(clock),
        message_log=InMemoryMessageLogRepo(clock),
    )


def postgres_repos(db: Database, settings: Settings, clock: Clock = utcnow) -> Repos:
    return Repos(
        customers=PostgresCustomerRepo(db, clock),
        sessions=PostgresSessionStore(db, settings.session_ttl_s, clock),
        orders=PostgresOrderRepo(db, clock),
        jobs=PostgresJobRepo(db, clock, **_job_kwargs(settings)),  # type: ignore[arg-type]
        reminders=PostgresReminderRepo(db, clock),
        channel_events=PostgresChannelEventRepo(db, clock),
        message_log=PostgresMessageLogRepo(db, clock),
    )


def session_store_from_settings(settings: Settings) -> tuple[SessionStore, Database | None]:
    """The session store STORE selects, plus the (unconnected) Database it needs, if any.
    The caller connects the Database at startup and closes it at shutdown.
    Raises ValueError for an unknown STORE or STORE=postgres without DATABASE_URL (fail closed)."""
    if settings.store == "memory":
        return InMemorySessionStore(settings.session_ttl_s, settings.max_sessions), None
    if settings.store == "postgres":
        if not settings.database_url:
            raise ValueError("STORE=postgres needs DATABASE_URL")
        db = Database(settings.database_url, settings.db_pool_min, settings.db_pool_max)
        return PostgresSessionStore(db, settings.session_ttl_s), db
    raise ValueError("STORE must be 'memory' or 'postgres'")


__all__ = [
    "ALL_BUSINESSES", "JOB_KINDS", "BusinessScope", "ChannelEventRepo", "Customer", "CustomerRepo",
    "EnqueueResult", "InMemoryChannelEventRepo", "InMemoryCustomerRepo", "InMemoryJobRepo",
    "InMemoryMessageLogRepo", "InMemoryOrderRepo", "InMemoryReminderRepo", "InMemorySessionStore",
    "Job", "JobRepo", "MessageLogEntry", "MessageLogRepo", "Order", "OrderExists", "OrderRepo",
    "PlannedReminder", "PostgresChannelEventRepo", "PostgresCustomerRepo", "PostgresJobRepo",
    "PostgresMessageLogRepo", "PostgresOrderRepo", "PostgresReminderRepo", "PostgresSessionStore",
    "ReminderRepo", "Repos", "SessionStore", "memory_repos", "postgres_repos",
    "session_store_from_settings",
]
