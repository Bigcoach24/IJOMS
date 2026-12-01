"""Phase 2/3 seams: turn events, ENABLE_* gated plugin routers and worker plugins, raw-body webhook
signatures, per-business limits, and the startup gate on channels.json modes."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import ijoms_agent.channels as channels_pkg
from ijoms_agent import channels_config as cc
from ijoms_agent import events, plugins, worker as worker_mod
from ijoms_agent.config import Settings, load_settings
from ijoms_agent.models import Business, SessionState, TurnResult
from ijoms_agent.ratelimit import Limits
from ijoms_agent.repos import InMemoryJobRepo
from ijoms_agent.service import MAX_BODY_BYTES, create_app
from ijoms_agent.webhooks import WEBHOOK_MAX_BODY_BYTES, signature_hex, verify_signature
from tests.test_service_api import FakeEngine, chat_body, client_for

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SECRET = "app-secret-for-tests"
MOD = "zz_seam_test_router"

ROUTER_SRC = f'''
import json
from fastapi import APIRouter, Request
from ijoms_agent.webhooks import WebhookRejected, raw_body, verify_signature

router = APIRouter()
SEEN = []

@router.post("/v1/channels/test/webhook")
async def hook(request: Request) -> dict:
    body = await raw_body(request)                      # exact bytes, before any parsing
    if not verify_signature(body, {SECRET!r}, request.headers.get("x-hub-signature-256"),
                            prefix="sha256="):
        raise WebhookRejected()
    SEEN.append(body)
    return {{"ok": True, "keys": sorted(json.loads(body))}}
'''


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def no_listeners() -> Iterator[None]:
    events.clear_turn_listeners()
    yield
    events.clear_turn_listeners()


@pytest.fixture()
def plugin_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A router module inside ijoms_agent.channels (via an extra package path), never on disk in
    the real package."""
    pkg_dir = tmp_path / "plugin_src"
    pkg_dir.mkdir()
    (pkg_dir / f"{MOD}.py").write_text(ROUTER_SRC, encoding="utf-8")
    (pkg_dir / "_private_helper.py").write_text("raise RuntimeError('must not be imported')\n",
                                                encoding="utf-8")
    monkeypatch.setattr(channels_pkg, "__path__", [*channels_pkg.__path__, str(pkg_dir)])
    name = f"ijoms_agent.channels.{MOD}"
    sys.modules.pop(name, None)
    importlib.invalidate_caches()
    yield name
    sys.modules.pop(name, None)


def _settings(data_dir: Path = FIXTURES / "businesses", **kw: Any) -> Settings:
    return Settings(data_dir=data_dir, **kw)


def _sig(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


# --------------------------------------------------------------------------- settings


def test_feature_flags_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ENABLE_WHATSAPP", "ENABLE_PAYSTACK", "ENABLE_REMINDERS"):
        monkeypatch.delenv(name, raising=False)
    s = load_settings()
    assert (s.enable_whatsapp, s.enable_paystack, s.enable_reminders) == (False, False, False)
    monkeypatch.setenv("ENABLE_WHATSAPP", "true")
    monkeypatch.setenv("ENABLE_PAYSTACK", "1")
    monkeypatch.setenv("ENABLE_REMINDERS", "yes")
    s = load_settings()
    assert (s.enable_whatsapp, s.enable_paystack, s.enable_reminders) == (True, True, True)


def test_feature_flag_mapping() -> None:
    assert plugins.feature_flag("ijoms_agent.channels.jobs") == "enable_whatsapp"
    assert plugins.feature_flag("ijoms_agent.payments.paystack") == "enable_paystack"
    assert plugins.feature_flag("ijoms_agent.reminders") == "enable_reminders"
    assert plugins.feature_flag("ijoms_agent.channelsx") is None
    assert plugins.feature_flag("some_test_plugin") is None
    for pkg in ("channels", "payments", "reminders"):
        mod = importlib.import_module(f"ijoms_agent.{pkg}")
        assert mod.__doc__ and "ENABLE_" in mod.__doc__


# --------------------------------------------------------------------------- routers


@pytest.mark.anyio
async def test_disabled_feature_router_is_not_imported_or_routed(plugin_module: str) -> None:
    app = create_app(_settings(), engine=FakeEngine(), configure_logging=False)
    assert plugin_module not in sys.modules
    async with client_for(app) as c:
        r = await c.post("/v1/channels/test/webhook", content=b"{}", headers={"x-hub-signature-256": _sig(b"{}")})
    assert r.status_code == 404


@pytest.mark.anyio
async def test_enabled_router_verifies_the_exact_raw_bytes(plugin_module: str) -> None:
    app = create_app(_settings(enable_whatsapp=True), engine=FakeEngine(), configure_logging=False)
    mod = sys.modules[plugin_module]
    assert "ijoms_agent.channels._private_helper" not in sys.modules
    # odd spacing, key order and an escaped character: re-serialising would change the bytes
    raw = b'{"z" :  1,\n "a":"caf\\u00e9"}'
    reserialised = json.dumps(json.loads(raw)).encode()
    assert raw != reserialised
    async with client_for(app) as c:
        ok = await c.post("/v1/channels/test/webhook", content=raw,
                          headers={"x-hub-signature-256": _sig(raw), "content-type": "application/json"})
        bad = await c.post("/v1/channels/test/webhook", content=raw,
                           headers={"x-hub-signature-256": _sig(reserialised)})
        missing = await c.post("/v1/channels/test/webhook", content=raw)
        tampered = await c.post("/v1/channels/test/webhook", content=raw + b" ",
                                headers={"x-hub-signature-256": _sig(raw)})
    assert ok.status_code == 200 and ok.json() == {"ok": True, "keys": ["a", "z"]}
    assert mod.SEEN == [raw]  # the handler saw exactly the bytes that were sent
    for r in (bad, missing, tampered):
        assert r.status_code == 401 and r.json()["error"]["code"] == "bad_request"
    assert len(mod.SEEN) == 1  # nothing processed on a bad signature


@pytest.mark.anyio
async def test_webhook_paths_get_a_larger_body_cap(plugin_module: str) -> None:
    app = create_app(_settings(enable_whatsapp=True), engine=FakeEngine(), configure_logging=False)
    big = json.dumps({"pad": "x" * (MAX_BODY_BYTES * 2)}).encode()
    huge = json.dumps({"pad": "x" * (WEBHOOK_MAX_BODY_BYTES + 10)}).encode()
    async with client_for(app) as c:
        r1 = await c.post("/v1/channels/test/webhook", content=big, headers={"x-hub-signature-256": _sig(big)})
        r2 = await c.post("/v1/channels/test/webhook", content=huge, headers={"x-hub-signature-256": _sig(huge)})
        r3 = await c.post("/v1/chat", content=big, headers={"content-type": "application/json"})
    assert r1.status_code == 200
    assert r2.status_code == 413 and r3.status_code == 413


def test_verify_signature_helper() -> None:
    body = b'{"event":"charge.success"}'
    s512 = signature_hex(body, "sk_test_x", "sha512")
    assert verify_signature(body, "sk_test_x", s512, algorithm="sha512")
    assert verify_signature(body, "sk_test_x", s512.upper(), algorithm="sha512")
    assert not verify_signature(body, "sk_test_y", s512, algorithm="sha512")
    assert not verify_signature(body, "", s512, algorithm="sha512")       # missing secret: closed
    assert not verify_signature(body, None, s512, algorithm="sha512")
    assert not verify_signature(body, "sk_test_x", None, algorithm="sha512")
    s256 = signature_hex(body, SECRET)
    assert verify_signature(body, SECRET, "sha256=" + s256, prefix="sha256=")
    assert not verify_signature(body, SECRET, s256, prefix="sha256=")     # prefix required
    with pytest.raises(ValueError):
        signature_hex(body, SECRET, "md5")


# --------------------------------------------------------------------------- worker plugins


def test_worker_plugins_are_gated_by_settings(plugin_module: str) -> None:
    calls: list[Any] = []
    w = worker_mod.Worker(InMemoryJobRepo())
    mod_src = sys.modules.get(plugin_module)
    assert mod_src is None
    loaded = worker_mod.load_plugins(w, (plugin_module,), settings=_settings())
    assert loaded == [] and plugin_module not in sys.modules
    mod = importlib.import_module(plugin_module)
    mod.register = lambda worker: calls.append(worker)  # type: ignore[attr-defined]
    loaded = worker_mod.load_plugins(w, (plugin_module,), settings=_settings(enable_whatsapp=True))
    assert loaded == [plugin_module] and calls == [w]
    # the default list loads nothing while every feature is off (and nothing exists yet)
    assert worker_mod.load_plugins(w, settings=_settings()) == []
    assert "ijoms_agent.payments.jobs" in worker_mod.PLUGIN_MODULES


# --------------------------------------------------------------------------- turn events


@pytest.mark.anyio
async def test_emit_with_no_listeners_does_nothing() -> None:
    b = Business(business_id="demo", brand_name="B", assistant_name="A", tone="t", description="d",
                 greeting="g", disclaimer="x", handover_contact_label="team")
    st = SessionState(business_id="demo", session_id="s" * 16)
    assert await events.emit_turn_complete(b, st, TurnResult(reply="hi", state=st)) == 0


@pytest.mark.anyio
async def test_service_emits_after_the_save_and_survives_bad_listeners() -> None:
    eng = FakeEngine()
    app = create_app(_settings(), engine=eng, configure_logging=False)
    seen: list[tuple[str, int, bool]] = []

    @events.add_turn_listener
    async def good(business: Business, state: SessionState, result: TurnResult) -> None:
        saved = await app.state.store.get(business.business_id, state.session_id)
        seen.append((business.business_id, state.turn_count, saved is not None and
                     saved.turn_count == state.turn_count and result.state is state))

    def broken_sync(*_: Any) -> None:
        raise RuntimeError("boom")

    async def slow(*_: Any) -> None:
        import anyio

        await anyio.sleep(10)

    events.add_turn_listener(broken_sync)
    events.add_turn_listener(good)  # registered once only
    events.add_turn_listener(slow)
    async with client_for(app) as c:
        r = await c.post("/v1/chat", json=chat_body())
    assert r.status_code == 200 and seen == [("demo", 1, True)]


@pytest.fixture(autouse=True)
def fast_listener_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    orig = events.emit_turn_complete
    params = inspect.signature(orig).parameters
    assert "timeout_s" in params

    async def quick(business: Business, state: SessionState, result: TurnResult, *,
                    timeout_s: float = 0.2) -> int:
        return await orig(business, state, result, timeout_s=timeout_s)

    monkeypatch.setattr(events, "emit_turn_complete", quick)


@pytest.mark.anyio
async def test_no_emit_when_the_turn_failed() -> None:
    seen: list[Any] = []
    events.add_turn_listener(lambda *a: seen.append(a))
    app = create_app(_settings(), engine=FakeEngine(fail=RuntimeError("x")), configure_logging=False)
    async with client_for(app) as c:
        r = await c.post("/v1/chat", json=chat_body())
    assert r.status_code == 503 and seen == []
    events.remove_turn_listener(print)  # removing an unknown listener is harmless


# --------------------------------------------------------------------------- per-business limits


@pytest.fixture()
def two_biz(tmp_path: Path) -> Path:
    shutil.copytree(FIXTURES / "businesses" / "demo", tmp_path / "demo")
    shutil.copytree(FIXTURES / "demo2", tmp_path / "demo2")
    return tmp_path


def _limits(root: Path, bid: str, **lim: int) -> None:
    (root / bid / "channels.json").write_text(json.dumps({"mode": "demo", "limits": lim}), encoding="utf-8")


@pytest.mark.anyio
async def test_per_business_rate_limit_from_channels_json(two_biz: Path) -> None:
    _limits(two_biz, "demo", rate_limit_per_min=2)
    app = create_app(_settings(two_biz), engine=FakeEngine(), configure_logging=False)
    codes = []
    for i in range(3):
        async with client_for(app, ip=f"198.51.100.{i}") as c:
            codes.append((await c.post("/v1/chat", json=chat_body(sid=f"session_rate_limit_{i:04d}"))).status_code)
    async with client_for(app, ip="198.51.100.9") as c:
        other = await c.post("/v1/chat", json=chat_body(bid="demo2"))
    assert codes == [200, 200, 429] and other.status_code == 200


@pytest.mark.anyio
async def test_per_business_daily_cap_from_channels_json(two_biz: Path) -> None:
    _limits(two_biz, "demo", daily_ai_call_cap=3)
    app = create_app(_settings(two_biz), engine=FakeEngine(llm_calls=2), configure_logging=False)
    async with client_for(app) as c:
        r = [await c.post("/v1/chat", json=chat_body(sid=f"session_daily_cap_{i:04d}")) for i in range(3)]
        other = await c.post("/v1/chat", json=chat_body(bid="demo2", sid="session_daily_cap_9999"))
    assert [x.status_code for x in r] == [200, 200, 503]
    assert r[2].json()["error"]["code"] == "daily_cap_reached" and "Retry-After" in r[2].headers
    assert other.status_code == 200
    assert app.state.limits.daily.used == 6 and app.state.limits.daily_for("demo").used == 4


def test_limits_without_business_resolver_allow_everything() -> None:
    lim = Limits(10, 10, 5)
    assert lim.check_business("demo").allowed and lim.daily_for("demo") is None
    lim.add_ai_calls("demo", 5)
    assert lim.cap_reached("demo") is lim.daily


def test_effective_limits_feed_the_limiter(two_biz: Path) -> None:
    _limits(two_biz, "demo", rate_limit_per_min=1, daily_ai_call_cap=7)
    s = _settings(two_biz, daily_ai_call_cap=100)
    lim = Limits(10, 10, 100, business_limits=lambda b: cc.effective_limits(b, s, data_dir=two_biz))
    assert lim.daily_for("demo").cap == 7 and lim.daily_for("demo2").cap == 100
    assert lim.check_business("demo").allowed and not lim.check_business("demo").allowed
    assert lim.check_business("demo2").allowed


# --------------------------------------------------------------------------- startup gate


def test_startup_refuses_a_misconfigured_live_business(two_biz: Path) -> None:
    (two_biz / "demo2" / "channels.json").write_text(json.dumps({"mode": "live"}), encoding="utf-8")
    with pytest.raises(cc.StartupRefused) as e:
        create_app(_settings(two_biz), engine=FakeEngine(), configure_logging=False)
    msg = str(e.value)
    assert "refuses to start" in msg and "demo2" in msg and "mode live but not ready" in msg


def test_startup_refuses_a_live_key_in_test_mode(two_biz: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (two_biz / "demo" / "channels.json").write_text(json.dumps({"mode": "test"}), encoding="utf-8")
    monkeypatch.setenv("PAYSTACK_SECRET__DEMO", "sk_live_NOTREAL123")
    with pytest.raises(cc.StartupRefused) as e:
        create_app(_settings(two_biz), engine=FakeEngine(), configure_logging=False)
    assert "LIVE key" in str(e.value) and "sk_live_NOTREAL123" not in str(e.value)
    monkeypatch.setenv("PAYSTACK_SECRET__DEMO", "sk_test_NOTREAL123")
    create_app(_settings(two_biz), engine=FakeEngine(), configure_logging=False)  # starts


def test_startup_refuses_an_invalid_channels_file(two_biz: Path) -> None:
    (two_biz / "demo" / "channels.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(cc.StartupRefused):
        create_app(_settings(two_biz), engine=FakeEngine(), configure_logging=False)


@pytest.mark.anyio
async def test_worker_refuses_a_misconfigured_live_business(two_biz: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_mod, "setup_logging", lambda *_: None)  # keep global logging as is
    (two_biz / "demo" / "channels.json").write_text(json.dumps({"mode": "live"}), encoding="utf-8")
    s = _settings(two_biz, store="postgres", database_url="postgresql://nobody@127.0.0.1:1/none")
    assert await worker_mod.amain(s) == 2


def test_dockerfile_ships_migrations_and_fly_documents_release_command() -> None:
    agent = Path(__file__).resolve().parent.parent
    docker = (agent / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY migrations ./migrations" in docker
    assert "migrations" not in (agent / ".dockerignore").read_text(encoding="utf-8").split()
    fly = (agent / "fly.toml").read_text(encoding="utf-8")
    assert '#     release_command = "python -m ijoms_agent.db migrate"' in fly
    assert "\nrelease_command" not in fly and "\n[deploy]" not in fly  # documented, not enabled
