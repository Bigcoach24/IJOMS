"""Worker plugin: the ``payment_confirmation`` job handler (actions link, send_link, expire, paid).

``register(worker)`` points the payments runtime at ``worker.repos`` and registers the handler.
"""

from __future__ import annotations

from typing import Any

from ..worker import PermanentJobError
from . import listener  # noqa: F401  (registers the turn listener in the worker process too)
from .flow import JOB_KIND, PermanentPaymentError, run_job
from .runtime import PaymentsRuntime, configure, get_runtime


async def handle(job: Any) -> None:
    try:
        await run_job(get_runtime(), job.business_id, dict(job.payload))
    except PermanentPaymentError as exc:
        raise PermanentJobError(str(exc)) from exc


def register(worker: Any) -> None:
    rt = get_runtime()
    if worker.repos is not None and rt.repos is None:
        configure(PaymentsRuntime(settings=rt.settings, repos=worker.repos, environ=rt.environ,
                                  transport=rt.transport, messengers=rt.messengers,
                                  handover=rt.handover, clock=rt.clock))
    worker.registry.register(JOB_KIND, handle)


__all__ = ["handle", "register"]
