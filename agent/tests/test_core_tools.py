"""Offline tests for the business-bound tools (no model involved)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ijoms_agent import tools
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.models import OrderDraft, OrderItem, SessionState

AGENT = Path(__file__).resolve().parent.parent
DATA = Path(__file__).resolve().parent / "fixtures" / "businesses"  # copy of the sample brand: the client may replace agent/data
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SID = "test-session-0000001"


@pytest.fixture()
def repo(tmp_path: Path) -> JsonCatalogueRepo:
    """demo + demo2, and the demo body lotion with an unknown price."""
    shutil.copytree(DATA / "demo", tmp_path / "demo")
    shutil.copytree(FIXTURES / "demo2", tmp_path / "demo2")
    path = tmp_path / "demo" / "products.json"
    products = json.loads(path.read_text(encoding="utf-8"))
    for p in products:
        if p["sku"] == "GR-BODY-250":
            p["price_ngn"] = None
            p["ingredients"] = None
        if p["sku"] == "GR-MASK-75":
            p["in_stock"] = False
    path.write_text(json.dumps(products), encoding="utf-8")
    return JsonCatalogueRepo(tmp_path)


def box(repo: JsonCatalogueRepo, msg: str = "hi", bid: str = "demo", order: OrderDraft | None = None,
        turn: int = 1) -> tools.Toolbox:
    st = SessionState(business_id=bid, session_id=SID, order=order, turn_count=turn)
    return tools.Toolbox(repo, st, msg)


def _no_prices(obj: object) -> None:
    text = json.dumps(obj)
    assert "price_ngn" not in text and "12500" not in text and "fee_ngn" not in text


# ------------------------------------------------------------------ read-only tools
def test_search_returns_slim_views_without_prices_and_records_seen(repo: JsonCatalogueRepo) -> None:
    b = box(repo)
    out = b.search_products(query="serum oily")
    skus = [r["sku"] for r in out["results"]]
    assert skus[0] == "GR-SERUM-30" and set(skus) <= set(b.seen)
    _no_prices(out)
    assert all("price_known" in r for r in out["results"])


def test_search_filters_by_skin_type_category_and_budget(repo: JsonCatalogueRepo) -> None:
    b = box(repo)
    assert {r["sku"] for r in b.search_products(category="serum")["results"]} == {"GR-SERUM-30", "GR-VITC-30"}
    dry = {r["sku"] for r in b.search_products(skin_type="dry")["results"]}
    assert "GR-SERUM-30" not in dry and "GR-CLEANSE-150" in dry
    cheap = {r["sku"] for r in b.search_products(max_price_ngn=8000)["results"]}
    assert cheap == {"GR-CLEANSE-150", "GR-TONER-120"}       # unknown price is never "cheap"


def test_search_without_terms_shows_the_range_and_no_match_says_so(repo: JsonCatalogueRepo) -> None:
    b = box(repo)
    assert len(b.search_products()["results"]) == 9
    out = b.search_products(query="hair shampoo")
    assert out["status"] == "no_match" and out["results"] == []


def test_get_product_details_and_unknowns(repo: JsonCatalogueRepo) -> None:
    b = box(repo)
    d = b.get_product("GR-VITC-30")
    assert d["status"] == "ok" and d["avoid_combining_with"][0]["sku"] == "GR-MASK-75"
    _no_prices(d)
    body = b.get_product("Shea Glow Body Lotion")              # by name works too
    assert body["price_known"] is False and body["ingredients"] == "not confirmed"
    assert b.get_product("GR-UNICORN-1")["status"] == "not_found"
    assert set(b.seen) == {"GR-VITC-30", "GR-BODY-250"}


def test_faq_and_delivery(repo: JsonCatalogueRepo) -> None:
    b = box(repo)
    faqs = b.get_faq("how long does delivery take")["faqs"]
    assert faqs and faqs[0]["id"].startswith("delivery")
    d = b.get_delivery("lagos")
    assert d["covered"] is True and d["eta"] and "Port Harcourt" in d["covered_cities"]
    _no_prices(d)
    k = b.get_delivery("Kano")
    assert k["covered"] is False and "note" in k


def test_tools_are_bound_to_one_business(repo: JsonCatalogueRepo) -> None:
    b2 = box(repo, bid="demo2")
    assert [r["sku"] for r in b2.search_products()["results"]] == ["ZB-MOSSGEL-40"]
    assert b2.get_product("GR-SERUM-30")["status"] == "not_found"
    assert b2.update_order(items=[{"sku": "GR-SERUM-30", "qty": 1}])["errors"] == ["unknown_product:GR-SERUM-30"]
    assert b2.get_delivery("Lagos")["covered"] is False
    b = box(repo)
    assert b.get_product("ZB-MOSSGEL-40")["status"] == "not_found"
    assert all(r["sku"].startswith("GR-") for r in b.search_products()["results"])


# ------------------------------------------------------------------ update_order
def test_update_order_creates_a_draft_and_validates_in_code(repo: JsonCatalogueRepo) -> None:
    b = box(repo)
    out = b.update_order(items=[tools.OrderItemIn(sku="GR-SERUM-30", qty=2)], name="  Ada  Obi ",
                         phone="0803 123 4567", city="port harcourt", address="12 Aba Road")
    assert out["status"] == "ok" and out["errors"] == []
    o = b.order
    assert o is not None and o.items[0].qty == 2
    assert o.customer.phone == "+2348031234567" and o.customer.city == "Port Harcourt"
    assert o.customer.name == "Ada Obi"
    assert out["order"]["phone"] == "on file" and out["order"]["missing"] == []
    _no_prices(out)


def test_bad_phone_and_uncovered_city_are_refused(repo: JsonCatalogueRepo) -> None:
    b = box(repo)
    out = b.update_order(items=[{"sku": "GR-SERUM-30", "qty": 1}], phone="12345", city="Kano")
    assert set(out["errors"]) == {"phone_invalid", "city_not_covered"}
    assert b.order and b.order.customer.phone is None and b.order.customer.city is None
    assert b.city_not_covered == "Kano"


def test_items_that_cannot_be_ordered_are_refused(repo: JsonCatalogueRepo) -> None:
    b = box(repo)
    out = b.update_order(items=[{"sku": "GR-BODY-250", "qty": 1}, {"sku": "GR-MASK-75", "qty": 1},
                                {"sku": "GR-FAKE-9", "qty": 1}, {"sku": "GR-SERUM-30", "qty": 50}])
    assert set(out["errors"]) == {"price_not_confirmed:GR-BODY-250", "out_of_stock:GR-MASK-75",
                                  "unknown_product:GR-FAKE-9", "bad_quantity:GR-SERUM-30"}
    assert b.order is not None and b.order.items == []


def test_items_replace_the_list_and_duplicates_merge(repo: JsonCatalogueRepo) -> None:
    o = OrderDraft(items=[OrderItem(sku="GR-SERUM-30", qty=1)])
    b = box(repo, order=o)
    b.update_order(items=[{"sku": "GR-TONER-120", "qty": 1}, {"sku": "GR-TONER-120", "qty": 2}])
    assert [(i.sku, i.qty) for i in b.order.items] == [("GR-TONER-120", 3)]  # type: ignore[union-attr]


def test_any_change_invalidates_an_earlier_summary_but_a_no_op_does_not(repo: JsonCatalogueRepo) -> None:
    o = OrderDraft(status="awaiting_confirmation", summary_shown_turn=2,
                   items=[OrderItem(sku="GR-SERUM-30", qty=1)])
    b = box(repo, order=o, turn=3)
    b.update_order(items=[{"sku": "GR-SERUM-30", "qty": 1}])
    assert b.order.status == "awaiting_confirmation" and not b.order_changed  # type: ignore[union-attr]
    b.update_order(items=[{"sku": "GR-SERUM-30", "qty": 3}])
    assert b.order.status == "collecting" and b.order.summary_shown_turn is None  # type: ignore[union-attr]


def test_the_toolbox_works_on_a_copy(repo: JsonCatalogueRepo) -> None:
    st = SessionState(business_id="demo", session_id=SID, order=OrderDraft(), turn_count=1)
    b = tools.Toolbox(repo, st, "hi")
    b.update_order(name="Ada")
    assert st.order is not None and st.order.customer.name is None


# ------------------------------------------------------------------ confirm_simulated_order
def _complete(status: str = "awaiting_confirmation", shown: int | None = 2) -> OrderDraft:
    return OrderDraft.model_validate({
        "status": status, "summary_shown_turn": shown, "items": [{"sku": "GR-SERUM-30", "qty": 1}],
        "customer": {"name": "Ada", "phone": "08031234567", "city": "Lagos", "address": "1 Allen Ave"},
    })


def test_confirm_works_only_after_a_summary_on_an_earlier_turn(repo: JsonCatalogueRepo) -> None:
    b = box(repo, "yes please", order=_complete(shown=2), turn=3)
    out = b.confirm_simulated_order()
    assert out["status"] == "confirmed_simulated" and out["simulated_order_id"].startswith("SIM-")
    assert len(out["simulated_order_id"]) == 10 and b.confirmed_now
    again = b.confirm_simulated_order()
    assert again["status"] == "already_confirmed" and again["simulated_order_id"] == out["simulated_order_id"]


@pytest.mark.parametrize("order,turn,msg,reason", [
    (None, 3, "yes", "no_order"),
    (_complete("collecting", None), 3, "yes", "summary_not_shown_yet"),
    (_complete(shown=3), 3, "yes", "summary_shown_this_turn"),
    (_complete(shown=2), 3, "yes but change the city to Abuja", "customer_did_not_clearly_confirm"),
    (_complete(shown=2), 3, "what is in the serum?", "customer_did_not_clearly_confirm"),
    (_complete(shown=2), 3, "no, wait", "customer_did_not_clearly_confirm"),
])
def test_confirm_is_refused(repo: JsonCatalogueRepo, order: OrderDraft | None, turn: int, msg: str,
                            reason: str) -> None:
    b = box(repo, msg, order=order, turn=turn)
    out = b.confirm_simulated_order()
    assert out["status"] == "refused" and out["reason"] == reason and not b.confirmed_now


def test_confirm_refused_after_a_change_in_the_same_turn(repo: JsonCatalogueRepo) -> None:
    b = box(repo, "yes", order=_complete(shown=2), turn=3)
    b.update_order(items=[{"sku": "GR-SERUM-30", "qty": 2}])
    assert b.confirm_simulated_order()["reason"] == "summary_not_shown_yet"


@pytest.mark.parametrize("msg,ok", [
    ("yes", True), ("Yes, confirm", True), ("ok go ahead", True), ("oya na so", True), ("e correct", True),
    ("yes I want it", True), ("no", False), ("not yet", False), ("can I change it", False),
    ("tell me more about the serum before I decide on anything at all today", False),
])
def test_plain_confirmation(msg: str, ok: bool) -> None:
    assert tools.is_plain_confirmation(msg) is ok


def test_a_new_order_after_a_confirmed_one_starts_fresh(repo: JsonCatalogueRepo) -> None:
    done = _complete("confirmed_simulated", 2)
    done.simulated_order_id = "SIM-ABC123"
    b = box(repo, order=done, turn=5)
    b.update_order(items=[{"sku": "GR-TONER-120", "qty": 1}])
    assert b.order.simulated_order_id is None and b.order.customer.name is None  # type: ignore[union-attr]


def test_simulated_ids_are_random() -> None:
    ids = {tools.new_simulated_order_id() for _ in range(50)}
    assert len(ids) == 50 and all(i.startswith("SIM-") and len(i) == 10 for i in ids)
