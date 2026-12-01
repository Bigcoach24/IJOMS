"""POST /v1/payments/paystack/webhook: raw body, signature with the right business's key BEFORE
parsing (``flow.process_webhook``). 401 for a bad or missing signature; 503 asks Paystack to retry."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..webhooks import raw_body
from .flow import process_webhook
from .runtime import get_runtime

router = APIRouter()


@router.post("/v1/payments/paystack/webhook", include_in_schema=False)
async def paystack_webhook(request: Request) -> JSONResponse:
    body = await raw_body(request)
    outcome = await process_webhook(get_runtime(), body, request.headers.get("x-paystack-signature"))
    return JSONResponse({"ok": outcome.status_code == 200, "result": outcome.result},
                        status_code=outcome.status_code)
