"""channels.json models, secrets resolver, readiness checks, startup gate and per-business limits."""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

import pytest

from ijoms_agent import channels_config as cc
from ijoms_agent.config import Settings

AGENT = Path(__file__).resolve().parent.parent
FIXTURES = AGENT / "tests" / "fixtures"
TEMPLATE = AGENT / "templates" / "channels.json"

TEST_KEY = "sk_test_SECRETVALUE123456"
LIVE_KEY = "sk_live_SECRETVALUE654321"
WA_TOKEN = "EAAG-whatsapp-SECRET-token"
APP_SECRET = "app-SECRET-xyz"
VERIFY = "verify-SECRET-abc"
SECRET_VALUES = (TEST_KEY, LIVE_KEY, WA_TOKEN, APP_SECRET, VERIFY)


def _env(bid: str = "demo", key: str = TEST_KEY, **extra: str) -> dict[str, str]:
    sfx = cc.env_suffix(bid)
    env = {f"PAYSTACK_SECRET__{sfx}": key, f"WHATSAPP_TOKEN__{sfx}": WA_TOKEN,
           "WHATSAPP_APP_SECRET": APP_SECRET, "WHATSAPP_VERIFY_TOKEN": VERIFY}
    env.update(extra)
    return env


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    root = tmp_path / "businesses"
    shutil.copytree(FIXTURES / "businesses" / "demo", root / "demo")
    shutil.copytree(FIXTURES / "demo2", root / "demo2")
    _png_images(root)
    return root


def _template() -> dict:
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def _write(root: Path, bid: str, data: dict) -> None:
    (root / bid / "channels.json").write_text(json.dumps(data), encoding="utf-8")


def _add_policy_texts(root: Path, bid: str) -> None:
    p = root / bid / "policies.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data["consent_text"] = "Reply YES to get a reminder when it may be time to restock."
    data["privacy_text"] = "We keep your number only to serve your order. Reply STOP any time."
    p.write_text(json.dumps(data), encoding="utf-8")


def _live_ready(root: Path, bid: str = "demo", approved: bool = True) -> dict:
    data = _template()
    data["mode"] = "live"
    if approved:
        data["live_approved_by"] = "Ada Owner"
        data["live_approved_at"] = "2026-11-30T10:00:00Z"
    _write(root, bid, data)
    _add_policy_texts(root, bid)
    return data


# --------------------------------------------------------------------------- models and loader


def test_absent_file_is_demo(data_dir: Path) -> None:
    cfg = cc.load_channels("demo", data_dir)
    assert cfg.mode == "demo"
    assert cfg == cc.skeleton()


def test_template_is_valid_test_mode_without_secrets() -> None:
    cfg = cc.ChannelsConfig.model_validate(_template())
    assert cfg.mode == "test"
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "sk_" not in text and "token" not in text.lower()


def test_extra_fields_forbidden(data_dir: Path) -> None:
    data = _template()
    data["paystack"]["secret_key"] = "sk_test_x"
    _write(data_dir, "demo", data)
    with pytest.raises(cc.ChannelsConfigError, match="secret_key"):
        cc.load_channels("demo", data_dir)


@pytest.mark.parametrize("path,value", [
    (("mode",), "production"),
    (("whatsapp", "test_recipients"), ["08031234567"]),
    (("whatsapp", "test_recipients"), ["+2348000000001", "+2348000000001"]),
    (("reminders", "quiet_hours"), ["9pm", "08:00"]),
    (("paystack", "callback_url"), "http://insecure.example.com"),
    (("handover", "email"), "not-an-email"),
    (("limits", "daily_ai_call_cap"), 0),
])
def test_invalid_values_rejected(data_dir: Path, path: tuple, value: object) -> None:
    data = _template()
    target = data
    for k in path[:-1]:
        target = target[k]
    target[path[-1]] = value
    _write(data_dir, "demo", data)
    with pytest.raises(cc.ChannelsConfigError):
        cc.load_channels("demo", data_dir)


def test_bad_json_and_bad_id(data_dir: Path) -> None:
    (data_dir / "demo" / "channels.json").write_text("{nope", encoding="utf-8")
    with pytest.raises(cc.ChannelsConfigError, match="cannot read JSON"):
        cc.load_channels("demo", data_dir)
    with pytest.raises(cc.ChannelsConfigError):
        cc.load_channels("../demo", data_dir)


def test_save_round_trip(data_dir: Path) -> None:
    cfg = cc.ChannelsConfig.model_validate(_template())
    cc.save_channels("demo", cfg, data_dir)
    assert cc.load_channels("demo", data_dir) == cfg
    assert not list((data_dir / "demo").glob(".channels-*"))


# --------------------------------------------------------------------------- secrets


def test_secret_names_per_business() -> None:
    assert cc.whatsapp_token_env("glow-ng") == "WHATSAPP_TOKEN__GLOW_NG"
    assert cc.paystack_secret_env("demo2") == "PAYSTACK_SECRET__DEMO2"


def test_resolve_and_masked_repr() -> None:
    sec = cc.resolve_secrets("demo", None, _env())
    assert sec.whatsapp_token.get_secret_value() == WA_TOKEN
    assert sec.paystack_key_kind == "test"
    for text in (repr(sec), str(sec), f"{sec}", repr(sec.paystack_secret), str(sec.whatsapp_token)):
        for s in SECRET_VALUES:
            assert s not in text
    assert "**********" in repr(sec) and "[test]" in repr(sec)
    assert "<missing>" in repr(cc.resolve_secrets("demo", None, {}))


def test_isolation_never_resolves_another_business() -> None:
    env = {"PAYSTACK_SECRET__DEMO2": LIVE_KEY, "WHATSAPP_TOKEN__DEMO2": WA_TOKEN}
    sec = cc.resolve_secrets("demo", None, env)
    assert sec.paystack_secret is None and sec.whatsapp_token is None
    both = {**_env("demo"), "PAYSTACK_SECRET__DEMO2": LIVE_KEY}
    assert cc.resolve_secrets("demo", None, both).paystack_key_kind == "test"
    assert cc.resolve_secrets("demo2", None, both).paystack_key_kind == "live"
    assert cc.resolve_secrets("demo2", None, both).whatsapp_token is None


def test_shared_paystack_only_with_subaccount() -> None:
    env = {"PAYSTACK_SECRET": TEST_KEY}
    assert cc.resolve_secrets("demo", cc.ChannelsConfig(), env).paystack_secret is None
    cfg = cc.ChannelsConfig.model_validate({"paystack": {"enabled": True, "subaccount": "ACCT_1"}})
    sec = cc.resolve_secrets("demo", cfg, env)
    assert sec.paystack_key_kind == "test" and sec.paystack_source == "PAYSTACK_SECRET"
    own = cc.resolve_secrets("demo", cfg, {**env, "PAYSTACK_SECRET__DEMO": LIVE_KEY})
    assert own.paystack_key_kind == "live"


# --------------------------------------------------------------------------- readiness checks


def _check(report: cc.ReadinessReport, name: str) -> cc.Check:
    c = report.get(name)
    assert c is not None, f"no check {name!r}: {[x.name for x in report.checks]}"
    return c


def test_live_all_pass(data_dir: Path) -> None:
    _live_ready(data_dir)
    r = cc.validate_business("demo", data_dir=data_dir, environ=_env(key=LIVE_KEY))
    assert r.target == "live" and r.ok, r.render()
    assert "READY for live" in r.render()


def test_test_all_pass(data_dir: Path) -> None:
    _write(data_dir, "demo", _template())
    r = cc.validate_business("demo", data_dir=data_dir, environ=_env())
    assert r.target == "test" and r.ok, r.render()
    assert r.get("live approval") is None and r.get("consent text") is None


def test_demo_defaults_to_live_target_and_fails_with_fixes(data_dir: Path) -> None:
    r = cc.validate_business("demo", data_dir=data_dir, environ={})
    assert r.mode == "demo" and r.target == "live" and not r.ok
    for c in r.failed:
        assert c.fix, c.name


@pytest.mark.parametrize("target,key,ok", [
    ("live", LIVE_KEY, True), ("live", TEST_KEY, False), ("live", "", False),
    ("test", TEST_KEY, True), ("test", LIVE_KEY, False), ("test", "pk_weird", False),
])
def test_paystack_key_check(data_dir: Path, target: str, key: str, ok: bool) -> None:
    _live_ready(data_dir)
    env = _env(key=key) if key else {k: v for k, v in _env().items() if "PAYSTACK" not in k}
    c = _check(cc.validate_business("demo", target=target, data_dir=data_dir, environ=env), "paystack key")
    assert c.ok is ok
    if not ok:
        assert "PAYSTACK_SECRET__DEMO" in c.fix
        assert key not in c.detail + c.fix or not key


def test_paystack_disabled_needs_no_key(data_dir: Path) -> None:
    data = _template()
    data["paystack"]["enabled"] = False
    _write(data_dir, "demo", data)
    assert _check(cc.validate_business("demo", data_dir=data_dir, environ={}), "paystack key").ok


def test_whatsapp_secret_checks(data_dir: Path) -> None:
    _write(data_dir, "demo", _template())
    r = cc.validate_business("demo", data_dir=data_dir, environ={"PAYSTACK_SECRET__DEMO": TEST_KEY})
    for name in ("whatsapp token", "whatsapp app secret", "whatsapp verify token"):
        assert not _check(r, name).ok
    assert "WHATSAPP_TOKEN__DEMO" in _check(r, "whatsapp token").fix
    r = cc.validate_business("demo", data_dir=data_dir, environ=_env())
    assert all(_check(r, n).ok for n in ("whatsapp token", "whatsapp app secret", "whatsapp verify token"))


def test_templates_check(data_dir: Path) -> None:
    data = _template()
    data["whatsapp"]["templates"]["reorder_reminder"] = None
    data["whatsapp"]["templates"]["order_paid"] = ""
    _write(data_dir, "demo", data)
    c = _check(cc.validate_business("demo", data_dir=data_dir, environ=_env()), "templates named")
    assert not c.ok and "reorder_reminder" in c.fix and "order_paid" in c.fix


def test_handover_check(data_dir: Path) -> None:
    data = _template()
    data["handover"] = {"whatsapp_notify_e164": None, "email": None}
    _write(data_dir, "demo", data)
    assert not _check(cc.validate_business("demo", data_dir=data_dir, environ=_env()), "handover contact").ok
    data["handover"]["email"] = "owner@example.com"
    _write(data_dir, "demo", data)
    assert _check(cc.validate_business("demo", data_dir=data_dir, environ=_env()), "handover contact").ok


def test_consent_and_privacy_text_check(data_dir: Path) -> None:
    data = _template()
    data["mode"] = "live"
    _write(data_dir, "demo", data)
    r = cc.validate_business("demo", data_dir=data_dir, environ=_env(key=LIVE_KEY))
    for name, fld in (("consent text", "consent_text"), ("privacy text", "privacy_text")):
        c = _check(r, name)
        assert not c.ok and fld in c.detail and fld in c.fix
    _add_policy_texts(data_dir, "demo")
    r = cc.validate_business("demo", data_dir=data_dir, environ=_env(key=LIVE_KEY))
    assert _check(r, "consent text").ok and _check(r, "privacy text").ok


def test_test_recipients_check(data_dir: Path) -> None:
    data = _template()
    data["whatsapp"]["test_recipients"] = []
    _write(data_dir, "demo", data)
    c = _check(cc.validate_business("demo", data_dir=data_dir, environ=_env()), "test recipients")
    assert not c.ok and "test_recipients" in c.fix


def test_live_approval_check(data_dir: Path) -> None:
    _live_ready(data_dir, approved=False)
    r = cc.validate_business("demo", data_dir=data_dir, environ=_env(key=LIVE_KEY))
    c = _check(r, "live approval")
    assert not c.ok and "set-mode demo live --approved-by" in c.fix
    assert r.ok_except("live approval")


def test_phone_number_id_unique_and_required(data_dir: Path) -> None:
    _write(data_dir, "demo", _template())
    _write(data_dir, "demo2", _template())  # same placeholder id
    c = _check(cc.validate_business("demo", data_dir=data_dir, environ=_env()), "phone_number_id unique")
    assert not c.ok and "demo2" in c.detail
    other = _template()
    other["whatsapp"]["phone_number_id"] = "999"
    _write(data_dir, "demo2", other)
    assert _check(cc.validate_business("demo", data_dir=data_dir, environ=_env()), "phone_number_id unique").ok
    empty = _template()
    empty["whatsapp"]["phone_number_id"] = None
    _write(data_dir, "demo", empty)
    c = _check(cc.validate_business("demo", data_dir=data_dir, environ=_env()), "phone_number_id unique")
    assert not c.ok and "empty" in c.detail


def test_secret_name_collision_check(data_dir: Path) -> None:
    shutil.copytree(data_dir / "demo", data_dir / "glow-ng")
    shutil.copytree(data_dir / "demo", data_dir / "glow_ng")
    c = _check(cc.validate_business("glow-ng", data_dir=data_dir, environ={}), "secret names unique")
    assert not c.ok and "glow_ng" in c.detail
    assert _check(cc.validate_business("demo", data_dir=data_dir, environ={}), "secret names unique").ok


def test_invalid_channels_file_is_a_failed_check(data_dir: Path) -> None:
    (data_dir / "demo" / "channels.json").write_text('{"mode": "nope"}', encoding="utf-8")
    r = cc.validate_business("demo", data_dir=data_dir, environ={})
    assert not r.ok and not _check(r, "channels.json valid").ok


# --------------------------------------------------------------------------- startup gate


def test_demo_always_startable(data_dir: Path) -> None:
    assert cc.assert_startable("demo", data_dir=data_dir, environ={"PAYSTACK_SECRET__DEMO": LIVE_KEY}).mode == "demo"


def test_test_mode_refuses_live_key(data_dir: Path) -> None:
    _write(data_dir, "demo", _template())
    with pytest.raises(cc.StartupRefused, match="LIVE key"):
        cc.assert_startable("demo", data_dir=data_dir, environ=_env(key=LIVE_KEY))
    assert cc.assert_startable("demo", data_dir=data_dir, environ=_env(key=TEST_KEY)).mode == "test"


def test_test_mode_refuses_shared_live_key(data_dir: Path) -> None:
    data = _template()
    data["paystack"]["subaccount"] = "ACCT_1"
    _write(data_dir, "demo", data)
    env = {k: v for k, v in _env().items() if "PAYSTACK" not in k} | {"PAYSTACK_SECRET": LIVE_KEY}
    with pytest.raises(cc.StartupRefused):
        cc.assert_startable("demo", data_dir=data_dir, environ=env)


def test_live_mode_refuses_test_key(data_dir: Path) -> None:
    _live_ready(data_dir)
    with pytest.raises(cc.StartupRefused, match="TEST key"):
        cc.assert_startable("demo", data_dir=data_dir, environ=_env(key=TEST_KEY))
    assert cc.assert_startable("demo", data_dir=data_dir, environ=_env(key=LIVE_KEY)).mode == "live"


def test_live_mode_refuses_when_not_ready(data_dir: Path) -> None:
    _live_ready(data_dir, approved=False)
    with pytest.raises(cc.StartupRefused, match="live approval"):
        cc.assert_startable("demo", data_dir=data_dir, environ=_env(key=LIVE_KEY))


def test_assert_all_startable(data_dir: Path) -> None:
    _write(data_dir, "demo", _template())
    with pytest.raises(cc.StartupRefused):
        cc.assert_all_startable(data_dir, _env(key=LIVE_KEY))
    assert set(cc.assert_all_startable(data_dir, _env())) == {"demo", "demo2"}


def test_secrets_never_in_logs_or_messages(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    lg = logging.getLogger("ijoms_agent")
    lg.addHandler(caplog.handler)
    old = lg.level
    lg.setLevel(logging.DEBUG)
    try:
        _live_ready(data_dir)
        env = _env(key=TEST_KEY)
        cc.validate_business("demo", data_dir=data_dir, environ=env)
        with pytest.raises(cc.StartupRefused) as exc:
            cc.assert_startable("demo", data_dir=data_dir, environ=env)
        cc.save_channels("demo", cc.load_channels("demo", data_dir), data_dir)
    finally:
        lg.removeHandler(caplog.handler)
        lg.setLevel(old)
    assert caplog.records
    blob = str(exc.value) + "".join(
        r.getMessage() + repr(getattr(r, "fields", "")) for r in caplog.records)
    report = cc.validate_business("demo", data_dir=data_dir, environ=env).render()
    for s in SECRET_VALUES:
        assert s not in blob and s not in report


# --------------------------------------------------------------------------- limits


def test_effective_limits_default_and_override(data_dir: Path) -> None:
    settings = Settings(daily_ai_call_cap=800, data_dir=data_dir)
    lim = cc.effective_limits("demo", settings, environ={})
    assert lim == cc.EffectiveLimits(800, cc.DEFAULT_BUSINESS_RATE_LIMIT_PER_MIN)
    assert cc.effective_limits("demo", settings, environ={"BUSINESS_RATE_LIMIT_PER_MIN": "15"}).rate_limit_per_min == 15
    _write(data_dir, "demo", _template())  # limits 300 / 30
    assert cc.effective_limits("demo", settings, environ={}) == cc.EffectiveLimits(300, 30)
    data = _template()
    data["limits"] = {"daily_ai_call_cap": 50}
    _write(data_dir, "demo", data)
    assert cc.effective_limits("demo", settings, environ={}) == cc.EffectiveLimits(50, 60)
    assert cc.effective_limits("demo2", settings, environ={}).daily_ai_call_cap == 800


def _png_images(root: Path) -> None:
    """The fixtures use SVG drawings (fine on the website); WhatsApp readiness needs JPEG/PNG."""
    for products in root.glob("*/products.json"):
        data = json.loads(products.read_text(encoding="utf-8"))
        for p in data:
            if p.get("image"):
                p["image"] = p["image"].rsplit(".", 1)[0] + ".png"
        products.write_text(json.dumps(data), encoding="utf-8")
