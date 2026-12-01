"""Offline tests for models, config and the JSON catalogue repo."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from ijoms_agent.catalogue import CatalogueError, JsonCatalogueRepo
from ijoms_agent.config import Settings, load_settings
from ijoms_agent.models import (
    ChatRequest,
    ChatResponse,
    CustomerDetails,
    OrderView,
    Product,
    SessionState,
    normalise_ng_phone,
)

AGENT = Path(__file__).resolve().parent.parent
DEMO_DIR = Path(__file__).resolve().parent / "fixtures" / "businesses"  # copy of the sample brand: the client may replace agent/data
FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture()
def repo() -> JsonCatalogueRepo:
    return JsonCatalogueRepo(DEMO_DIR)


@pytest.fixture()
def two_biz(tmp_path: Path) -> JsonCatalogueRepo:
    shutil.copytree(DEMO_DIR / "demo", tmp_path / "demo")
    shutil.copytree(FIXTURES / "demo2", tmp_path / "demo2")
    return JsonCatalogueRepo(tmp_path)


# ------------------------------------------------------------------ phone
@pytest.mark.parametrize(
    "raw",
    ["08031234567", "0803 123 4567", "+2348031234567", "2348031234567", "+234 803-123-4567",
     "+2340803 123 4567", "(0803) 123 4567"],
)
def test_phone_normalises(raw: str) -> None:
    assert normalise_ng_phone(raw) == "+2348031234567"


@pytest.mark.parametrize(
    "raw", ["", "12345", "0803123456", "080312345678", "+1 415 555 2671", "abcdefghijk", "0603 123 4567", "+23480312"]
)
def test_phone_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        normalise_ng_phone(raw)


def test_customer_phone_validated() -> None:
    assert CustomerDetails(phone="07012345678").phone == "+2347012345678"
    with pytest.raises(ValidationError):
        CustomerDetails(phone="123")


# ------------------------------------------------------------------ model validators
def _product(**kw):  # type: ignore[no-untyped-def]
    base = dict(business_id="demo", sku="AB-1", name="X", category="c", price_ngn=100)
    base.update(kw)
    return Product(**base)


def test_sku_validation() -> None:
    _product()
    for bad in ["ab-1", "A", "has space", "A/B", ""]:
        with pytest.raises(ValidationError):
            _product(sku=bad)
    with pytest.raises(ValidationError):
        _product(pairs_with=["bad sku"])


def test_price_must_be_nonnegative_int() -> None:
    assert _product(price_ngn=0).price_ngn == 0
    assert _product(price_ngn=None).price_ngn is None
    with pytest.raises(ValidationError):
        _product(price_ngn=-1)
    with pytest.raises(ValidationError):
        _product(price_ngn=12.5)


def test_extra_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        _product(surprise=1)


def test_chat_request_rules() -> None:
    ok = dict(business_id="demo", session_id="a" * 16, message="hi")
    ChatRequest(**ok)
    for patch in [
        {"message": ""}, {"message": "x" * 801}, {"session_id": "short"}, {"session_id": "a" * 65},
        {"session_id": "bad id with spaces!!"}, {"business_id": "../x"}, {"business_id": "Demo"},
    ]:
        with pytest.raises(ValidationError):
            ChatRequest(**{**ok, **patch})
    assert len(ChatRequest(**{**ok, "message": "x" * 800}).message) == 800


def test_session_state_keeps_last_12_turns() -> None:
    s = SessionState(business_id="demo", session_id="s" * 16)
    for i in range(30):
        s.add_turn("user", str(i))
    assert len(s.turns) == 12 and s.turns[-1].text == "29"


def test_response_contract_keys() -> None:
    r = ChatResponse(session_id="s" * 16, reply="hi", meta={"turn": 1, "latency_ms": 5})
    assert set(r.model_dump()) == {
        "session_id", "reply", "stage", "cards", "quick_replies", "order", "handover",
        "safety_notice", "simulated", "meta", "reminder_preview",
    }
    assert r.simulated is True and r.stage == "enquiry" and r.order is None
    assert r.reminder_preview is None
    o = OrderView(status="collecting")
    assert set(o.model_dump()) == {
        "status", "items", "subtotal_ngn", "delivery_fee_ngn", "total_ngn", "customer", "missing",
        "simulated_order_id", "simulated", "notice",
    }
    assert "No order was placed" in o.notice
    with pytest.raises(ValidationError):
        ChatResponse(session_id="s" * 16, reply="x", quick_replies=list("abcde"), meta={"turn": 1, "latency_ms": 1})


# ------------------------------------------------------------------ config
def test_config_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ["GOOGLE_API_KEY", "APP_ENV", "ALLOWED_ORIGINS", "DAILY_AI_CALL_CAP", "ENABLE_DOCS", "MAX_LLM_CALLS"]:
        monkeypatch.delenv(k, raising=False)
    s = load_settings()
    assert s.max_llm_calls == 6 and s.daily_ai_call_cap == 800 and s.rate_limit_ip_per_min == 20
    assert s.rate_limit_session_per_min == 12 and s.max_message_chars == 800 and s.history_turns == 12
    assert s.session_ttl_s == 7200 and not s.has_api_key and s.enable_docs
    assert "http://localhost:3000" in s.cors_origins
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://a.example/, https://b.example")
    monkeypatch.setenv("DAILY_AI_CALL_CAP", "oops")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-test-value")
    p = load_settings()
    assert p.cors_origins == ("https://a.example", "https://b.example")
    assert p.daily_ai_call_cap == 800 and not p.enable_docs and p.has_api_key


def test_secret_not_in_repr() -> None:
    s = Settings(google_api_key="fake-test-value")
    assert "fake-test-value" not in repr(s) and "fake-test-value" not in str(s)


# ------------------------------------------------------------------ sample data
def test_demo_loads(repo: JsonCatalogueRepo) -> None:
    repo.validate_all()
    b = repo.get_business("demo")
    assert b and b.placeholder and b.brand_name == "Glow Demo Naturals" and b.assistant_name == "Ada"
    products = repo.list_products("demo")
    assert len(products) == 9
    assert len(repo.faqs("demo")) == 16
    d = repo.delivery("demo")
    assert [z.city for z in d.zones] == ["Port Harcourt", "Oyigbo", "Lagos", "Abuja"]
    assert d.zone_for("  port harcourt ").fee_ngn == 2500  # type: ignore[union-attr]
    assert d.zone_for("Kano") is None and d.not_covered_text
    assert repo.policies("demo").medical_referral_text
    cats = {p.category for p in products}
    assert {"cleanser", "toner", "serum", "moisturiser", "sunscreen", "body", "bundle"} <= cats


def test_unknown_business(repo: JsonCatalogueRepo) -> None:
    assert repo.get_business("nope") is None
    with pytest.raises(KeyError):
        repo.list_products("nope")
    assert repo.get_product("demo", "NOPE-1") is None


def test_cache_returns_same_data(repo: JsonCatalogueRepo) -> None:
    assert repo.delivery("demo") is repo.delivery("demo")


# ------------------------------------------------------------------ isolation
def test_isolation_between_businesses(two_biz: JsonCatalogueRepo) -> None:
    two_biz.validate_all()
    assert two_biz.business_ids() == ["demo", "demo2"]
    demo_skus = {p.sku for p in two_biz.list_products("demo")}
    z_skus = {p.sku for p in two_biz.list_products("demo2")}
    assert demo_skus.isdisjoint(z_skus) and z_skus == {"ZB-MOSSGEL-40"}
    assert two_biz.get_product("demo", "ZB-MOSSGEL-40") is None
    assert two_biz.get_product("demo2", "GR-SERUM-30") is None
    assert two_biz.get_business("demo2").brand_name == "Zeta Test Botanicals"  # type: ignore[union-attr]
    assert {z.city for z in two_biz.delivery("demo2").zones} == {"Enugu"}
    assert all(f.business_id == "demo2" for f in two_biz.faqs("demo2"))
    assert all(p.business_id == "demo" for p in two_biz.list_products("demo"))


def test_fixture_lives_outside_data() -> None:
    assert not (AGENT / "data" / "businesses" / "demo2").exists()
    assert "demo2" in JsonCatalogueRepo(FIXTURES).business_ids()
    assert JsonCatalogueRepo(DEMO_DIR).business_ids() == ["demo"]


# ------------------------------------------------------------------ traversal
@pytest.mark.parametrize(
    "bad", ["..", "../demo", "demo/..", "/etc", "C:\\Windows", "demo\\..\\demo2", "", ".", "DEMO", "de mo", "demo\x00"]
)
def test_traversal_blocked(two_biz: JsonCatalogueRepo, bad: str) -> None:
    assert two_biz.get_business(bad) is None
    with pytest.raises(KeyError):
        two_biz.list_products(bad)


def test_symlink_escape_blocked(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    shutil.copytree(DEMO_DIR / "demo", outside / "evil")
    root = tmp_path / "root"
    root.mkdir()
    try:
        (root / "evil").symlink_to(outside / "evil", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this machine")
    assert JsonCatalogueRepo(root).get_business("evil") is None


# ------------------------------------------------------------------ bad data
def _copy_demo(tmp_path: Path) -> Path:
    shutil.copytree(DEMO_DIR / "demo", tmp_path / "demo")
    return tmp_path


def _edit(tmp_path: Path, name: str, fn) -> None:  # type: ignore[no-untyped-def]
    p = tmp_path / "demo" / name
    data = json.loads(p.read_text(encoding="utf-8"))
    fn(data)
    p.write_text(json.dumps(data), encoding="utf-8")


def test_bad_json_syntax(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    (root / "demo" / "faqs.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(CatalogueError, match="faqs.json"):
        JsonCatalogueRepo(root).get_business("demo")


def test_missing_file(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    (root / "demo" / "delivery.json").unlink()
    with pytest.raises(CatalogueError, match="delivery.json"):
        JsonCatalogueRepo(root).validate_all()


def test_negative_price_rejected(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    _edit(root, "products.json", lambda d: d[0].update(price_ngn=-5))
    with pytest.raises(CatalogueError, match="products.json"):
        JsonCatalogueRepo(root).list_products("demo")


def test_duplicate_sku_rejected(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    _edit(root, "products.json", lambda d: d.append(dict(d[0])))
    with pytest.raises(CatalogueError, match="duplicate SKU"):
        JsonCatalogueRepo(root).validate_all()


def test_dangling_sku_reference_rejected(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    _edit(root, "products.json", lambda d: d[0].update(pairs_with=["GHOST-9"]))
    with pytest.raises(CatalogueError, match="unknown SKU"):
        JsonCatalogueRepo(root).validate_all()


def test_record_from_other_business_rejected(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    _edit(root, "products.json", lambda d: d[0].update(business_id="demo2"))
    with pytest.raises(CatalogueError, match="another business"):
        JsonCatalogueRepo(root).validate_all()


def test_folder_name_must_match_business_id(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    _edit(root, "business.json", lambda d: d.update(business_id="other"))
    with pytest.raises(CatalogueError, match="folder name"):
        JsonCatalogueRepo(root).validate_all()


def test_unknown_field_rejected(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    _edit(root, "business.json", lambda d: d.update(secret_note="x"))
    with pytest.raises(CatalogueError, match="business.json"):
        JsonCatalogueRepo(root).validate_all()


def test_empty_data_dir_fails(tmp_path: Path) -> None:
    with pytest.raises(CatalogueError, match="no businesses"):
        JsonCatalogueRepo(tmp_path).validate_all()


def test_missing_optional_info_stays_none(tmp_path: Path) -> None:
    root = _copy_demo(tmp_path)
    _edit(root, "products.json", lambda d: d[0].update(price_ngn=None, ingredients=None, usage=None))
    p = JsonCatalogueRepo(root).list_products("demo")[0]
    assert p.price_ngn is None and p.ingredients is None and p.usage is None
