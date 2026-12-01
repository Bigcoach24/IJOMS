"""The ``inbound_message`` job: one WhatsApp message from a customer -> one answer.

    register(worker)     # the worker calls this when ENABLE_WHATSAPP is on

Steps (all for the job's business only):
 1. Load the business and its channels.json. Demo: dropped (never sends). Test: a number that is not
    in ``whatsapp.test_recipients`` is dropped before anything is stored or any model call is made.
 2. Load or create the customer (by wa_id), set ``last_inbound_at``, log the inbound (metadata only).
 3. Under the session lock (session id derived from the customer):
    - a turn already processed for this message id is skipped (a job re-run never answers twice);
    - commands first: STOP (opt out, cancel planned reminders, confirm), START (opt back in),
      HUMAN (handover + notify the business's handover contact);
    - non-text: the polite text-only reply; a location: ask for a written address;
    - text: per-business rate limit and daily cap, then ``engine.run_turn`` with
      ``RepoOrderSink(...).with_customer(cid)`` and the business mode, save the state, mark the turn
      done, ``events.emit_turn_complete``, then map the TurnResult to Graph messages and send them
      through the messenger (window, allow-list and demo rules enforced there).
 4. A model failure is retried by the worker; on the last attempt the customer gets a polite text.
Nothing here logs message text, names or phone numbers.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .. import channels_config, events
from ..channels_config import ChannelsConfig, ChannelsConfigError
from ..logging_setup import LOGGER_NAME, get_logger, log_event
from ..models import Business, HandoverView, SessionState, TurnResult
from ..order_sink import RepoOrderSink
from ..ratelimit import Limits
from ..repos import Customer, Job
from . import commands
from .mapping import render
from .messenger import WhatsAppMessenger, text_payload
from .outbound import set_messenger
from .runtime import Runtime, get_runtime, set_runtime
from .whatsapp import message_time

logger = get_logger(f"{LOGGER_NAME}.whatsapp.jobs")

RunTurn = Callable[..., Awaitable[TurnResult]]


class RetryLater(Exception):
    """Transient: the per-business per-minute limit is full. The worker retries with backoff."""


def session_id_for(business_id: str, customer_id: str) -> str:
    """Deterministic and valid for SESSION_ID_RE (16-64 chars of [A-Za-z0-9_-])."""
    return "wa-" + hashlib.sha256(f"{business_id}:{customer_id}".encode()).hexdigest()[:29]


def _default_run_turn() -> RunTurn:
    from ..engine import run_turn  # noqa: PLC0415  (heavy import, only in the worker)

    return run_turn


def _is_agent_unavailable(exc: BaseException) -> bool:
    return type(exc).__name__ == "AgentUnavailable"


class InboundHandler:
    def __init__(self, runtime: Runtime | None = None, messenger: WhatsAppMessenger | None = None, *,
                 run_turn: RunTurn | None = None, limits: Limits | None = None) -> None:
        self._runtime = runtime
        self._messenger = messenger
        self._run_turn = run_turn
        self._limits = limits

    async def rt(self) -> Runtime:
        return self._runtime if self._runtime is not None else await get_runtime()

    def messenger(self, rt: Runtime) -> WhatsAppMessenger:
        if self._messenger is None:
            self._messenger = WhatsAppMessenger(rt)
        return self._messenger

    def limits(self, rt: Runtime) -> Limits:
        if self._limits is None:
            s = rt.settings
            self._limits = Limits(
                s.rate_limit_ip_per_min, s.rate_limit_session_per_min, s.daily_ai_call_cap,
                business_limits=lambda bid: channels_config.effective_limits(bid, s, data_dir=s.data_dir))
        return self._limits

    # ------------------------------------------------------------------ the job

    async def __call__(self, job: Job) -> None:
        from ..worker import PermanentJobError  # noqa: PLC0415

        rt = await self.rt()
        bid = job.business_id
        p = job.payload or {}
        wa_id, mid, kind = str(p.get("wa_id") or ""), str(p.get("message_id") or ""), p.get("kind")
        if not wa_id.isdigit() or not mid or kind not in ("text", "location", "media"):
            raise PermanentJobError("bad_payload")
        try:
            cfg = channels_config.load_channels(bid, rt.settings.data_dir)
        except ChannelsConfigError as exc:
            raise PermanentJobError("config_invalid") from exc
        business = rt.catalogue.get_business(bid)
        if business is None:
            raise PermanentJobError("business_not_found")
        fields = {"business_id": bid, "job_id": job.id, "kind": kind}
        if cfg.mode == "demo":
            log_event(logger, "whatsapp_inbound_dropped", reason="demo_business", **fields)
            return
        phone = "+" + wa_id
        if cfg.mode == "test" and phone not in cfg.whatsapp.test_recipients:
            log_event(logger, "whatsapp_inbound_dropped", reason="not_allow_listed", **fields)
            return

        repos = rt.repos
        cust = await repos.customers.get_or_create(bid, "whatsapp", wa_id, phone_e164=phone,
                                                   name=p.get("name"))
        now = rt.clock()
        at = message_time(p)
        await repos.customers.touch_inbound(bid, cust.customer_id, at if at and at < now else now)
        await repos.message_log.log(bid, direction="in", kind=str(kind), status="received",
                                    customer_id=cust.customer_id, provider_message_id=mid)
        sid = session_id_for(bid, cust.customer_id)
        async with repos.sessions.lock(bid, sid):
            marker = f"turn:{mid}"
            if await repos.channel_events.seen(bid, "whatsapp", marker):
                log_event(logger, "whatsapp_inbound_skipped", reason="already_processed", **fields)
                return
            await self._handle(rt, job, business, cfg, cust, sid, p, marker)

    async def _send(self, rt: Runtime, bid: str, cid: str, payloads: list[dict[str, Any]],
                    key: str) -> None:
        results = await self.messenger(rt).send_payloads(bid, cid, payloads, dedupe_key=key)
        refused = [r.reason for r in results if not r.sent]
        log_event(logger, "whatsapp_reply", business_id=bid, messages=len(payloads),
                  sent=sum(1 for r in results if r.sent), refused=refused)

    async def _done(self, rt: Runtime, bid: str, marker: str) -> None:
        await rt.repos.channel_events.record(bid, "whatsapp", marker)

    async def _handle(self, rt: Runtime, job: Job, business: Business, cfg: ChannelsConfig,
                      cust: Customer, sid: str, p: dict[str, Any], marker: str) -> None:
        bid, cid, mid = business.business_id, cust.customer_id, p["message_id"]
        repos = rt.repos
        key = f"in:{mid}"
        kind = p["kind"]
        if kind == "media":
            await self._done(rt, bid, marker)
            await self._send(rt, bid, cid, [text_payload(commands.NON_TEXT_REPLY)], key)
            return
        if kind == "location":
            await self._done(rt, bid, marker)
            await self._send(rt, bid, cid, [text_payload(commands.LOCATION_REPLY)], key)
            return
        text = p["text"]
        cmd = commands.detect(text)
        if cmd == "stop":
            await repos.customers.opt_out(bid, cid)
            await repos.reminders.cancel_for_customer(bid, cid, "opted_out")
            await self._done(rt, bid, marker)
            log_event(logger, "whatsapp_command", business_id=bid, command="stop")
            await self._send(rt, bid, cid, [text_payload(commands.STOP_REPLY)], key)
            return
        if cmd == "start":
            await repos.customers.opt_in(bid, cid)
            await self._done(rt, bid, marker)
            log_event(logger, "whatsapp_command", business_id=bid, command="start")
            await self._send(rt, bid, cid, [text_payload(commands.START_REPLY)], key)
            return

        state = await repos.sessions.get(bid, sid)
        if state is None:  # create the row now so it is linked to the customer from the first turn
            state = SessionState(business_id=bid, session_id=sid)
            await self._save(rt, state, cid)
        else:
            await self._link(rt, state, cid)
        if cmd == "human":
            reply = commands.human_reply(business.handover_contact_label, cfg.mode)
            state.turn_count += 1
            state.handover_open = True
            state.add_turn("user", "[asked for a person]")
            state.add_turn("assistant", reply)
            await self._save(rt, state, cid)
            await self._done(rt, bid, marker)
            log_event(logger, "whatsapp_command", business_id=bid, command="human")
            await self._send(rt, bid, cid, [text_payload(reply)], key)
            await self._notify(rt, bid, cfg, cid, "Customer asked to talk to a person.", mid)
            return

        consent_reply = await self._consent_reply(rt, bid, cid, text, state)
        if consent_reply:
            await self._done(rt, bid, marker)
            log_event(logger, "whatsapp_consent_reply", business_id=bid)
            await self._send(rt, bid, cid, [text_payload(consent_reply)], key)
            return

        limits = self.limits(rt)
        if not limits.check_business(bid).allowed:
            raise RetryLater("business_rate_limited")
        if limits.cap_reached(bid) is not None:
            await self._done(rt, bid, marker)
            log_event(logger, "daily_cap_reached", logging.WARNING, business_id=bid, channel="whatsapp")
            await self._send(rt, bid, cid, [text_payload(commands.CAP_REPLY)], key)
            return

        run_turn = self._run_turn or _default_run_turn()
        sink = RepoOrderSink(repos.orders, rt.catalogue).with_customer(cid)
        try:
            result = await run_turn(business, rt.catalogue, state, text, order_sink=sink, mode=cfg.mode)
        except ValueError:
            await self._done(rt, bid, marker)  # empty/odd input: nothing to answer
            return
        except Exception as exc:
            meter = getattr(exc, "meter", None)
            limits.add_ai_calls(bid, int(getattr(meter, "llm_calls", 1) or 0) if meter else 1)
            if _is_agent_unavailable(exc) and job.attempts >= job.max_attempts:
                await self._done(rt, bid, marker)
                await self._send(rt, bid, cid, [text_payload(commands.UNAVAILABLE_REPLY)], key)
                return
            raise
        limits.add_ai_calls(bid, result.meter.llm_calls)
        if result.state.business_id != bid or result.state.session_id != sid:
            raise RuntimeError("engine returned a state for another session")
        await self._save(rt, result.state, cid)
        await self._done(rt, bid, marker)
        await self._emit(rt, business, result, cid)
        await self._send(rt, bid, cid, render(result, cfg.mode, rt.settings), key)
        if result.handover is not None:
            await self._notify(rt, bid, cfg, cid, result.handover.summary, mid, result.handover)

    async def _consent_reply(self, rt: Runtime, bid: str, cid: str, text: str,
                             state: SessionState | None = None) -> str | None:
        """The reminders package's answer to a YES/NO consent reply, when reminders are on. The
        session is passed so an open order's "yes" always reaches the engine."""
        if not rt.settings.enable_reminders:
            return None
        from ..reminders.consent import handle_consent_reply  # noqa: PLC0415  (gated package)

        return await handle_consent_reply(bid, cid, text, state)

    async def _emit(self, rt: Runtime, business: Business, result: TurnResult, cid: str) -> None:
        """Turn listeners run with the customer in scope (reminders plan follow-ups from it)."""
        if rt.settings.enable_reminders:
            from ..reminders.runtime import customer_scope  # noqa: PLC0415

            with customer_scope(cid):
                await events.emit_turn_complete(business, result.state, result)
        else:
            await events.emit_turn_complete(business, result.state, result)

    async def _save(self, rt: Runtime, state: SessionState, cid: str) -> None:
        await rt.repos.sessions.save(state)
        await self._link(rt, state, cid)

    async def _link(self, rt: Runtime, state: SessionState, cid: str) -> None:
        link = getattr(rt.repos.sessions, "link_customer", None)
        if callable(link):
            await link(state.business_id, state.session_id, cid, "whatsapp")

    async def _notify(self, rt: Runtime, bid: str, cfg: ChannelsConfig, cid: str, summary: str,
                      mid: str, handover: HandoverView | None = None) -> None:
        """Tell the business's handover contact (WhatsApp). The customer's number is included so the
        team can reply; this goes to the business's own contact, never to a log."""
        contact = cfg.handover.whatsapp_notify_e164
        if not contact:
            log_event(logger, "handover_not_notified", logging.WARNING, business_id=bid,
                      reason="no_whatsapp_contact")
            return
        c = await rt.repos.customers.get(bid, cid)
        who = (c.name + " " if c and c.name else "") + (c.phone_e164 if c and c.phone_e164 else "")
        reason = handover.reason if handover else "wants_person"
        text = (f"{'[TEST] ' if cfg.mode == 'test' else ''}Handover request ({reason}) from WhatsApp "
                f"customer {who.strip() or cid}.\n{summary}")
        r = await self.messenger(rt).notify_number(bid, contact, text, dedupe_key=f"handover:{mid}")
        log_event(logger, "handover_notified", business_id=bid, sent=r.sent, reason=r.reason)


def register(worker: Any) -> InboundHandler:
    """Worker plugin entry point: install the runtime (the worker's repos), the messenger, and the
    ``inbound_message`` handler."""
    from ..catalogue import JsonCatalogueRepo  # noqa: PLC0415
    from ..config import load_settings  # noqa: PLC0415

    if worker.repos is None:
        raise RuntimeError("the WhatsApp channel needs the worker's repos")
    settings = load_settings()
    rt = Runtime(settings, worker.repos, JsonCatalogueRepo(settings.data_dir))
    set_runtime(rt)
    messenger = WhatsAppMessenger(rt)
    set_messenger("whatsapp", messenger)
    handler = InboundHandler(rt, messenger)
    worker.registry.register("inbound_message", handler)
    return handler


__all__ = ["InboundHandler", "RetryLater", "register", "session_id_for"]
