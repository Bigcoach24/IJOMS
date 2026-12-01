"""Raw-body access and signature checks for provider webhooks (WhatsApp, Paystack).

Signatures are computed by the provider over the EXACT bytes it sent. Parsing JSON and dumping it
again changes whitespace, key order and escapes, so a check on re-serialised data is wrong. The
pattern for a plugin router:

    from fastapi import APIRouter, Request
    from ijoms_agent.webhooks import raw_body, verify_signature, WebhookRejected

    router = APIRouter()

    @router.post("/v1/payments/paystack/webhook")
    async def paystack_webhook(request: Request) -> dict:
        body = await raw_body(request)                     # exact bytes, size-capped
        if not verify_signature(body, secret, request.headers.get("x-paystack-signature"),
                                algorithm="sha512"):
            raise WebhookRejected()                        # 401, nothing parsed or processed
        event = json.loads(body)                           # parse ONLY after the check
        ...

Do NOT declare a pydantic body parameter on a webhook route: FastAPI would parse first. Read the
``Request`` and call ``raw_body``. The service caps webhook bodies at ``WEBHOOK_MAX_BODY_BYTES``
(paths under /v1/channels/ and /v1/payments/); every other path keeps the 16 KB chat cap.
"""

from __future__ import annotations

import hashlib
import hmac

from fastapi import Request

WEBHOOK_MAX_BODY_BYTES = 256 * 1024
WEBHOOK_PATH_PREFIXES = ("/v1/channels/", "/v1/payments/")
ALGORITHMS = {"sha256": hashlib.sha256, "sha512": hashlib.sha512}


class WebhookRejected(Exception):
    """Bad or missing signature, or a missing secret: answer 401 and process nothing.
    The service maps it to 401 with the standard error envelope."""

    def __init__(self, status: int = 401) -> None:
        super().__init__("webhook_rejected")
        self.status = status


async def raw_body(request: Request, max_bytes: int = WEBHOOK_MAX_BODY_BYTES) -> bytes:
    """The request body exactly as received (Starlette caches it, so it can be read again).
    Raises ``WebhookRejected(413)`` when it is larger than ``max_bytes``."""
    body = await request.body()
    if len(body) > max_bytes:
        raise WebhookRejected(413)
    return body


def signature_hex(body: bytes, secret: str | bytes, algorithm: str = "sha256") -> str:
    """Lower-case hex HMAC of ``body``."""
    if algorithm not in ALGORITHMS:
        raise ValueError("algorithm must be sha256 or sha512")
    key = secret.encode() if isinstance(secret, str) else secret
    return hmac.new(key, body, ALGORITHMS[algorithm]).hexdigest()


def verify_signature(body: bytes, secret: str | bytes | None, provided: str | None, *,
                     algorithm: str = "sha256", prefix: str = "") -> bool:
    """Constant-time check of a hex HMAC header against the exact ``body`` bytes.

    WhatsApp: ``verify_signature(body, app_secret, headers["x-hub-signature-256"], prefix="sha256=")``
    Paystack: ``verify_signature(body, secret_key, headers["x-paystack-signature"], algorithm="sha512")``

    Fails closed: a missing secret or header, a wrong prefix, or any mismatch returns False.
    """
    if not secret or not provided or not isinstance(body, (bytes, bytearray)):
        return False
    provided = provided.strip()
    if prefix:
        if not provided.lower().startswith(prefix.lower()):
            return False
        provided = provided[len(prefix):]
    expected = signature_hex(bytes(body), secret, algorithm)
    return hmac.compare_digest(expected.encode(), provided.lower().encode())


__all__ = ["ALGORITHMS", "WEBHOOK_MAX_BODY_BYTES", "WEBHOOK_PATH_PREFIXES", "WebhookRejected",
           "raw_body", "signature_hex", "verify_signature"]
