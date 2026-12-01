"""What the WhatsApp code needs at run time: settings, the catalogue and the repos, one per process.

    rt = await get_runtime()          # built once from settings (memory or postgres repos)
    set_runtime(Runtime(...))         # the worker's register() and tests install their own

The worker installs its own repos (``worker.repos``) in ``jobs.register``. The web process builds
them on the first webhook: with STORE=postgres it reuses the session store's connected pool when it
can, otherwise it opens one small pool of its own. STORE=memory gives process-local repos (fine for
tests; a real deployment needs STORE=postgres so the web process and the worker share the queue).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from ..catalogue import CatalogueRepo, JsonCatalogueRepo
from ..config import Settings, load_settings
from ..repos import Repos, memory_repos, postgres_repos
from ..repos.base import Clock, utcnow


@dataclass
class Runtime:
    settings: Settings
    repos: Repos
    catalogue: CatalogueRepo
    clock: Clock = utcnow
    db: Any = None  # a Database this module opened itself (closed by close_runtime)


_current: Runtime | None = None
_lock: asyncio.Lock | None = None


def set_runtime(rt: Runtime | None) -> None:
    """Install (or, with None, forget) the process runtime. Tests and ``jobs.register`` use it."""
    global _current
    _current = rt


def current_runtime() -> Runtime | None:
    return _current


async def build_runtime(settings: Settings, *, db: Any = None) -> Runtime:
    """Repos for ``settings.store``. ``db`` is an already connected ``Database`` to reuse."""
    catalogue = JsonCatalogueRepo(settings.data_dir)
    if settings.store == "postgres":
        own = None
        if db is None:
            if not settings.database_url:
                raise RuntimeError("STORE=postgres needs DATABASE_URL")
            from ..db import Database  # noqa: PLC0415

            own = db = Database(settings.database_url, settings.db_pool_min,
                                min(settings.db_pool_max, 4))
            await db.connect()
        return Runtime(settings, postgres_repos(db, settings), catalogue, db=own)
    return Runtime(settings, memory_repos(settings), catalogue)


async def get_runtime(settings: Settings | None = None, *, db: Any = None) -> Runtime:
    """The installed runtime, or one built (once) from ``settings`` (default: ``load_settings()``)."""
    global _current, _lock
    if _current is not None:
        return _current
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        if _current is None:
            _current = await build_runtime(settings or load_settings(), db=db)
        return _current


async def close_runtime() -> None:
    """Close a pool this module opened and forget the runtime."""
    global _current
    rt, _current = _current, None
    if rt is not None and rt.db is not None:
        await rt.db.close()


__all__ = ["Runtime", "build_runtime", "close_runtime", "current_runtime", "get_runtime",
           "set_runtime"]
