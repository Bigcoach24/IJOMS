"""The WhatsApp Cloud API webhook (architecture Phase 2/3 section 6).

    GET  /v1/channels/whatsapp/webhook   Meta's verify handshake (hub.mode / hub.verify_token / hub.challenge)
    POST /v1/channels/whatsapp/webhook   events: inbound messages and delivery statuses

POST order: raw body (size-capped) -> X-Hub-Signature-256 checked on those exact bytes with
WHATSAPP_APP_SECRET (missing secret or bad/missing signature: 401, nothing parsed) -> parse ->
route each change by ``metadata.phone_number_id`` to its business (unknown or demo-mode number: ignored,
counted) -> messages: dedupe on the message id (channel_events + the job dedupe key) and queue an
``inbound_message`` job; statuses: update message_log. The answer is 200 within ``ACK_BUDGET_S``
always: work still running then carries on in the background. Logs hold counts and ids only.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from .. import channels_config
from ..logging_setup import LOGGER_NAME, get_logger, log_event
from ..webhooks import WebhookRejected, raw_body, verify_signature
from .runtime import Runtime, get_runtime

logger = get_logger(f"{LOGGER_NAME}.whatsapp.webhook")

PATH = "/v1/channels/whatsapp/webhook"
PROVIDER = "whatsapp"
ACK_BUDGET_S = 1.5
ROUTE_CACHE_S = 30.0
MAX_TEXT = 4096

router = APIRouter()
_background: set[asyncio.Task[Any]] = set()
_routes: dict[str, tuple[float, dict[str, tuple[str, str]]]] = {}


# --------------------------------------------------------------------------- routing


def phone_routes(data_dir: Path | str, *, fresh: bool = False) -> dict[str, tuple[str, str]]:
    """phone_number_id -> (business_id, mode) for every business with a valid channels.json."""
    key = str(data_dir)
    hit = _routes.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < ROUTE_CACHE_S:
        return hit[1]
    out: dict[str, tuple[str, str]] = {}
    for bid in channels_config.business_ids(data_dir):
        try:
            cfg = channels_config.load_channels(bid, data_dir)
        except channels_config.ChannelsConfigError:
            continue
        pid = cfg.whatsapp.phone_number_id
        if pid and pid not in out:
            out[pid] = (bid, cfg.mode)
    _routes[key] = (time.monotonic(), out)
    return out


def clear_route_cache() -> None:
    _routes.clear()


# --------------------------------------------------------------------------- parsing


def message_to_job(msg: dict[str, Any], contacts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """One Meta message -> the job payload, or None for messages we never answer (reactions,
    system notices). ``kind``: text | location | media."""
    wa_id = str(msg.get("from") or "")
    mid = str(msg.get("id") or "")
    if not wa_id.isdigit() or not mid:
        return None
    mtype = msg.get("type")
    text: str | None = None
    kind = "text"
    if mtype == "text":
        text = (msg.get("text") or {}).get("body")
    elif mtype == "interactive":
        inter = msg.get("interactive") or {}
        rep = inter.get("button_reply") or inter.get("list_reply") or {}
        rid, title = str(rep.get("id") or ""), str(rep.get("title") or "")
        text = rid[2:] if rid.startswith("q:") else title
    elif mtype == "button":
        b = msg.get("button") or {}
        text = b.get("text") or b.get("payload")
    elif mtype == "location":
        kind = "location"
    elif mtype in ("reaction", "system", "ephemeral", "request_welcome"):
        return None
    else:  # image, audio, video, document, sticker, contacts, order, unsupported ...
        kind = "media"
    if kind == "text":
        text = " ".join(str(text or "").split())[:MAX_TEXT]
        if not text:
            kind = "media"
    name = None
    for c in contacts:
        if str(c.get("wa_id") or "") == wa_id:
            name = ((c.get("profile") or {}).get("name") or None)
    ts = msg.get("timestamp")
    payload: dict[str, Any] = {"wa_id": wa_id, "message_id": mid, "kind": kind}
    if kind == "text":
        payload["text"] = text
    if name:
        payload["name"] = str(name)[:80]
    if isinstance(ts, (str, int)) and str(ts).isdigit():
        payload["timestamp"] = int(ts)
    return payload


async def process_event(rt: Runtime, event: dict[str, Any]) -> dict[str, int]:
    """Route, dedupe and queue. Returns counts (for logs and tests)."""
    counts = {"queued": 0, "duplicate": 0, "ignored": 0, "unknown_number": 0, "statuses": 0}
    routes = phone_routes(rt.settings.data_dir)
    for entry in event.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            value = (change or {}).get("value") or {}
            pid = str((value.get("metadata") or {}).get("phone_number_id") or "")
            route = routes.get(pid) or phone_routes(rt.settings.data_dir, fresh=True).get(pid)
            n_items = len(value.get("messages") or []) + len(value.get("statuses") or [])
            if route is None:
                counts["unknown_number"] += max(1, n_items)
                continue
            bid, mode = route
            if mode == "demo":  # a demo business never takes WhatsApp traffic
                counts["ignored"] += n_items
                continue
            for st in value.get("statuses") or []:
                sid, status = str(st.get("id") or ""), str(st.get("status") or "")
                if sid and status:
                    await rt.repos.message_log.update_status(bid, sid, status[:20])
                    counts["statuses"] += 1
            contacts = value.get("contacts") or []
            for msg in value.get("messages") or []:
                payload = message_to_job(msg or {}, contacts)
                if payload is None:
                    counts["ignored"] += 1
                    continue
                mid = payload["message_id"]
                if await rt.repos.channel_events.seen(bid, PROVIDER, mid):
                    counts["duplicate"] += 1
                    continue
                res = await rt.repos.jobs.enqueue(bid, "inbound_message", payload, dedupe_key=f"wa:{mid}")
                await rt.repos.channel_events.record(bid, PROVIDER, mid)
                counts["queued" if res.created else "duplicate"] += 1
    return counts


# --------------------------------------------------------------------------- routes


async def runtime_for(request: Request) -> Runtime:
    rt = getattr(request.app.state, "channel_runtime", None)
    if rt is not None:
        return rt
    settings = request.app.state.settings
    db = getattr(getattr(request.app.state, "store", None), "database", None)  # reuse the web pool
    rt = await get_runtime(settings, db=db if getattr(db, "connected", False) else None)
    request.app.state.channel_runtime = rt
    return rt


@router.get(PATH)
async def verify(request: Request) -> Response:
    q = request.query_params
    expected = os.environ.get(channels_config.WHATSAPP_VERIFY_TOKEN_ENV, "").strip()
    token = q.get("hub.verify_token") or ""
    challenge = q.get("hub.challenge") or ""
    if (q.get("hub.mode") == "subscribe" and expected and challenge
            and hmac.compare_digest(token.encode(), expected.encode())):
        log_event(logger, "whatsapp_verify_ok")
        return PlainTextResponse(challenge[:200])
    log_event(logger, "whatsapp_verify_refused", logging.WARNING)
    return JSONResponse({"error": {"code": "bad_request", "message": "Not authorised."}},
                        status_code=403)


def _done(task: asyncio.Task[Any]) -> None:
    _background.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log_event(logger, "whatsapp_webhook_failed", logging.ERROR,
                  error=type(task.exception()).__name__)
    elif not task.cancelled():
        log_event(logger, "whatsapp_webhook", **task.result())


@router.post(PATH)
async def receive(request: Request) -> JSONResponse:
    body = await raw_body(request)
    secret = os.environ.get(channels_config.WHATSAPP_APP_SECRET_ENV, "").strip()
    if not verify_signature(body, secret, request.headers.get("x-hub-signature-256"),
                            prefix="sha256="):
        log_event(logger, "whatsapp_signature_rejected", logging.WARNING)
        raise WebhookRejected()
    try:
        event = json.loads(body)
        if not isinstance(event, dict):
            raise ValueError
    except ValueError:
        log_event(logger, "whatsapp_bad_json", logging.WARNING)
        return JSONResponse({"ok": True})
    rt = await runtime_for(request)
    task = asyncio.ensure_future(process_event(rt, event))
    _background.add(task)
    done, _ = await asyncio.wait({task}, timeout=ACK_BUDGET_S)
    if task in done:
        _background.discard(task)
        exc = task.exception()
        if exc is not None:  # storage down: let Meta retry (dedupe makes that safe)
            log_event(logger, "whatsapp_webhook_failed", logging.ERROR, error=type(exc).__name__)
            return JSONResponse({"ok": False}, status_code=503)
        log_event(logger, "whatsapp_webhook", **task.result())
        return JSONResponse({"ok": True})
    task.add_done_callback(_done)  # slow storage: acknowledge now, finish in the background
    log_event(logger, "whatsapp_webhook_deferred", logging.WARNING)
    return JSONResponse({"ok": True})


def message_time(payload: dict[str, Any]) -> datetime | None:
    ts = payload.get("timestamp")
    if isinstance(ts, int) and ts > 0:
        return datetime.fromtimestamp(ts, UTC)
    return None


__all__ = ["ACK_BUDGET_S", "PATH", "clear_route_cache", "message_time", "message_to_job",
           "phone_routes", "process_event", "router", "runtime_for"]
