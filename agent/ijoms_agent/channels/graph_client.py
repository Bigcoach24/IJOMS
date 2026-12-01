"""A small client for the WhatsApp Cloud API (Meta Graph API): send one message.

    client = GraphClient(settings)                      # or GraphClient(settings, transport=MockTransport)
    message_id = await client.send(phone_number_id, token, payload)

* The Graph version is pinned by ``WHATSAPP_GRAPH_VERSION``; the base URL by ``WHATSAPP_GRAPH_BASE_URL``.
* The token is the business's own (``channels_config.resolve_secrets(...).whatsapp_token``), passed per
  call as a ``SecretStr`` and only unwrapped into the Authorization header.
* 429, 5xx and network errors are retried ``WHATSAPP_SEND_ATTEMPTS`` times in all, waiting
  ``WHATSAPP_RETRY_BASE_S`` then doubling (a ``Retry-After`` header is honoured, capped at 30 s).
  Any other 4xx fails at once with ``GraphError``.
* Logs carry the HTTP status, Meta's numeric error code and the attempt. NEVER the token, the
  recipient or any message body (requests or responses).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pydantic import SecretStr

from ..config import Settings
from ..logging_setup import LOGGER_NAME, get_logger, log_event

logger = get_logger(f"{LOGGER_NAME}.whatsapp.graph")

MAX_RETRY_AFTER_S = 30.0


class GraphError(Exception):
    """A send failed for good. ``status`` is the HTTP status (0 for a network error), ``code`` is
    Meta's numeric error code when the response had one. The message never holds a body or token."""

    def __init__(self, status: int, code: int | None = None, retryable: bool = False) -> None:
        super().__init__(f"graph_error status={status} code={code}")
        self.status = status
        self.code = code
        self.retryable = retryable


def _error_code(resp: httpx.Response) -> int | None:
    try:
        err = resp.json().get("error") or {}
        code = err.get("code")
        return int(code) if code is not None else None
    except Exception:  # noqa: BLE001  (an unreadable error body is just "no code")
        return None


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("retry-after", "").strip()
    try:
        return min(MAX_RETRY_AFTER_S, max(0.0, float(raw))) if raw else None
    except ValueError:
        return None


class GraphClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        self.base = settings.whatsapp_graph_base_url.rstrip("/")
        self.version = settings.whatsapp_graph_version.strip("/")
        self.timeout = settings.whatsapp_send_timeout_s
        self.attempts = max(1, settings.whatsapp_send_attempts)
        self.backoff = max(0.0, settings.whatsapp_retry_base_s)
        self._transport = transport
        self._sleep = sleep

    def url(self, phone_number_id: str) -> str:
        return f"{self.base}/{self.version}/{phone_number_id}/messages"

    async def send(self, phone_number_id: str, token: SecretStr, payload: dict[str, Any], *,
                   business_id: str | None = None) -> str | None:
        """POST one message. Returns Meta's message id (``wamid...``), or None when the response
        had none. Raises ``GraphError`` when every attempt failed or the error is not retryable."""
        if not phone_number_id or not phone_number_id.isdigit():
            raise GraphError(0, None)
        headers = {"Authorization": f"Bearer {token.get_secret_value()}",
                   "Content-Type": "application/json"}
        last = GraphError(0, None, retryable=True)
        async with httpx.AsyncClient(transport=self._transport, timeout=self.timeout) as client:
            for attempt in range(1, self.attempts + 1):
                wait: float | None = None
                try:
                    resp = await client.post(self.url(phone_number_id), json=payload, headers=headers)
                except httpx.HTTPError as exc:
                    last = GraphError(0, None, retryable=True)
                    log_event(logger, "graph_send_failed", logging.WARNING, business_id=business_id,
                              attempt=attempt, error=type(exc).__name__)
                else:
                    if resp.status_code < 300:
                        try:
                            ids = resp.json().get("messages") or []
                            return str(ids[0]["id"]) if ids else None
                        except Exception:  # noqa: BLE001
                            return None
                    code = _error_code(resp)
                    retryable = resp.status_code == 429 or resp.status_code >= 500
                    last = GraphError(resp.status_code, code, retryable=retryable)
                    log_event(logger, "graph_send_failed", logging.WARNING, business_id=business_id,
                              attempt=attempt, status=resp.status_code, code=code)
                    if not retryable:
                        raise last
                    wait = _retry_after(resp)
                if attempt < self.attempts:
                    await self._sleep(wait if wait is not None else self.backoff * (2 ** (attempt - 1)))
        raise last


__all__ = ["GraphClient", "GraphError"]
