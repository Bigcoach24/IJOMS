"""HTTP front door for the IJOMS assistant (architecture section 4, v1 contract).

    uvicorn ijoms_agent.service:app --port 8080            # module-level app, built on first access
    uvicorn ijoms_agent.service:create_app --factory       # same thing, explicit factory

Order of checks on POST /v1/chat: validation (400/413) -> per-IP and per-session rate limits (429 +
Retry-After) -> business exists (404) -> daily AI-call cap (503) -> session lock -> engine (400 on
ValueError, 503 on any other engine failure, details never leaked) -> save state -> response.
The daily cap counts the engine's real model calls (its meter), not requests. Per-business limits
(channels.json ``limits``, else DAILY_AI_CALL_CAP and BUSINESS_RATE_LIMIT_PER_MIN) apply after the
business is known: 429 for the per-minute window, 503 daily_cap_reached for its own cap. After the
turn is saved, ``events.emit_turn_complete`` runs the turn listeners (none by default).

Startup refuses (raises) when the catalogue is invalid or when any business may not start in its
channels.json mode (``channels_config.assert_all_startable``: e.g. live with a test key).
Plugin routers (``plugins.include_routers``) are added for the features switched on by
ENABLE_WHATSAPP / ENABLE_PAYSTACK / ENABLE_REMINDERS (all off by default).

The engine is reached only through ``get_engine()``; the real ``ijoms_agent.engine`` module is
imported lazily on first use so this service (and its tests) work while the engine is a fake.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Protocol

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__, channels_config, events, plugins
from .catalogue import CatalogueRepo, JsonCatalogueRepo
from .config import Settings, load_settings
from .logging_setup import get_logger, log_event, session_ref, setup_logging
from .models import (
    BUSINESS_ID_RE,
    SESSION_ID_RE,
    ApiError,
    ApiErrorBody,
    Business,
    ChatMeta,
    ChatRequest,
    ChatResponse,
    PublicBusiness,
    SessionState,
    TurnResult,
    chat_request_model,
)
from .ratelimit import Decision, Limits
from .store import SessionStore
from .webhooks import WEBHOOK_MAX_BODY_BYTES, WEBHOOK_PATH_PREFIXES, WebhookRejected

logger = get_logger("ijoms_agent.service")

MAX_BODY_BYTES = 16 * 1024  # a valid chat body is < 4 KB; refuse anything far bigger unread


def body_limit(path: str) -> int:
    """Provider webhooks (plugin routers under /v1/channels/ and /v1/payments/) may batch events,
    so they get a larger cap; everything else keeps the chat cap."""
    return WEBHOOK_MAX_BODY_BYTES if path.startswith(WEBHOOK_PATH_PREFIXES) else MAX_BODY_BYTES
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

FRIENDLY: dict[str, str] = {
    "bad_request": "Sorry, I could not read that message. Please try again.",
    "business_not_found": "This demo is not available right now. Please try again later.",
    "message_too_long": "That message is too long. Please keep it under {n} characters.",
    "rate_limited": "You are sending messages quite fast. Please wait a moment and try again.",
    "daily_cap_reached": (
        "The demo assistant has reached its limit for today. Please talk to a person on our team, "
        "or try again tomorrow."
    ),
    "agent_unavailable": "The assistant is having a short break. Please try again in a moment.",
}


class Engine(Protocol):
    async def run_turn(
        self, business: Business, repo: CatalogueRepo, state: SessionState, message: str
    ) -> TurnResult: ...


class ApiException(Exception):
    def __init__(self, status: int, code: str, message: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message or FRIENDLY[code]
        self.headers = headers or {}


class _BodyTooLarge(Exception):
    pass


class _EngineBadRequest(Exception):
    """run_turn raised ValueError (bad input, not a model failure): answered as 400."""


def error_response(status: int, code: str, message: str | None = None,
                   headers: dict[str, str] | None = None) -> JSONResponse:
    body = ApiError(error=ApiErrorBody(code=code, message=message or FRIENDLY[code]))  # type: ignore[arg-type]
    return JSONResponse(body.model_dump(), status_code=status, headers=headers or {})


# --------------------------------------------------------------------------- engine dependency


class _LazyEngine:
    """Imports ``ijoms_agent.engine`` on first call (it may not exist yet in early waves)."""

    def __init__(self) -> None:
        self._fn: Any = None

    def _load(self) -> Any:
        if self._fn is None:
            from . import engine as engine_mod  # noqa: PLC0415  (lazy on purpose)

            self._fn = engine_mod.run_turn
        return self._fn

    async def warm(self) -> None:
        """Import the engine (and the AI libraries) in a thread. That import takes many seconds:
        done on the event loop it freezes the whole server, and done on the first customer's request
        it makes that customer wait. The app starts this in the background when it boots."""
        if self._fn is None:
            await asyncio.to_thread(self._load)

    async def run_turn(self, business: Business, repo: CatalogueRepo, state: SessionState,
                       message: str) -> TurnResult:
        fn = self._fn if self._fn is not None else await asyncio.to_thread(self._load)
        return await fn(business, repo, state, message)


def get_engine(request: Request) -> Engine:
    """FastAPI dependency. Tests inject a fake via ``create_app(engine=...)`` or
    ``app.dependency_overrides[get_engine]``."""
    return request.app.state.engine


# --------------------------------------------------------------------------- helpers


_PROXY_HEADERS = {"fly": "fly-client-ip", "cloudflare": "cf-connecting-ip"}


def client_ip(request: Request) -> str:
    # TRUSTED_PROXY names the ONE proxy whose client-IP header is trusted (it overwrites any value
    # the client sent). "none" (default): every such header is ignored, so nobody can dodge the
    # per-IP limit by sending one. Only set it when that proxy really is in front of the app.
    header = _PROXY_HEADERS.get(request.app.state.settings.trusted_proxy)
    if header:
        forwarded = request.headers.get(header, "").strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


def _engine_llm_calls(exc: BaseException) -> int:
    """Model calls a failed turn really made. Engine's AgentUnavailable carries a meter; for any
    other failure (service timeout, broken result) we cannot know, so count 1 to stay safe."""
    engine_mod = sys.modules.get(f"{__package__}.engine")
    unavailable = getattr(engine_mod, "AgentUnavailable", None)
    if isinstance(unavailable, type) and isinstance(exc, unavailable):
        return max(0, int(getattr(getattr(exc, "meter", None), "llm_calls", 0) or 0))
    return 1


def _limited(d: Decision) -> ApiException:
    return ApiException(429, "rate_limited", headers={"Retry-After": str(d.retry_after_s)})


def _redact_path(path: str) -> str:
    if path.startswith("/v1/sessions/"):
        return "/v1/sessions/{session_id}"
    return path if len(path) <= 80 else path[:80]


def _reminder_preview(business: Business, repo: CatalogueRepo, result: TurnResult) -> Any:
    """Demo confirmation turn only: the labelled reorder-reminder preview. Never breaks a turn."""
    rec = result.order_record
    if rec is None or rec.mode != "demo" or result.stage != "order_confirmed_simulated":
        return None
    try:
        from .reminders.preview import build_preview  # noqa: PLC0415  (pure; plans and sends nothing)

        return build_preview(business, repo, result)
    except Exception as exc:  # noqa: BLE001
        log_event(logger, "reminder_preview_failed", logging.WARNING, exc_type=type(exc).__name__)
        return None


# --------------------------------------------------------------------------- middleware


class RequestContextMiddleware:
    """X-Request-ID, body-size cap, no-store caching, redacted access log, and a last-resort
    catch-all that answers ``agent_unavailable`` instead of a bare 500 (it sits INSIDE the CORS
    middleware so even that answer carries CORS headers)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        incoming = headers.get("x-request-id", "")
        rid = incoming if _REQUEST_ID_RE.fullmatch(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = rid
        started = time.perf_counter()
        status = {"code": 500, "sent": False}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                status["sent"] = True
                h = MutableHeaders(scope=message)
                h["X-Request-ID"] = rid
                if scope["path"].startswith("/v1/"):
                    h["Cache-Control"] = "no-store"
            await send(message)

        received = {"n": 0}
        limit = body_limit(scope["path"])

        async def receive_wrapper() -> Message:
            message = await receive()  # passed through untouched: webhooks verify these exact bytes
            if message["type"] == "http.request":
                received["n"] += len(message.get("body", b""))
                if received["n"] > limit:
                    raise _BodyTooLarge()
            return message

        try:
            length = headers.get("content-length", "")
            if length.isdigit() and int(length) > limit:
                raise _BodyTooLarge()
            await self.app(scope, receive_wrapper, send_wrapper)
        except _BodyTooLarge:
            if status["sent"]:
                raise
            await error_response(413, "message_too_long",
                                 "That message is too long. Please send a shorter one.")(
                scope, receive, send_wrapper)
        except Exception as exc:  # noqa: BLE001 - last resort, type only, no text
            log_event(logger, "unhandled_error", logging.ERROR, request_id=rid,
                      exc_type=type(exc).__name__, path=_redact_path(scope["path"]))
            if status["sent"]:
                raise
            await error_response(503, "agent_unavailable")(scope, receive, send_wrapper)
        finally:
            log_event(logger, "http_request", request_id=rid, method=scope.get("method"),
                      path=_redact_path(scope["path"]), status=status["code"],
                      latency_ms=int((time.perf_counter() - started) * 1000))


# --------------------------------------------------------------------------- app factory


def create_app(
    settings: Settings | None = None,
    repo: CatalogueRepo | None = None,
    store: SessionStore | None = None,
    engine: Engine | None = None,
    limits: Limits | None = None,
    configure_logging: bool = True,
) -> FastAPI:
    """Build the app. Refuses to start (raises CatalogueError) if catalogue data is invalid, and
    (raises channels_config.StartupRefused) if a business may not start in its configured mode."""
    settings = settings or load_settings()
    if configure_logging:
        setup_logging(settings.log_level)
    try:
        channels_config.assert_all_startable(settings.data_dir)
    except channels_config.StartupRefused as exc:
        log_event(logger, "startup_refused", logging.ERROR, reason="business_not_startable")
        raise channels_config.StartupRefused(
            f"The service refuses to start: {exc} (fix channels.json or the secrets, or set the "
            "business back to demo with: python -m ijoms_agent.admin set-mode <id> demo)") from exc
    if repo is None:
        json_repo = JsonCatalogueRepo(settings.data_dir)
        json_repo.validate_all()
        repo = json_repo
    else:
        validate = getattr(repo, "validate_all", None)
        if callable(validate):
            validate()
    db = None  # Postgres pool owner when STORE=postgres (opened in lifespan, closed after drain)
    if store is None:
        from .repos import session_store_from_settings  # noqa: PLC0415

        store, db = session_store_from_settings(settings)
    if limits is None:
        def _business_limits(business_id: str) -> channels_config.EffectiveLimits:
            return channels_config.effective_limits(business_id, settings, data_dir=settings.data_dir)

        limits = Limits(settings.rate_limit_ip_per_min, settings.rate_limit_session_per_min,
                        settings.daily_ai_call_cap, business_limits=_business_limits)

    @asynccontextmanager
    async def lifespan(app_: FastAPI) -> AsyncIterator[None]:
        log_event(logger, "startup", version=__version__, env=settings.env,
                  has_api_key=settings.has_api_key, model=settings.model_name,
                  cors_origins=list(settings.cors_origins))
        if not settings.has_api_key and engine is None:
            log_event(logger, "no_api_key", logging.WARNING,
                      note="GOOGLE_API_KEY is empty: chat will answer agent_unavailable")
        if db is not None:
            await db.connect()
        log_event(logger, "store_ready", store=type(store).__name__)
        warm_task: asyncio.Task[None] | None = None
        lazy = app_.state.engine
        if isinstance(lazy, _LazyEngine):
            async def _warm() -> None:
                try:
                    started = time.monotonic()
                    await lazy.warm()
                    log_event(logger, "engine_ready", seconds=round(time.monotonic() - started, 1))
                except Exception as exc:  # noqa: BLE001 - the first request will report it properly
                    log_event(logger, "engine_warm_failed", logging.WARNING, kind=type(exc).__name__)

            warm_task = asyncio.create_task(_warm())
        try:
            yield
        finally:
            if warm_task is not None and not warm_task.done():
                warm_task.cancel()
            if db is not None:
                await db.close()
        # uvicorn stops accepting connections and drains in-flight requests before this runs.
        log_event(logger, "shutdown", sessions=len(store) if hasattr(store, "__len__") else None)

    docs = settings.enable_docs and not settings.is_production
    app = FastAPI(
        title="IJOMS skincare assistant API",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.settings = settings
    app.state.repo = repo
    app.state.store = store
    app.state.limits = limits
    app.state.engine = engine if engine is not None else _LazyEngine()

    # Middleware: the LAST added is the OUTERMOST. CORS wraps everything, including error answers.
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type"],
        expose_headers=["Retry-After", "X-Request-ID"],
        allow_credentials=False,
        max_age=600,
    )

    # ---- error envelope
    @app.exception_handler(ApiException)
    async def _api_exc(_: Request, exc: ApiException) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.message, exc.headers)

    @app.exception_handler(WebhookRejected)
    async def _webhook_rejected(_: Request, exc: WebhookRejected) -> JSONResponse:
        if exc.status == 413:
            return error_response(413, "message_too_long", "That request is too large.")
        return error_response(exc.status, "bad_request", "Not authorised.")

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        for err in exc.errors():
            loc = tuple(err.get("loc", ()))
            if loc[-1:] == ("message",) and err.get("type") == "string_too_long":
                return error_response(413, "message_too_long",
                                      FRIENDLY["message_too_long"].format(n=settings.max_message_chars))
        return error_response(400, "bad_request")

    @app.exception_handler(StarletteHTTPException)
    async def _http_exc(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Unknown path or wrong method: same envelope, original status, no framework text.
        return error_response(exc.status_code, "bad_request", "Not found." if exc.status_code == 404
                              else "Sorry, that request is not supported.")

    # ---- routes
    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/businesses/{business_id}/public", response_model=PublicBusiness)
    async def public_profile(business_id: str, request: Request) -> PublicBusiness:
        d = limits.check_light(client_ip(request))
        if not d.allowed:
            raise _limited(d)
        business = repo.get_business(business_id) if BUSINESS_ID_RE.fullmatch(business_id) else None
        if business is None:
            raise ApiException(404, "business_not_found")
        return PublicBusiness(
            business_id=business.business_id,
            brand_name=business.brand_name,
            assistant_name=business.assistant_name,
            greeting=business.greeting,
            disclaimer=business.disclaimer,
            quick_replies=list(business.quick_replies),
        )

    @app.delete("/v1/sessions/{session_id}", status_code=204)
    async def reset_session(request: Request, session_id: str,
                            business_id: str = Query(default="demo")) -> Response:
        d = limits.check_light(client_ip(request))
        if not d.allowed:
            raise _limited(d)
        if not SESSION_ID_RE.fullmatch(session_id) or not BUSINESS_ID_RE.fullmatch(business_id):
            raise ApiException(400, "bad_request")
        if repo.get_business(business_id) is None:
            raise ApiException(404, "business_not_found")
        async with store.lock(business_id, session_id):
            await store.delete(business_id, session_id)
        log_event(logger, "session_reset", request_id=request.state.request_id,
                  business_id=business_id, session=session_ref(session_id))
        return Response(status_code=204)

    async def chat(body: ChatRequest, request: Request,
                   engine_dep: Engine = Depends(get_engine)) -> JSONResponse:
        started = time.perf_counter()
        rid = request.state.request_id
        bid, sid = body.business_id, body.session_id
        if len(body.message) > settings.max_message_chars:
            raise ApiException(413, "message_too_long",
                               FRIENDLY["message_too_long"].format(n=settings.max_message_chars))

        d = limits.check_chat(client_ip(request), bid, sid)
        if not d.allowed:
            log_event(logger, "rate_limited", logging.WARNING, request_id=rid, business_id=bid,
                      retry_after_s=d.retry_after_s)
            raise _limited(d)

        business = repo.get_business(bid)
        if business is None:
            raise ApiException(404, "business_not_found")

        d = limits.check_business(bid)
        if not d.allowed:
            log_event(logger, "rate_limited", logging.WARNING, request_id=rid, business_id=bid,
                      scope="business", retry_after_s=d.retry_after_s)
            raise _limited(d)

        cap = limits.cap_reached(bid)
        if cap is not None:
            log_event(logger, "daily_cap_reached", logging.WARNING, request_id=rid,
                      business_id=bid, used=cap.used, cap=cap.cap,
                      scope="global" if cap is limits.daily else "business")
            raise ApiException(503, "daily_cap_reached",
                               headers={"Retry-After": str(cap.seconds_until_reset())})

        try:
            async with asyncio.timeout(settings.request_timeout_s):
                async with store.lock(bid, sid):
                    state = await store.get(bid, sid) or SessionState(business_id=bid, session_id=sid)
                    try:
                        result = await engine_dep.run_turn(business, repo, state, body.message)
                    except ValueError as exc:  # run_turn's input errors (empty message, ...)
                        raise _EngineBadRequest() from exc
                    if (not isinstance(result, TurnResult) or result.state.business_id != bid
                            or result.state.session_id != sid):
                        raise RuntimeError("engine returned a state for another session")
                    await store.save(result.state)
        except _EngineBadRequest as exc:  # no model call was made: nothing counts against the cap
            log_event(logger, "chat_bad_request", logging.WARNING, request_id=rid, business_id=bid,
                      session=session_ref(sid), exc_type=type(exc.__cause__).__name__)
            raise ApiException(400, "bad_request") from None
        except Exception as exc:  # noqa: BLE001 - AgentUnavailable, timeout, anything: same answer
            limits.add_ai_calls(bid, _engine_llm_calls(exc))  # model calls the failed turn made
            log_event(logger, "chat_failed", logging.WARNING, request_id=rid, business_id=bid,
                      session=session_ref(sid), exc_type=type(exc).__name__,
                      latency_ms=int((time.perf_counter() - started) * 1000))
            raise ApiException(503, "agent_unavailable") from None

        m = result.meter
        limits.add_ai_calls(bid, m.llm_calls)
        await events.emit_turn_complete(business, result.state, result)  # after the save
        latency_ms = int((time.perf_counter() - started) * 1000)
        response = ChatResponse(
            session_id=sid,
            reply=result.reply,
            stage=result.stage,
            cards=result.cards,
            quick_replies=result.quick_replies,
            order=result.order,
            handover=result.handover,
            safety_notice=result.safety_notice,
            meta=ChatMeta(turn=result.state.turn_count, latency_ms=latency_ms),
            reminder_preview=_reminder_preview(business, repo, result),
        )
        log_event(logger, "chat_turn", request_id=rid, business_id=bid, session=session_ref(sid),
                  turn=result.state.turn_count, stage=result.stage, cards=len(result.cards),
                  order_status=result.order.status if result.order else None,
                  handover=result.handover.reason if result.handover else None,
                  safety=result.safety_notice is not None, llm_calls=m.llm_calls,
                  tool_calls=m.tool_calls, violations=m.violations,
                  input_tokens=m.input_tokens, output_tokens=m.output_tokens,
                  latency_ms=latency_ms, daily_used=limits.daily.used)
        return JSONResponse(response.model_dump(mode="json"))

    # The body model carries THIS app's MAX_MESSAGE_CHARS (one setting controls the limit, the
    # OpenAPI schema shows it, and an over-long message is a 413 straight from validation).
    sig = inspect.signature(chat)
    chat.__signature__ = sig.replace(parameters=[  # type: ignore[attr-defined]
        p.replace(annotation=chat_request_model(settings.max_message_chars)) if p.name == "body" else p
        for p in sig.parameters.values()
    ])
    app.post("/v1/chat", response_model=ChatResponse)(chat)

    # ---- feature plugins (WhatsApp, Paystack, reminders): only what the settings switch on
    plugins.include_routers(app, settings)

    return app


# --------------------------------------------------------------------------- module-level app

_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    """``uvicorn ijoms_agent.service:app`` builds the app on first access, not at import, so
    importing this module (tests, tools) has no side effects."""
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(name)


__all__ = ["create_app", "get_engine", "client_ip", "ApiException", "Engine"]
