"""Website demo: the labelled reminder preview on the simulated confirmation turn (field
``reminder_preview``), its contract with the frontend types, and that nothing is planned."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.models import (
    ChatResponse,
    CustomerDetails,
    OrderLine,
    OrderRecord,
    OrderView,
    ReminderPreview,
    SessionState,
    TurnResult,
)
from ijoms_agent.reminders.preview import build_preview
from ijoms_agent.service import create_app
from tests.test_service_api import FakeEngine, chat_body, client_for, settings

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).parent / "fixtures" / "businesses"


def _result(*skus: str, record: bool = True, name: str | None = "Chioma Obi") -> TurnResult:
    st = SessionState(business_id="demo", session_id="s" * 16, turn_count=5)
    order = OrderView(status="confirmed_simulated",
                      items=[OrderLine(sku=s, name=s, qty=1, unit_price_ngn=1, line_total_ngn=1)
                             for s in skus],
                      customer=CustomerDetails(name=name), simulated_order_id="SIM-ABC123")
    rec = OrderRecord(order_id="SIM-ABC123", mode="demo", status="simulated") if record else None
    return TurnResult(reply="Done.", stage="order_confirmed_simulated", order=order, state=st,
                      order_record=rec)


def test_preview_for_first_consumable_item() -> None:
    repo = JsonCatalogueRepo(FIXTURES)
    biz = repo.get_business("demo")
    p = build_preview(biz, repo, _result("GR-SPF-50", "GR-SERUM-30"))  # type: ignore[arg-type]
    assert p is not None and p.sku == "GR-SPF-50" and p.days == 45
    assert p.message.startswith("Hi Chioma, it's ") and "Daily Shield Sunscreen SPF 50" in p.message
    assert "may be running low" in p.message and "run out" not in p.message
    assert build_preview(biz, repo, _result("GR-SERUM-30", record=False)) is None  # type: ignore[arg-type]
    assert build_preview(biz, repo, _result("NO-SUCH-SKU")) is None  # type: ignore[arg-type]
    assert "Hi there" in build_preview(biz, repo, _result("GR-SERUM-30", name=None)).message  # type: ignore[arg-type,union-attr]


def test_reminder_preview_contract_matches_frontend() -> None:
    assert ChatResponse(session_id="s" * 16, reply="x", meta={"turn": 1, "latency_ms": 1}).reminder_preview is None
    ts = (REPO_ROOT / "src" / "lib" / "agentApi.ts").read_text(encoding="utf-8")
    m = re.search(r"interface ReminderPreview \{(.*?)\n\}", ts, re.DOTALL)
    assert m is not None
    assert set(re.findall(r"^\s{2}(\w+)\??:", m.group(1), re.MULTILINE)) == set(ReminderPreview.model_fields)
    assert "reminder_preview: ReminderPreview | null;" in ts


class ConfirmingEngine(FakeEngine):
    async def run_turn(self, business, repo, state, message):  # type: ignore[no-untyped-def]
        r = await super().run_turn(business, repo, state, message)
        p = repo.list_products(business.business_id)[0]
        order = OrderView(status="confirmed_simulated",
                          items=[OrderLine(sku=p.sku, name=p.name, qty=1, unit_price_ngn=1,
                                           line_total_ngn=1)],
                          customer=CustomerDetails(name="Ada"), simulated_order_id="SIM-ABC123")
        return r.model_copy(update={
            "stage": "order_confirmed_simulated", "order": order,
            "order_record": OrderRecord(order_id="SIM-ABC123", mode="demo", status="simulated")})


@pytest.mark.anyio
async def test_chat_attaches_preview_only_on_the_confirmation_turn() -> None:
    app = create_app(settings(), engine=ConfirmingEngine(), configure_logging=False)
    async with client_for(app) as c:
        r = await c.post("/v1/chat", json=chat_body())
    d = r.json()
    assert r.status_code == 200 and d["reminder_preview"]["days"] >= 1
    assert d["reminder_preview"]["message"].startswith("Hi Ada, it's ")
    app2 = create_app(settings(), engine=FakeEngine(rich=True), configure_logging=False)
    async with client_for(app2) as c:
        r2 = await c.post("/v1/chat", json=chat_body())
    assert r2.json()["reminder_preview"] is None
