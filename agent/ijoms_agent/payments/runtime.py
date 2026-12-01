"""What the payment code needs at run time: settings, repos, providers, messengers, clock.

The worker plugin (``payments.jobs.register``) configures it from ``worker.repos``. The web process
(webhook router, turn listener) builds it lazily on first use: with STORE=postgres and DATABASE_URL
it opens its own small pool; otherwise there are no shared orders and payment work answers 503.
Tests call ``configure(PaymentsRuntime(...))`` with in-memory repos, an ``httpx.MockTransport`` and a
fake messenger, and ``reset()`` afterwards.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from .. import channels_config as cc
from ..config import Settings, load_settings
from ..logging_setup import LOGGER_NAME, get_logger, log_event
from ..repos.base import utcnow
from .provider import PaymentConfigError, PaymentProvider, PaystackProvider

logger = get_logger(f"{LOGGER_NAME}.payments")

HandoverHook = Callable[[str, str, str], Awaitable[Any]]  # (business_id, text, dedupe_key)


class PaymentsUnavailable(RuntimeError):
    """No shared storage in this process (STORE=memory and nothing configured)."""


@dataclass
class PaymentsRuntime:
    settings: Settings = field(default_factory=load_settings)
    repos: Any | None = None  # ijoms_agent.repos.Repos (orders, jobs, customers)
    environ: Mapping[str, str] | None = None  # None: os.environ
    transport: httpx.AsyncBaseTransport | None = None  # tests: httpx.MockTransport
    messengers: dict[str, Any] = field(default_factory=dict)  # channel -> messenger (tests)
    handover: HandoverHook | None = None
    clock: Callable[[], datetime] = utcnow
    _db: Any = field(default=None, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def data_dir(self) -> Path:
        return self.settings.data_dir

    async def get_repos(self) -> Any:
        if self.repos is not None:
            return self.repos
        async with self._lock:
            if self.repos is None:
                s = self.settings
                if s.store != "postgres" or not s.database_url:
                    raise PaymentsUnavailable("payments need STORE=postgres and DATABASE_URL")
                from ..db import Database  # noqa: PLC0415
                from ..repos import postgres_repos  # noqa: PLC0415

                db = Database(s.database_url, min_size=1, max_size=3)
                await db.connect()
                self._db, self.repos = db, postgres_repos(db, s)
        return self.repos

    def provider_for(self, business_id: str, cfg: cc.ChannelsConfig) -> PaymentProvider:
        """The business's provider, with its own key. Refuses demo mode, Paystack disabled, a
        missing key, or a key of the wrong kind for the mode."""
        if cfg.mode not in ("test", "live"):
            raise PaymentConfigError("mode_not_payable")
        if not cfg.paystack.enabled:
            raise PaymentConfigError("paystack_disabled")
        sec = cc.resolve_secrets(business_id, cfg, self.environ)
        s = self.settings
        return PaystackProvider(sec.paystack_secret or "", cfg.mode, base_url=s.paystack_base_url,
                                timeout_s=s.paystack_timeout_s, max_attempts=s.paystack_max_attempts,
                                backoff_s=s.paystack_backoff_s, transport=self.transport,
                                business_id=business_id)

    def messenger(self, channel: str = "whatsapp") -> Any:
        if channel in self.messengers:
            return self.messengers[channel]
        from ..channels.outbound import get_messenger  # noqa: PLC0415  (built by the channels package)

        return get_messenger(channel)

    async def notify_business(self, business_id: str, text: str, dedupe_key: str) -> None:
        """Tell the business's handover contact. Uses ``handover`` when set, else the WhatsApp
        messenger's ``notify_number`` to channels.json ``handover.whatsapp_notify_e164``; when that is
        impossible the notice is only logged (ids only). Never raises."""
        try:
            if self.handover is not None:
                await self.handover(business_id, text, dedupe_key)
                return
            try:
                m = self.messenger("whatsapp")
            except ImportError:
                m = None
            hook = getattr(m, "notify_number", None)
            contact = cc.load_channels(business_id, self.data_dir).handover.whatsapp_notify_e164
            if callable(hook) and contact:
                res = await hook(business_id, contact, text, dedupe_key=dedupe_key)
                if getattr(res, "sent", True):
                    return
                reason = getattr(res, "reason", None) or "not_sent"
            else:
                reason = "no_handover_channel"
            log_event(logger, "payment_handover_not_sent", logging.WARNING, business_id=business_id,
                      dedupe_key=dedupe_key, reason=reason)
        except Exception as exc:  # noqa: BLE001  (a notice must never break payment handling)
            log_event(logger, "payment_handover_failed", logging.WARNING, business_id=business_id,
                      dedupe_key=dedupe_key, error=type(exc).__name__)


_runtime: PaymentsRuntime | None = None


def configure(runtime: PaymentsRuntime | None) -> PaymentsRuntime | None:
    global _runtime
    _runtime = runtime
    return runtime


def reset() -> None:
    configure(None)


def get_runtime() -> PaymentsRuntime:
    global _runtime
    if _runtime is None:
        _runtime = PaymentsRuntime()
    return _runtime


__all__ = ["HandoverHook", "PaymentsRuntime", "PaymentsUnavailable", "configure", "get_runtime",
           "reset"]
