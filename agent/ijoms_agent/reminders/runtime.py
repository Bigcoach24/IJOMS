"""What the reminders code needs at run time: repos, catalogue, data dir, clock and (optionally) a
messenger. One per process.

* Worker: ``register(worker)`` configures it from ``worker.repos``.
* Web (Paystack webhook, turn listeners): nothing is configured there, so ``ensure_runtime()``
  builds one lazily when STORE=postgres (its own small pool on DATABASE_URL). With STORE=memory and
  nothing configured, there is no shared storage to plan into and planning is skipped.
* Tests: ``configure(Runtime(...))`` and ``reset()``.

Which customer a turn belongs to (``SessionState`` has no customer id) is resolved, in order, from
``customer_scope(customer_id)`` (a context the channel worker can wrap its ``emit_turn_complete``
in), the confirmed order's ``customer_id``, then the ``sessions.customer_id`` link (Postgres).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..catalogue import CatalogueRepo, JsonCatalogueRepo
from ..channels_config import ChannelsConfig, ChannelsConfigError, load_channels
from ..config import load_settings
from ..logging_setup import LOGGER_NAME, get_logger, log_event
from ..repos import Repos
from ..repos.base import utcnow

logger = get_logger(f"{LOGGER_NAME}.reminders")

_current_customer: ContextVar[str | None] = ContextVar("ijoms_reminders_customer", default=None)


@contextlib.contextmanager
def customer_scope(customer_id: str | None) -> Iterator[None]:
    """Tell the turn listeners which customer this turn belongs to:

        with customer_scope(customer.customer_id):
            await events.emit_turn_complete(business, result.state, result)
    """
    token = _current_customer.set(customer_id)
    try:
        yield
    finally:
        _current_customer.reset(token)


def scoped_customer() -> str | None:
    return _current_customer.get()


@dataclass
class Runtime:
    repos: Repos
    catalogue: CatalogueRepo
    data_dir: Path
    clock: Callable[[], datetime] = utcnow
    messenger: Any = None  # OutboundMessenger; None = ijoms_agent.channels.outbound.get_messenger()
    db: Any = None  # ijoms_agent.db.Database when Postgres (session -> customer link lookups)
    owns_db: bool = False

    def channels(self, business_id: str) -> ChannelsConfig:
        """The business's channels.json (absent = demo). Raises ChannelsConfigError when invalid."""
        return load_channels(business_id, self.data_dir)

    def mode(self, business_id: str) -> str:
        try:
            return self.channels(business_id).mode
        except ChannelsConfigError:
            return "demo"  # fail closed: an unreadable config never sends

    def get_messenger(self) -> Any:
        if self.messenger is not None:
            return self.messenger
        from ..channels.outbound import get_messenger  # noqa: PLC0415  (built by the WhatsApp side)

        return get_messenger("whatsapp")

    async def customer_for_session(self, business_id: str, session_id: str) -> str | None:
        db = self.db if self.db is not None else getattr(self.repos.sessions, "database", None)
        if db is None:
            return None
        async with db.acquire() as conn:
            row = await conn.fetchrow(
                "select customer_id from sessions where business_id=$1 and session_id=$2",
                business_id, session_id)
        return None if row is None else row["customer_id"]


_runtime: Runtime | None = None
_lock = asyncio.Lock()
_lazy_failed = False


def configure(rt: Runtime) -> Runtime:
    global _runtime
    _runtime = rt
    return rt


def current() -> Runtime | None:
    return _runtime


def reset() -> None:
    """Tests only (does not close a lazily opened pool; see ``aclose``)."""
    global _runtime, _lazy_failed
    _runtime = None
    _lazy_failed = False


async def aclose() -> None:
    rt = _runtime
    reset()
    if rt is not None and rt.owns_db and rt.db is not None:
        await rt.db.close()


async def ensure_runtime() -> Runtime | None:
    """The configured runtime, or a lazily built Postgres one (web process). None when there is no
    shared storage (STORE=memory and nothing configured)."""
    global _lazy_failed
    if _runtime is not None or _lazy_failed:
        return _runtime
    async with _lock:
        if _runtime is not None or _lazy_failed:
            return _runtime
        settings = load_settings()
        if settings.store != "postgres" or not settings.database_url:
            _lazy_failed = True
            log_event(logger, "reminders_no_storage", logging.WARNING,
                      reason="STORE is not postgres: reminders are not planned in this process")
            return None
        from ..db import Database  # noqa: PLC0415
        from ..repos import postgres_repos  # noqa: PLC0415

        db = Database(settings.database_url, 1, 2)
        try:
            await db.connect()
        except Exception as exc:  # noqa: BLE001  (try again on the next event)
            log_event(logger, "reminders_db_unavailable", logging.WARNING, error=type(exc).__name__)
            return None
        return configure(Runtime(postgres_repos(db, settings), JsonCatalogueRepo(settings.data_dir),
                                 settings.data_dir, db=db, owns_db=True))


__all__ = ["Runtime", "aclose", "configure", "current", "customer_scope", "ensure_runtime", "reset",
           "scoped_customer"]
