"""The v1 HTTP API against a FAKE engine: contract, validation, errors, limits, CORS, isolation,
concurrency and log privacy. Offline: no network, no API key."""

from __future__ import annotations

import logging
import re
import shutil
import sys
import tomllib
import types
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

import ijoms_agent
from ijoms_agent.catalogue import CatalogueError, CatalogueRepo
from ijoms_agent import config as config_mod
from ijoms_agent.config import Settings, load_settings
from ijoms_agent.logging_setup import JsonFormatter
from ijoms_agent.models import (
    Business,
    CustomerDetails,
    HandoverView,
    OrderLine,
    OrderView,
    ProductCard,
    SessionState,
    TurnMeter,
    TurnResult,
)
from ijoms_agent.service import create_app, get_engine

AGENT = Path(__file__).resolve().parent.parent
DEMO_DIR = Path(__file__).resolve().parent / "fixtures" / "businesses"  # copy of the sample brand: the client may replace agent/data
FIXTURES = Path(__file__).resolve().parent / "fixtures"

SID = "test_session_0000000001"
SID2 = "test_session_0000000002"
IP = "203.0.113.5"


class AgentDown(Exception):
    """Stands in for the core's AgentUnavailable."""


class FakeEngine:
    def __init__(self, delay: float = 0.0, fail: Exception | None = None, llm_calls: int = 1,
                 rich: bool = False, wrong_session: bool = False) -> None:
        self.delay, self.fail, self.llm_calls = delay, fail, llm_calls
        self.rich, self.wrong_session = rich, wrong_session
        self.active = 0
        self.max_active = 0
        self.messages: list[str] = []

    async def run_turn(self, business: Business, repo: CatalogueRepo, state: SessionState,
                       message: str) -> TurnResult:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await anyio.sleep(self.delay)
            if self.fail is not None:
                raise self.fail
            self.messages.append(message)
            state.add_turn("user", message)
            state.turn_count += 1
            p = repo.list_products(business.business_id)[0]
            card = ProductCard(sku=p.sku, name=p.name, size=p.size, price_ngn=p.price_ngn,
                               image=p.image, blurb=p.blurb, why_recommended="Suits oily skin.",
                               usage=p.usage)
            order = handover = None
            if self.rich:
                order = OrderView(
                    status="awaiting_confirmation",
                    items=[OrderLine(sku=p.sku, name=p.name, qty=2, unit_price_ngn=1000,
                                     line_total_ngn=2000)],
                    subtotal_ngn=2000, delivery_fee_ngn=500, total_ngn=2500,
                    customer=CustomerDetails(name="Test", phone="08031234567", city="Lagos",
                                             address="1 Test Road"),
                )
                handover = HandoverView(reason="wants_person", summary="Wants a person.",
                                        contact_label=business.handover_contact_label)
            reply = f"Welcome to {business.brand_name}."
            state.add_turn("assistant", reply)
            if self.wrong_session:
                state = SessionState(business_id=business.business_id,
                                     session_id="someone_elses_session_1")
            return TurnResult(
                reply=reply, stage="intended_purchase" if self.rich else "enquiry",
                cards=[card], quick_replies=["Tell me more"], order=order, handover=handover,
                safety_notice="Sample notice." if self.rich else None, state=state,
                meter=TurnMeter(llm_calls=self.llm_calls, tool_calls=["search_products"],
                                input_tokens=120, output_tokens=40),
            )
        finally:
            self.active -= 1


def settings(data_dir: Path = DEMO_DIR, **kw: Any) -> Settings:
    return Settings(data_dir=data_dir, **kw)


def client_for(app: Any, ip: str = IP) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(ip, 40000))
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def chat_body(message: str = "Which serum for oily skin?", sid: str = SID,
              bid: str = "demo") -> dict[str, str]:
    return {"business_id": bid, "session_id": sid, "message": message}


@pytest.fixture()
def engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture()
async def client(engine: FakeEngine) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings(), engine=engine, configure_logging=False)
    async with client_for(app) as c:
        yield c


@pytest.fixture()
def two_biz_dir(tmp_path: Path) -> Path:
    shutil.copytree(DEMO_DIR / "demo", tmp_path / "demo")
    shutil.copytree(FIXTURES / "demo2", tmp_path / "demo2")
    return tmp_path


# ------------------------------------------------------------------ contract (section 4)

CHAT_KEYS = {"session_id", "reply", "stage", "cards", "quick_replies", "order", "handover",
             "safety_notice", "simulated", "meta", "reminder_preview"}
CARD_KEYS = {"sku", "name", "size", "price_ngn", "image", "blurb", "why_recommended", "usage"}
ORDER_KEYS = {"status", "items", "subtotal_ngn", "delivery_fee_ngn", "total_ngn", "customer",
              "missing", "simulated_order_id", "simulated", "notice"}
ITEM_KEYS = {"sku", "name", "qty", "unit_price_ngn", "line_total_ngn"}
CUSTOMER_KEYS = {"name", "phone", "city", "address"}
HANDOVER_KEYS = {"requested", "reason", "summary", "contact_label", "simulated"}
PUBLIC_KEYS = {"business_id", "brand_name", "assistant_name", "greeting", "disclaimer",
               "quick_replies", "simulated_notice"}


@pytest.mark.anyio
async def test_chat_contract_keys_match_section_4() -> None:
    app = create_app(settings(), engine=FakeEngine(rich=True), configure_logging=False)
    async with client_for(app) as c:
        r = await c.post("/v1/chat", json=chat_body())
    assert r.status_code == 200
    data = r.json()
    assert set(data) == CHAT_KEYS
    assert set(data["meta"]) == {"turn", "latency_ms"}
    assert set(data["cards"][0]) == CARD_KEYS
    assert set(data["order"]) == ORDER_KEYS
    assert set(data["order"]["items"][0]) == ITEM_KEYS
    assert set(data["order"]["customer"]) == CUSTOMER_KEYS
    assert set(data["handover"]) == HANDOVER_KEYS
    assert data["simulated"] is True and data["order"]["simulated"] is True
    assert data["handover"]["simulated"] is True and data["handover"]["requested"] is True
    assert data["order"]["customer"]["phone"] == "+2348031234567"
    assert data["stage"] == "intended_purchase"


@pytest.mark.anyio
async def test_chat_success_and_memory(client: httpx.AsyncClient, engine: FakeEngine) -> None:
    r1 = await client.post("/v1/chat", json=chat_body("hi"))
    r2 = await client.post("/v1/chat", json=chat_body("abeg, wetin dey for oily face?"))
    assert r1.status_code == r2.status_code == 200
    d1, d2 = r1.json(), r2.json()
    assert d1["session_id"] == SID and d1["meta"]["turn"] == 1 and d2["meta"]["turn"] == 2
    assert d1["order"] is None and d1["handover"] is None and d1["safety_notice"] is None
    assert d1["cards"][0]["sku"].startswith("GR-")
    assert isinstance(d1["meta"]["latency_ms"], int)
    assert r1.headers["cache-control"] == "no-store"
    assert engine.messages == ["hi", "abeg, wetin dey for oily face?"]


@pytest.mark.anyio
async def test_public_profile(client: httpx.AsyncClient) -> None:
    r = await client.get("/v1/businesses/demo/public")
    assert r.status_code == 200
    data = r.json()
    assert set(data) == PUBLIC_KEYS
    assert data["business_id"] == "demo" and data["assistant_name"]


@pytest.mark.anyio
async def test_health(client: httpx.AsyncClient) -> None:
    r = await client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


# ------------------------------------------------------------------ validation and errors


def assert_error(r: httpx.Response, status: int, code: str) -> None:
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code and body["error"]["message"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [
        {"business_id": "demo", "session_id": SID},  # no message
        {"business_id": "demo", "session_id": "short", "message": "hi"},  # bad session id
        {"business_id": "demo", "session_id": SID + "!", "message": "hi"},
        {"business_id": "../etc", "session_id": SID, "message": "hi"},  # bad business id
        {"business_id": "demo", "session_id": SID, "message": "   "},  # blank after strip
        {"business_id": "demo", "session_id": SID, "message": 5},
        {"business_id": "demo", "session_id": SID, "message": "hi", "admin": True},  # extra field
        ["not", "an", "object"],
    ],
)
async def test_bad_request(client: httpx.AsyncClient, payload: Any) -> None:
    assert_error(await client.post("/v1/chat", json=payload), 400, "bad_request")


@pytest.mark.anyio
async def test_invalid_json(client: httpx.AsyncClient) -> None:
    r = await client.post("/v1/chat", content=b"{not json",
                          headers={"Content-Type": "application/json"})
    assert_error(r, 400, "bad_request")


@pytest.mark.anyio
async def test_message_too_long(client: httpx.AsyncClient, engine: FakeEngine) -> None:
    assert (await client.post("/v1/chat", json=chat_body("a" * 800))).status_code == 200
    assert_error(await client.post("/v1/chat", json=chat_body("a" * 801)), 413, "message_too_long")
    assert len(engine.messages) == 1


@pytest.mark.anyio
async def test_message_limit_follows_settings() -> None:
    app = create_app(settings(max_message_chars=100), engine=FakeEngine(), configure_logging=False)
    async with client_for(app) as c:
        r = await c.post("/v1/chat", json=chat_body("b" * 101))
    assert_error(r, 413, "message_too_long")
    assert "100" in r.json()["error"]["message"]


@pytest.mark.anyio
async def test_one_setting_raises_the_message_limit_above_the_default() -> None:
    eng = FakeEngine()
    app = create_app(settings(max_message_chars=1000), engine=eng, configure_logging=False)
    async with client_for(app) as c:
        assert (await c.post("/v1/chat", json=chat_body("c" * 1000))).status_code == 200
        r = await c.post("/v1/chat", json=chat_body("c" * 1001))
        assert_error(r, 413, "message_too_long")
        assert "1000" in r.json()["error"]["message"]
        schema = (await c.get("/openapi.json")).json()["components"]["schemas"]["ChatRequest"]
    assert schema["properties"]["message"]["maxLength"] == 1000
    assert eng.messages == ["c" * 1000]


def test_chat_request_default_limit_comes_from_config() -> None:
    from ijoms_agent.config import DEFAULT_MAX_MESSAGE_CHARS
    from ijoms_agent.models import ChatRequest, chat_request_model

    assert DEFAULT_MAX_MESSAGE_CHARS == Settings().max_message_chars == 800
    assert chat_request_model(800) is ChatRequest
    ChatRequest(business_id="demo", session_id=SID, message="d" * 800)
    with pytest.raises(ValueError):
        ChatRequest(business_id="demo", session_id=SID, message="d" * 801)
    big = chat_request_model(1200)
    assert big(business_id="demo", session_id=SID, message="d" * 1200).message == "d" * 1200
    with pytest.raises(ValueError):
        big(business_id="demo", session_id="bad", message="hi")      # base validators still apply


@pytest.mark.anyio
async def test_huge_body_refused_unread(client: httpx.AsyncClient, engine: FakeEngine) -> None:
    r = await client.post("/v1/chat", content=b"x" * 20000,
                          headers={"Content-Type": "application/json"})
    assert_error(r, 413, "message_too_long")
    assert "x-request-id" in r.headers
    assert engine.messages == []


@pytest.mark.anyio
async def test_unknown_business(client: httpx.AsyncClient, engine: FakeEngine) -> None:
    assert_error(await client.post("/v1/chat", json=chat_body(bid="nope")), 404, "business_not_found")
    assert_error(await client.get("/v1/businesses/nope/public"), 404, "business_not_found")
    assert_error(await client.get("/v1/businesses/DEMO/public"), 404, "business_not_found")
    assert (await client.get("/v1/businesses/..%2Fdemo/public")).status_code == 404  # no route
    assert_error(await client.delete(f"/v1/sessions/{SID}?business_id=nope"), 404,
                 "business_not_found")
    assert engine.messages == []


@pytest.mark.anyio
async def test_unknown_route_uses_envelope(client: httpx.AsyncClient) -> None:
    assert_error(await client.get("/v1/nothing"), 404, "bad_request")
    assert_error(await client.put("/v1/chat", json={}), 405, "bad_request")


@pytest.mark.anyio
async def test_engine_failure_maps_to_agent_unavailable_without_details() -> None:
    eng = FakeEngine(fail=AgentDown("RESOURCE_EXHAUSTED key=AIza-secret customer said X"))
    app = create_app(settings(), engine=eng, configure_logging=False)
    async with client_for(app) as c:
        r = await c.post("/v1/chat", json=chat_body())
        assert_error(r, 503, "agent_unavailable")
        assert "secret" not in r.text and "RESOURCE" not in r.text and "AgentDown" not in r.text
        # state is not saved on failure: the next good turn is turn 1
        eng.fail = None
        assert (await c.post("/v1/chat", json=chat_body())).json()["meta"]["turn"] == 1


@pytest.mark.anyio
async def test_engine_timeout_maps_to_agent_unavailable() -> None:
    app = create_app(settings(request_timeout_s=1), engine=FakeEngine(delay=3),
                     configure_logging=False)
    async with client_for(app) as c:
        assert_error(await c.post("/v1/chat", json=chat_body()), 503, "agent_unavailable")


@pytest.mark.anyio
async def test_engine_returning_another_session_is_refused() -> None:
    app = create_app(settings(), engine=FakeEngine(wrong_session=True), configure_logging=False)
    async with client_for(app) as c:
        assert_error(await c.post("/v1/chat", json=chat_body()), 503, "agent_unavailable")
        assert await app.state.store.get("demo", "someone_elses_session_1") is None


@pytest.mark.anyio
async def test_lazy_real_engine_is_used_when_none_injected(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_mod = types.ModuleType("ijoms_agent.engine")
    calls: list[str] = []

    async def run_turn(business: Business, repo: CatalogueRepo, state: SessionState,
                       message: str) -> TurnResult:
        calls.append(business.business_id)
        raise AgentDown("model down")

    fake_mod.run_turn = run_turn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ijoms_agent.engine", fake_mod)
    monkeypatch.setattr(ijoms_agent, "engine", fake_mod, raising=False)
    app = create_app(settings(), configure_logging=False)
    async with client_for(app) as c:
        assert_error(await c.post("/v1/chat", json=chat_body()), 503, "agent_unavailable")
    assert calls == ["demo"]


@pytest.mark.anyio
async def test_dependency_override_works() -> None:
    eng = FakeEngine()
    app = create_app(settings(), engine=FakeEngine(fail=AgentDown()), configure_logging=False)
    app.dependency_overrides[get_engine] = lambda: eng
    async with client_for(app) as c:
        assert (await c.post("/v1/chat", json=chat_body())).status_code == 200
    assert len(eng.messages) == 1


def test_invalid_catalogue_refuses_to_start(tmp_path: Path) -> None:
    shutil.copytree(DEMO_DIR / "demo", tmp_path / "demo")
    (tmp_path / "demo" / "products.json").write_text("[{\"sku\": \"bad\"}]", encoding="utf-8")
    with pytest.raises(CatalogueError):
        create_app(settings(tmp_path), engine=FakeEngine(), configure_logging=False)


# ------------------------------------------------------------------ request id


@pytest.mark.anyio
async def test_request_id(client: httpx.AsyncClient) -> None:
    r = await client.get("/health")
    assert len(r.headers["x-request-id"]) >= 8
    r = await client.get("/health", headers={"X-Request-ID": "abc-123-def-456"})
    assert r.headers["x-request-id"] == "abc-123-def-456"
    r = await client.get("/health", headers={"X-Request-ID": "bad id <script>"})
    assert r.headers["x-request-id"] != "bad id <script>"


# ------------------------------------------------------------------ limits


@pytest.mark.anyio
async def test_session_rate_limit_with_retry_after() -> None:
    app = create_app(settings(rate_limit_session_per_min=2), engine=FakeEngine(),
                     configure_logging=False)
    async with client_for(app) as c:
        for _ in range(2):
            assert (await c.post("/v1/chat", json=chat_body())).status_code == 200
        r = await c.post("/v1/chat", json=chat_body())
        assert_error(r, 429, "rate_limited")
        assert int(r.headers["retry-after"]) >= 1
        assert (await c.post("/v1/chat", json=chat_body(sid=SID2))).status_code == 200


@pytest.mark.anyio
async def test_ip_rate_limit() -> None:
    app = create_app(settings(rate_limit_ip_per_min=3), engine=FakeEngine(), configure_logging=False)
    async with client_for(app) as c:
        for i in range(3):
            sid = f"test_session_ip_{i:08d}"
            assert (await c.post("/v1/chat", json=chat_body(sid=sid))).status_code == 200
        assert_error(await c.post("/v1/chat", json=chat_body(sid="test_session_ip_99999999")), 429,
                     "rate_limited")
        # a spoofed Fly-Client-IP header is ignored off Fly
        r = await c.post("/v1/chat", json=chat_body(sid="test_session_ip_99999999"),
                         headers={"Fly-Client-IP": "198.51.100.7"})
        assert_error(r, 429, "rate_limited")
    async with client_for(app, ip="198.51.100.9") as other:
        assert (await other.post("/v1/chat", json=chat_body(sid="test_session_ip_99999999"))
                ).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("proxy,trusted,ignored", [
    ("fly", "Fly-Client-IP", "CF-Connecting-IP"),
    ("cloudflare", "CF-Connecting-IP", "Fly-Client-IP"),
])
async def test_trusted_proxy_header_gives_the_client_ip(proxy: str, trusted: str, ignored: str) -> None:
    app = create_app(settings(rate_limit_ip_per_min=1, trusted_proxy=proxy), engine=FakeEngine(),
                     configure_logging=False)
    async with client_for(app) as c:  # same socket peer (the proxy), different real clients
        r1 = await c.post("/v1/chat", json=chat_body(), headers={trusted: "198.51.100.1"})
        r2 = await c.post("/v1/chat", json=chat_body(sid=SID2), headers={trusted: "198.51.100.2"})
        r3 = await c.post("/v1/chat", json=chat_body(sid=SID2), headers={trusted: "198.51.100.2"})
        # the OTHER proxy's header is not trusted: these fall back to the socket peer
        r4 = await c.post("/v1/chat", json=chat_body(sid="test_session_ip_00000003"),
                          headers={ignored: "198.51.100.3"})
        r5 = await c.post("/v1/chat", json=chat_body(sid="test_session_ip_00000004"),
                          headers={ignored: "198.51.100.4"})
    assert [r.status_code for r in (r1, r2, r3, r4, r5)] == [200, 200, 429, 200, 429]


@pytest.mark.anyio
async def test_no_proxy_header_is_trusted_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLY_APP_NAME", "ijoms-agent")   # no longer switches header trust on
    app = create_app(settings(rate_limit_ip_per_min=1), engine=FakeEngine(), configure_logging=False)
    assert app.state.settings.trusted_proxy == "none"
    async with client_for(app) as c:
        r1 = await c.post("/v1/chat", json=chat_body(), headers={"Fly-Client-IP": "198.51.100.1"})
        r2 = await c.post("/v1/chat", json=chat_body(sid=SID2),
                          headers={"CF-Connecting-IP": "198.51.100.2"})
    assert (r1.status_code, r2.status_code) == (200, 429)


@pytest.mark.parametrize("raw,expected", [
    ("", "none"), ("none", "none"), ("fly", "fly"), (" FLY ", "fly"), ("cloudflare", "cloudflare"),
    ("x-forwarded-for", "none"),
])
def test_trusted_proxy_setting(monkeypatch: pytest.MonkeyPatch, raw: str, expected: str) -> None:
    monkeypatch.setenv("TRUSTED_PROXY", raw)
    assert load_settings().trusted_proxy == expected


def test_deploy_files_match_config_defaults() -> None:
    fly = tomllib.loads((AGENT / "fly.toml").read_text(encoding="utf-8"))["env"]
    example = dict(
        line.split("=", 1) for line in (AGENT / ".env.example").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    defaults = Settings()
    assert fly["MODEL_NAME"] == example["MODEL_NAME"] == defaults.model_name == "gemini-3.5-flash"
    assert fly["TRUSTED_PROXY"] == "fly" and example["TRUSTED_PROXY"] == defaults.trusted_proxy == "none"
    assert int(fly["REQUEST_TIMEOUT_S"]) == int(example["REQUEST_TIMEOUT_S"]) == defaults.request_timeout_s
    assert (int(fly["MODEL_ATTEMPT_TIMEOUT_S"]) == int(example["MODEL_ATTEMPT_TIMEOUT_S"])
            == defaults.model_attempt_timeout_s)
    assert int(fly["MODEL_ATTEMPTS"]) == int(example["MODEL_ATTEMPTS"]) == defaults.retry_attempts == 2
    assert int(example["MAX_OUTPUT_TOKENS"]) == defaults.max_output_tokens
    assert fly["THINKING_LEVEL"] == example["THINKING_LEVEL"] == defaults.thinking_level == "low"


def test_frontend_contract_matches_backend() -> None:
    api = (AGENT.parent / "src" / "lib" / "agentApi.ts").read_text(encoding="utf-8")
    timeout = re.search(r"CHAT_TIMEOUT_MS\s*=\s*([\d_]+)", api)
    assert timeout is not None
    assert int(timeout.group(1).replace("_", "")) == (Settings().request_timeout_s + 5) * 1000   # 70 s = 65 s + 5 s
    card = re.search(r"interface ProductCard \{(.*?)\}", api, re.DOTALL)
    assert card is not None and re.search(r"price_ngn:\s*number \| null;", card.group(1))
    view = (AGENT.parent / "src" / "components" / "chat" / "ProductCardView.tsx").read_text(encoding="utf-8")
    assert "card.price_ngn === null" in view and "Price on request" in view
    assert ProductCard(sku="GR-X-1", name="X", price_ngn=None).model_dump()["price_ngn"] is None


def test_local_env_file_is_loaded_without_overriding_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("MODEL_ATTEMPT_TIMEOUT_S=7\nTRUSTED_PROXY=cloudflare\nMAX_SESSIONS=42\n",
                        encoding="utf-8")
    for name in ("MODEL_ATTEMPT_TIMEOUT_S", "TRUSTED_PROXY", "MAX_SESSIONS"):
        monkeypatch.delenv(name, raising=False)            # restored (removed) after the test
    monkeypatch.setenv("MAX_SESSIONS", "99")                # a real env var wins over the file
    monkeypatch.setattr(config_mod, "ENV_FILE", env_file)
    s = load_settings()
    assert (s.model_attempt_timeout_s, s.trusted_proxy, s.max_sessions) == (7, "cloudflare", 99)


def test_missing_env_file_is_fine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config_mod, "ENV_FILE", tmp_path / "absent.env")
    monkeypatch.delenv("MODEL_ATTEMPT_TIMEOUT_S", raising=False)
    assert load_settings().model_attempt_timeout_s == 30


def test_timeout_and_token_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MODEL_ATTEMPT_TIMEOUT_S", "REQUEST_TIMEOUT_S", "MAX_OUTPUT_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    s = load_settings()
    assert (s.model_attempt_timeout_s, s.request_timeout_s, s.max_output_tokens) == (30, 65, 4096)
    monkeypatch.setenv("MODEL_ATTEMPT_TIMEOUT_S", "9")
    assert load_settings().model_attempt_timeout_s == 9


@pytest.mark.parametrize("raw,expected", [
    ("", "low"), ("low", "low"), (" MINIMAL ", "minimal"), ("medium", "medium"), ("high", "high"),
    ("default", "default"), ("max", "low"), ("1024", "low"),
])
def test_thinking_level_setting(monkeypatch: pytest.MonkeyPatch, raw: str, expected: str) -> None:
    monkeypatch.setenv("THINKING_LEVEL", raw)
    assert load_settings().thinking_level == expected


@pytest.mark.anyio
async def test_light_endpoints_have_own_bucket() -> None:
    app = create_app(settings(rate_limit_ip_per_min=1), engine=FakeEngine(), configure_logging=False)
    async with client_for(app) as c:
        assert (await c.post("/v1/chat", json=chat_body())).status_code == 200
        assert (await c.get("/v1/businesses/demo/public")).status_code == 200  # not blocked by chat
        codes = [(await c.get("/v1/businesses/demo/public")).status_code for _ in range(40)]
    assert 429 in codes


@pytest.mark.anyio
async def test_daily_cap() -> None:
    eng = FakeEngine(llm_calls=2)
    app = create_app(settings(daily_ai_call_cap=4), engine=eng, configure_logging=False)
    async with client_for(app) as c:
        assert (await c.post("/v1/chat", json=chat_body())).status_code == 200
        assert (await c.post("/v1/chat", json=chat_body())).status_code == 200
        r = await c.post("/v1/chat", json=chat_body())
        assert_error(r, 503, "daily_cap_reached")
        assert "person" in r.json()["error"]["message"]
        assert int(r.headers["retry-after"]) >= 1
        # the cap protects only AI calls: profile and health still work
        assert (await c.get("/v1/businesses/demo/public")).status_code == 200
    assert len(eng.messages) == 2
    assert app.state.limits.daily.used == 4


@pytest.mark.anyio
@pytest.mark.parametrize("llm_calls", [0, 1, 3])
async def test_daily_cap_counts_real_model_calls_on_success(llm_calls: int) -> None:
    app = create_app(settings(), engine=FakeEngine(llm_calls=llm_calls), configure_logging=False)
    async with client_for(app) as c:
        assert (await c.post("/v1/chat", json=chat_body())).status_code == 200
    assert app.state.limits.daily.used == llm_calls   # a short-circuit turn (0 calls) costs 0


@pytest.mark.anyio
@pytest.mark.parametrize("llm_calls", [0, 2, 5])
async def test_daily_cap_counts_model_calls_of_a_failed_turn(llm_calls: int) -> None:
    from ijoms_agent import engine as real_engine

    exc = real_engine.AgentUnavailable("timeout", TurnMeter(llm_calls=llm_calls))
    app = create_app(settings(), engine=FakeEngine(fail=exc), configure_logging=False)
    async with client_for(app) as c:
        assert_error(await c.post("/v1/chat", json=chat_body()), 503, "agent_unavailable")
    assert app.state.limits.daily.used == llm_calls


@pytest.mark.anyio
async def test_unknown_engine_failure_still_counts_one_call() -> None:
    app = create_app(settings(), engine=FakeEngine(fail=AgentDown("boom")), configure_logging=False)
    async with client_for(app) as c:
        assert_error(await c.post("/v1/chat", json=chat_body()), 503, "agent_unavailable")
    assert app.state.limits.daily.used == 1


@pytest.mark.anyio
async def test_engine_value_error_maps_to_bad_request() -> None:
    eng = FakeEngine(fail=ValueError("empty message"))
    app = create_app(settings(), engine=eng, configure_logging=False)
    async with client_for(app) as c:
        r = await c.post("/v1/chat", json=chat_body())
        assert_error(r, 400, "bad_request")
        assert "empty" not in r.text
        eng.fail = None
        assert (await c.post("/v1/chat", json=chat_body())).json()["meta"]["turn"] == 1
    assert app.state.limits.daily.used == 1          # only the good turn's one call


# ------------------------------------------------------------------ CORS and docs


@pytest.mark.anyio
async def test_cors_dev_allows_localhost(client: httpx.AsyncClient) -> None:
    r = await client.options("/v1/chat", headers={
        "Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    methods = r.headers["access-control-allow-methods"]
    assert all(m in methods for m in ("GET", "POST", "DELETE", "OPTIONS"))
    assert "content-type" in r.headers["access-control-allow-headers"].lower()
    r = await client.options(f"/v1/sessions/{SID}?business_id=demo", headers={
        "Origin": "http://localhost:3000", "Access-Control-Request-Method": "DELETE"})
    assert r.status_code == 200


@pytest.mark.anyio
async def test_cors_refuses_unknown_origin(client: httpx.AsyncClient) -> None:
    r = await client.options("/v1/chat", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers
    r = await client.post("/v1/chat", json=chat_body(), headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.anyio
async def test_cors_production_and_exposed_headers() -> None:
    s = settings(env="production", allowed_origins=("https://ijoms.example",),
                 rate_limit_session_per_min=1)
    app = create_app(s, engine=FakeEngine(), configure_logging=False)
    async with client_for(app) as c:
        r = await c.options("/v1/chat", headers={
            "Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"})
        assert r.status_code == 400
        ok = {"Origin": "https://ijoms.example"}
        assert (await c.post("/v1/chat", json=chat_body(), headers=ok)).status_code == 200
        r = await c.post("/v1/chat", json=chat_body(), headers=ok)
        assert r.status_code == 429
        # error answers carry CORS headers, and the browser may read Retry-After
        assert r.headers["access-control-allow-origin"] == "https://ijoms.example"
        assert "retry-after" in r.headers["access-control-expose-headers"].lower()
        # no docs in production
        assert (await c.get("/docs")).status_code == 404
        assert (await c.get("/openapi.json")).status_code == 404


@pytest.mark.anyio
async def test_docs_available_in_dev(client: httpx.AsyncClient) -> None:
    r = await client.get("/openapi.json")
    assert r.status_code == 200 and "/v1/chat" in r.json()["paths"]


# ------------------------------------------------------------------ sessions


@pytest.mark.anyio
async def test_reset_session(client: httpx.AsyncClient) -> None:
    await client.post("/v1/chat", json=chat_body())
    await client.post("/v1/chat", json=chat_body())
    r = await client.delete(f"/v1/sessions/{SID}?business_id=demo")
    assert r.status_code == 204 and r.content == b""
    assert (await client.post("/v1/chat", json=chat_body())).json()["meta"]["turn"] == 1
    assert (await client.delete(f"/v1/sessions/{SID}?business_id=demo")).status_code == 204
    assert_error(await client.delete("/v1/sessions/short?business_id=demo"), 400, "bad_request")


@pytest.mark.anyio
async def test_session_isolation_between_businesses(two_biz_dir: Path) -> None:
    app = create_app(settings(two_biz_dir), engine=FakeEngine(), configure_logging=False)
    async with client_for(app) as c:
        a1 = (await c.post("/v1/chat", json=chat_body(bid="demo"))).json()
        a2 = (await c.post("/v1/chat", json=chat_body(bid="demo"))).json()
        b1 = (await c.post("/v1/chat", json=chat_body(bid="demo2"))).json()
        assert (a1["meta"]["turn"], a2["meta"]["turn"], b1["meta"]["turn"]) == (1, 2, 1)
        assert a2["cards"][0]["sku"].startswith("GR-")
        assert b1["cards"][0]["sku"].startswith("ZB-")
        assert "Glow" not in b1["reply"]
        assert (await c.delete(f"/v1/sessions/{SID}?business_id=demo2")).status_code == 204
        assert (await c.post("/v1/chat", json=chat_body(bid="demo"))).json()["meta"]["turn"] == 3
    store = app.state.store
    demo_state = await store.get("demo", SID)
    assert demo_state is not None and all(t.text for t in demo_state.turns)
    assert await store.get("demo2", SID) is None


@pytest.mark.anyio
async def test_concurrent_requests_to_one_session_are_serialised() -> None:
    eng = FakeEngine(delay=0.05)
    app = create_app(settings(), engine=eng, configure_logging=False)
    results: list[httpx.Response] = []
    async with client_for(app) as c:
        async def send(i: int) -> None:
            results.append(await c.post("/v1/chat", json=chat_body(f"message {i}")))

        async with anyio.create_task_group() as tg:
            for i in range(4):
                tg.start_soon(send, i)
    assert all(r.status_code == 200 for r in results)
    assert sorted(r.json()["meta"]["turn"] for r in results) == [1, 2, 3, 4]
    assert eng.max_active == 1
    state = await app.state.store.get("demo", SID)
    assert state is not None and state.turn_count == 4 and len(state.turns) == 8


@pytest.mark.anyio
async def test_different_sessions_run_in_parallel() -> None:
    eng = FakeEngine(delay=0.05)
    app = create_app(settings(), engine=eng, configure_logging=False)
    async with client_for(app) as c:
        async def send(i: int) -> None:
            await c.post("/v1/chat", json=chat_body(sid=f"parallel_session_{i:06d}"))

        async with anyio.create_task_group() as tg:
            for i in range(3):
                tg.start_soon(send, i)
    assert eng.max_active == 3


# ------------------------------------------------------------------ log privacy


@pytest.mark.anyio
async def test_logs_hold_counts_not_text(caplog: pytest.LogCaptureFixture) -> None:
    secret = "My name is Chidinma Okafor, phone 08031234567, 12 Aba Road"
    eng = FakeEngine()
    app = create_app(settings(), engine=eng, configure_logging=False)
    caplog.set_level(logging.INFO, logger="ijoms_agent")
    async with client_for(app) as c:
        await c.post("/v1/chat", json=chat_body(secret))
        await c.delete(f"/v1/sessions/{SID}?business_id=demo")
        eng.fail = AgentDown(secret)
        await c.post("/v1/chat", json=chat_body(secret))
    fmt = JsonFormatter()
    lines = [fmt.format(r) for r in caplog.records]
    blob = "\n".join(lines)
    for leak in ("Chidinma", "08031234567", "Aba Road", "Welcome to", SID, IP):
        assert leak not in blob, leak
    assert '"event": "chat_turn"' in blob and '"llm_calls": 1' in blob
    assert '"tool_calls": ["search_products"]' in blob
    assert '"event": "chat_failed"' in blob and '"exc_type": "AgentDown"' in blob
    assert "/v1/sessions/{session_id}" in blob
