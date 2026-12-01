"""The OrderSink seam: demo stays simulated (Phase 1 unchanged); test/live write the orders repo with
status pending_payment, code-computed totals, the mode recorded and mode-specific wording.

Runs on the InMemory repos and, when TEST_DATABASE_URL is set, on Postgres (marked ``postgres``).
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from ijoms_agent import engine
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.config import Settings
from ijoms_agent.models import SIMULATED_ORDER_NOTICE, OrderRecord, SessionState, TurnResult
from ijoms_agent.order_sink import (
    LIVE_ORDER_NOTICE,
    TEST_ORDER_NOTICE,
    RepoOrderSink,
    SimulatedOrderSink,
    confirmation_reply,
    order_id_for,
    order_notice,
)
from ijoms_agent.repos import InMemoryOrderRepo
from ijoms_agent.testing.fake_llm import FakeLlm, call, final
from tests.conftest_pg import *  # noqa: F403
from tests.conftest_pg import Backend

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SID = "sink-session-00000001"
SETTINGS = Settings(google_api_key="", retry_attempts=1, request_timeout_s=5, model_attempt_timeout_s=5)
ORDER_ALL = dict(items=[{"sku": "GR-SERUM-30", "qty": 2}], name="Ada", phone="0803 123 4567",
                 city="Lagos", address="1 Allen Avenue")


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "RETRY_BACKOFF_S", 0)


@pytest.fixture()
def repo(tmp_path: Path) -> JsonCatalogueRepo:
    shutil.copytree(FIXTURES / "businesses" / "demo", tmp_path / "demo")
    return JsonCatalogueRepo(tmp_path)


async def _turn(repo: JsonCatalogueRepo, state: SessionState, msg: str, *steps, **kw) -> TurnResult:
    fake = FakeLlm(steps)
    business = repo.get_business("demo")
    assert business is not None
    res = await engine.run_turn(business, repo, state, msg, llm=fake, settings=SETTINGS, **kw)
    assert fake.remaining == 0
    return res


async def _summary(repo: JsonCatalogueRepo, **kw) -> TurnResult:
    res = await _turn(repo, SessionState(business_id="demo", session_id=SID), "Ada 08031234567 Lagos",
                      call("update_order", **ORDER_ALL), final("Please check and reply yes."), **kw)
    assert res.order and res.order.status == "awaiting_confirmation"
    return res


async def _confirm(repo: JsonCatalogueRepo, state: SessionState, **kw) -> TurnResult:
    return await _turn(repo, state, "yes", call("confirm_simulated_order"),
                       final("Confirmed!", order_action="confirmed"), **kw)


# --------------------------------------------------------------------------- demo (default)


async def test_default_sink_is_simulated_and_unchanged(repo: JsonCatalogueRepo) -> None:
    s1 = await _summary(repo)
    s2 = await _confirm(repo, s1.state)
    assert s2.order and re.fullmatch(r"SIM-[A-Z0-9]{6}", s2.order.simulated_order_id or "")
    assert s2.reply == engine.confirmed_reply(s2.order.simulated_order_id)
    assert "No real order was placed" in s2.reply and s2.order.simulated is True
    assert s2.order.notice == SIMULATED_ORDER_NOTICE
    assert s2.order_record == OrderRecord(order_id=s2.order.simulated_order_id, mode="demo",
                                          status="simulated")
    assert s2.state.order and s2.state.order.order_id == s2.order.simulated_order_id
    assert s1.order_record is None  # only the confirming turn carries a record


async def test_repo_sink_in_demo_mode_stores_a_simulated_row(repo: JsonCatalogueRepo) -> None:
    orders = InMemoryOrderRepo()
    sink = RepoOrderSink(orders, repo)
    s1 = await _summary(repo, order_sink=sink)
    s2 = await _confirm(repo, s1.state, order_sink=sink)
    assert s2.order_record and s2.order_record.status == "simulated"
    stored = await orders.get("demo", s2.order_record.order_id)
    assert stored and stored.status == "simulated" and stored.mode == "demo"
    assert "simulation only" in s2.reply  # demo wording is kept


# --------------------------------------------------------------------------- test / live


@pytest.mark.parametrize("mode", ["test", "live"])
async def test_repo_sink_records_pending_payment_with_code_totals(repo: JsonCatalogueRepo, mode: str,
                                                                  backend: Backend) -> None:
    orders = backend.repos.orders
    customer = await backend.repos.customers.get_or_create("demo", "whatsapp", "2348031234567",
                                                           phone_e164="+2348031234567")
    sink = RepoOrderSink(orders, repo).with_customer(customer.customer_id)
    s1 = await _summary(repo, order_sink=sink, mode=mode)
    assert s1.order and s1.order.simulated is False and s1.order.notice == order_notice(mode)
    s2 = await _confirm(repo, s1.state, order_sink=sink, mode=mode)

    rec = s2.order_record
    assert rec and rec.mode == mode and rec.status == "pending_payment"
    assert rec.order_id == order_id_for("demo", SID, 2)
    assert (rec.subtotal_ngn, rec.delivery_fee_ngn, rec.total_ngn) == (25000, 4500, 29500)
    stored = await orders.get("demo", rec.order_id)
    assert stored is not None
    assert (stored.status, stored.mode, stored.total_ngn) == ("pending_payment", mode, 29500)
    assert stored.customer_id == customer.customer_id and stored.session_id == SID
    assert stored.items == [{"sku": "GR-SERUM-30", "name": stored.items[0]["name"], "qty": 2,
                             "unit_price_ngn": 12500, "line_total_ngn": 25000}]
    assert stored.delivery["city"] == "Lagos" and stored.delivery["phone"] == "+2348031234567"

    # labels and wording: never "simulated" in test/live; TEST only in test
    assert s2.order and s2.order.simulated is False and s2.order.simulated_order_id is None
    assert s2.state.order and s2.state.order.order_id == rec.order_id
    assert s2.state.order.simulated_order_id is None
    assert s2.reply == confirmation_reply(rec.order_id, mode)
    assert "order " + rec.order_id + " is received" in s2.reply
    assert "simulat" not in s2.reply.lower() and "demo" not in s2.reply.lower()
    assert ("TEST" in s2.reply) is (mode == "test")
    assert s2.order.notice == (TEST_ORDER_NOTICE if mode == "test" else LIVE_ORDER_NOTICE)
    # another business never sees it
    assert await orders.get("demo2", rec.order_id) is None


async def test_retried_confirmation_turn_reuses_the_same_order(repo: JsonCatalogueRepo) -> None:
    orders = InMemoryOrderRepo()
    sink = RepoOrderSink(orders, repo)
    s1 = await _summary(repo, order_sink=sink, mode="test")
    a = await _confirm(repo, s1.state, order_sink=sink, mode="test")
    b = await _confirm(repo, s1.state, order_sink=sink, mode="test")  # save failed: same turn again
    assert a.order_record and b.order_record and a.order_record.order_id == b.order_record.order_id
    assert len(orders._rows) == 1


async def test_test_and_live_refuse_the_simulated_sink(repo: JsonCatalogueRepo) -> None:
    business = repo.get_business("demo")
    st = SessionState(business_id="demo", session_id=SID)
    for kw in ({"mode": "test"}, {"mode": "live", "order_sink": SimulatedOrderSink()},
               {"mode": "nope"}):
        with pytest.raises(ValueError):
            await engine.run_turn(business, repo, st, "hi", llm=FakeLlm([]), settings=SETTINGS, **kw)
    with pytest.raises(ValueError):
        await SimulatedOrderSink().create_order(business, st, st.order or _draft(), "test")


def _draft():  # type: ignore[no-untyped-def]
    from ijoms_agent.models import OrderDraft

    return OrderDraft(simulated_order_id="SIM-ABC123")


async def test_failing_sink_is_agent_unavailable_and_state_untouched(repo: JsonCatalogueRepo) -> None:
    class Broken:
        async def create_order(self, *a: object) -> OrderRecord:
            raise RuntimeError("db down")

    s1 = await _summary(repo, order_sink=Broken(), mode="test")
    before = s1.state.model_dump()
    with pytest.raises(engine.AgentUnavailable) as e:
        await _confirm(repo, s1.state, order_sink=Broken(), mode="test")
    assert e.value.reason == "order_failed" and e.value.meter.llm_calls >= 1
    assert s1.state.model_dump() == before


async def test_repo_sink_refuses_incomplete_or_foreign_orders(repo: JsonCatalogueRepo) -> None:
    from ijoms_agent.models import OrderDraft

    business = repo.get_business("demo")
    sink = RepoOrderSink(InMemoryOrderRepo(), repo)
    st = SessionState(business_id="demo", session_id=SID)
    with pytest.raises(ValueError):
        await sink.create_order(business, st, OrderDraft(), "test")
    other = SessionState(business_id="demo2", session_id=SID)
    with pytest.raises(ValueError):
        await sink.create_order(business, other, OrderDraft(), "test")
    with pytest.raises(ValueError):
        await sink.create_order(business, st, OrderDraft(), "staging")  # type: ignore[arg-type]


def test_wording_matches_the_voice() -> None:
    assert confirmation_reply("SIM-ABC123", "demo") == engine.confirmed_reply("SIM-ABC123")
    for mode in ("test", "live"):
        text = confirmation_reply("ORD-1", mode)  # type: ignore[arg-type]
        assert text.startswith("Thank you") and "received" in text and len(text.split()) <= 30
        assert not re.search(r"\d{3,}", text.replace("ORD-1", ""))  # no money figures
    assert order_notice("demo") == SIMULATED_ORDER_NOTICE
    with pytest.raises(ValueError):
        confirmation_reply("X", "prod")  # type: ignore[arg-type]
    json.dumps(confirmation_reply("X", "live"))
