"""The ``PaymentProvider`` seam and its only implementation, ``PaystackProvider``.

Architecture Phase 2/3 section 8. Flutterwave would be a second implementation of the same Protocol.

    provider = PaystackProvider(secret, mode="test")          # refuses an sk_live_ key in test mode
    link = await provider.initialize(amount_kobo=1_250_000, email=..., reference=order_id, metadata=...)
    tx = await provider.verify(order_id)                      # GET /transaction/verify/<reference>

HTTP: httpx to https://api.paystack.co, a timeout per attempt, retries with exponential backoff on
429, 5xx and network errors; any other 4xx fails at once. The key is checked against the mode on
construction AND on every call (test only sk_test_, live only sk_live_). Nothing here logs a key, a
request body or a response body: errors carry a short code only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from ..logging_setup import LOGGER_NAME, get_logger, log_event

logger = get_logger(f"{LOGGER_NAME}.payments")

PAYSTACK_BASE_URL = "https://api.paystack.co"
KEY_PREFIX = {"test": "sk_test_", "live": "sk_live_"}
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_S = 5.0


class PaymentError(Exception):
    """Base class. ``code`` is a short reason that is safe to log (never a key or a body)."""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class PaymentConfigError(PaymentError):
    """Wrong key for the mode, missing key, demo mode, Paystack disabled: never retried."""


class PaymentProviderError(PaymentError):
    """The provider call failed (after retries when ``retryable``) or answered something unusable."""


def naira_to_kobo(total_ngn: object) -> int:
    """Whole naira (the stored order total) to kobo. Refuses anything but a positive int."""
    if isinstance(total_ngn, bool) or not isinstance(total_ngn, int) or total_ngn <= 0:
        raise PaymentProviderError("bad_amount")
    return total_ngn * 100


def check_key_for_mode(secret: SecretStr | str | None, mode: str) -> str:
    """Return the key value when it suits ``mode``; raise ``PaymentConfigError`` otherwise.
    test accepts only sk_test_, live only sk_live_; demo never gets a provider."""
    if mode not in KEY_PREFIX:
        raise PaymentConfigError("mode_not_payable")
    value = secret.get_secret_value() if isinstance(secret, SecretStr) else (secret or "")
    if not value:
        raise PaymentConfigError("missing_key")
    if not value.startswith(KEY_PREFIX[mode]):
        raise PaymentConfigError(f"{mode}_mode_needs_{KEY_PREFIX[mode]}key")
    return value


@dataclass(frozen=True)
class PaymentLink:
    authorization_url: str
    reference: str
    access_code: str | None = None


@dataclass(frozen=True)
class VerifiedTransaction:
    status: str
    reference: str
    amount_kobo: int
    currency: str
    paid_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict, repr=False)


class PaymentProvider(Protocol):
    name: str
    mode: str

    async def initialize(self, *, amount_kobo: int, email: str, reference: str,
                         metadata: Mapping[str, Any], callback_url: str | None = None,
                         subaccount: str | None = None) -> PaymentLink: ...

    async def verify(self, reference: str) -> VerifiedTransaction: ...


def parse_metadata(raw: object) -> dict[str, Any]:
    """Paystack returns metadata as an object, or sometimes as a JSON string."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        import json  # noqa: PLC0415

        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


class PaystackProvider:
    name = "paystack"

    def __init__(self, secret: SecretStr | str, mode: str, *, base_url: str = PAYSTACK_BASE_URL,
                 timeout_s: float = 10.0, max_attempts: int = 3, backoff_s: float = 0.5,
                 transport: httpx.AsyncBaseTransport | None = None, business_id: str = "") -> None:
        check_key_for_mode(secret, mode)
        self._secret = secret if isinstance(secret, SecretStr) else SecretStr(secret)
        self.mode = mode
        self.business_id = business_id
        self._base_url = base_url.rstrip("/")
        self._timeout = httpx.Timeout(timeout_s)
        self._attempts = max(1, max_attempts)
        self._backoff = max(0.0, backoff_s)
        self._transport = transport

    def __repr__(self) -> str:
        return f"PaystackProvider(business_id={self.business_id!r}, mode={self.mode!r}, key=**********)"

    # ---- HTTP
    async def _request(self, method: str, path: str, op: str,
                       json_body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        key = check_key_for_mode(self._secret, self.mode)  # asserted again at call time
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        last = "network_error"
        async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout,
                                     transport=self._transport) as client:
            for attempt in range(1, self._attempts + 1):
                wait = self._backoff * (2 ** (attempt - 1))
                try:
                    resp = await client.request(method, path, headers=headers, json=json_body)
                except httpx.TimeoutException:
                    last = "timeout"
                except httpx.TransportError:
                    last = "network_error"
                else:
                    if resp.status_code in RETRY_STATUSES:
                        last = f"http_{resp.status_code}"
                        retry_after = resp.headers.get("retry-after", "")
                        if retry_after.isdigit():
                            wait = max(wait, min(float(retry_after), MAX_RETRY_AFTER_S))
                    elif resp.status_code >= 400:
                        log_event(logger, "paystack_call_failed", business_id=self.business_id,
                                  op=op, status=resp.status_code, attempt=attempt)
                        raise PaymentProviderError(f"http_{resp.status_code}")
                    else:
                        try:
                            data = resp.json()
                        except ValueError:
                            raise PaymentProviderError("bad_response") from None
                        if not isinstance(data, dict) or data.get("status") is not True:
                            raise PaymentProviderError("rejected")
                        return data
                log_event(logger, "paystack_call_retry", business_id=self.business_id, op=op,
                          error=last, attempt=attempt)
                if attempt < self._attempts and wait > 0:
                    await asyncio.sleep(wait)
        raise PaymentProviderError(last, retryable=True)

    # ---- API
    async def initialize(self, *, amount_kobo: int, email: str, reference: str,
                         metadata: Mapping[str, Any], callback_url: str | None = None,
                         subaccount: str | None = None) -> PaymentLink:
        if isinstance(amount_kobo, bool) or not isinstance(amount_kobo, int) or amount_kobo <= 0:
            raise PaymentProviderError("bad_amount")
        body: dict[str, Any] = {"amount": amount_kobo, "email": email, "reference": reference,
                                "currency": "NGN", "metadata": dict(metadata)}
        if callback_url:
            body["callback_url"] = callback_url
        if subaccount:
            body["subaccount"] = subaccount
        data = await self._request("POST", "/transaction/initialize", "initialize", body)
        d = data.get("data") or {}
        url = d.get("authorization_url") if isinstance(d, dict) else None
        if not isinstance(url, str) or not url.startswith("https://"):
            raise PaymentProviderError("no_authorization_url")
        ref = d.get("reference") or reference
        return PaymentLink(authorization_url=url, reference=str(ref),
                           access_code=d.get("access_code") if isinstance(d.get("access_code"), str)
                           else None)

    async def verify(self, reference: str) -> VerifiedTransaction:
        if not reference:
            raise PaymentProviderError("no_reference")
        data = await self._request("GET", f"/transaction/verify/{quote(reference, safe='')}", "verify")
        d = data.get("data")
        if not isinstance(d, dict):
            raise PaymentProviderError("bad_response")
        amount = d.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise PaymentProviderError("bad_response")
        return VerifiedTransaction(status=str(d.get("status") or ""),
                                   reference=str(d.get("reference") or ""),
                                   amount_kobo=amount, currency=str(d.get("currency") or ""),
                                   paid_at=d.get("paid_at") if isinstance(d.get("paid_at"), str) else None,
                                   metadata=parse_metadata(d.get("metadata")))


__all__ = ["KEY_PREFIX", "PAYSTACK_BASE_URL", "PaymentConfigError", "PaymentError", "PaymentLink",
           "PaymentProvider", "PaymentProviderError", "PaystackProvider", "VerifiedTransaction",
           "check_key_for_mode", "naira_to_kobo", "parse_metadata"]
