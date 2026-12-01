"""Follow-ups and reorder reminders (Phase 2). Switched on by ENABLE_REMINDERS (default off); while
off, nothing in this package is imported (the one exception: ``preview``, a pure function the website
uses for its labelled reminder preview; it plans and sends nothing).

Modules (architecture Phase 2/3 section 7):
  planning   turn and order-paid listeners that plan rows in ``repos.reminders`` (registered at import)
  sender     the scheduler hook (due rows -> ``send_followup`` / ``send_reminder`` jobs) and the job
             handler that re-checks consent, opt-out, moot, max follow-ups, template, mode and quiet
             hours before every send through ``channels.outbound.get_messenger()``
  consent    ``handle_consent_reply(business_id, customer_id, text) -> str | None`` for the WhatsApp side
  messages   the wording (voice guide) and template parameter order
  runtime    repos/catalogue/clock for this process; ``customer_scope(customer_id)`` for turn events
  preview    the website demo's reminder preview

``register(worker)`` (called by ``worker.load_plugins``) wires it into the worker process.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def register(worker: Any, *, data_dir: Path | None = None, catalogue: Any = None,
             clock: Any = None, messenger: Any = None) -> None:
    """Configure the runtime from ``worker.repos``, register the job handlers and the scheduler hook.
    The keyword arguments are test seams."""
    from ..catalogue import JsonCatalogueRepo  # noqa: PLC0415
    from ..config import load_settings  # noqa: PLC0415
    from . import planning, sender  # noqa: PLC0415  (planning registers its listeners)
    from .runtime import Runtime, configure  # noqa: PLC0415
    from ..repos.base import utcnow  # noqa: PLC0415

    if worker.repos is None:
        raise RuntimeError("the reminders plugin needs worker.repos")
    planning.install()
    data_dir = data_dir or load_settings().data_dir
    configure(Runtime(worker.repos, catalogue or JsonCatalogueRepo(data_dir), Path(data_dir),
                      clock=clock or utcnow, messenger=messenger))
    worker.registry.register("send_followup", sender.handle_job)
    worker.registry.register("send_reminder", sender.handle_job)
    worker.add_scheduler(sender.schedule_due)
