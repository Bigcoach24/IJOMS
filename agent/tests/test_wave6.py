"""Wave 6 loose ends: consent/privacy policy texts, CustomerRepo.find_by_phone, order erasure, and the
admin CLI wired to the real repositories (InMemory, and Postgres when TEST_DATABASE_URL is set)."""

from __future__ import annotations

import csv
import io
import json
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest

from ijoms_agent import admin
from ijoms_agent import channels_config as cc
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.config import Settings
from ijoms_agent.models import Policies, SessionState
from ijoms_agent.repos import Order, Repos
from tests.conftest_pg import *  # noqa: F403
from tests.conftest_pg import PG_URL, SETTINGS, Backend, new_pg, requires_pg, reset_pg

AGENT = Path(__file__).resolve().parent.parent
FIXTURES = AGENT / "tests" / "fixtures"
A, B = "demo", "demo2"
PHONE = "+2348031234567"


def _order(bid: str, oid: str, customer_id: str | None, phone: str = PHONE, **kw: Any) -> Order:
    base: dict[str, Any] = dict(business_id=bid, order_id=oid, status="pending_payment", mode="test",
                                subtotal_ngn=10000, total_ngn=12000, delivery_fee_ngn=2000,
                                items=[{"sku": "SKU-1", "qty": 2}], customer_id=customer_id,
                                delivery={"name": "Ada", "phone": phone, "city": "Lagos",
                                          "address": "1 Allen Avenue"})
    base.update(kw)
    return Order(**base)


# --------------------------------------------------------------------------- policies


def test_policies_accept_optional_consent_and_privacy_text() -> None:
    p = Policies(business_id="x", forbidden_claims=[], medical_referral_text="m",
                 handover_triggers=[], reaction_script="r")
    assert p.consent_text is None and p.privacy_text is None
    p = Policies(business_id="x", forbidden_claims=[], medical_referral_text="m", handover_triggers=[],
                 reaction_script="r", consent_text="Reply YES.", privacy_text="Reply STOP.")
    assert p.consent_text == "Reply YES."


@pytest.mark.parametrize("folder", [AGENT / "data" / "businesses", FIXTURES / "businesses", FIXTURES])
def test_demo_data_and_fixtures_carry_placeholder_texts(folder: Path) -> None:
    repo = JsonCatalogueRepo(folder)
    bids = [b for b in ("demo", "demo2") if (folder / b).is_dir()]
    assert bids
    for bid in bids:
        pol = repo.policies(bid)
        for text in (pol.consent_text, pol.privacy_text):
            assert text and text.startswith(cc.PLACEHOLDER_MARKER) and "STOP" in text
    tpl = json.loads((AGENT / "templates" / "policies.json").read_text(encoding="utf-8"))
    assert tpl["consent_text"].startswith(cc.PLACEHOLDER_MARKER)


def test_live_check_refuses_placeholder_wording(tmp_path: Path) -> None:
    shutil.copytree(FIXTURES / "businesses" / "demo", tmp_path / "demo")
    tpl = json.loads((AGENT / "templates" / "channels.json").read_text(encoding="utf-8"))
    tpl["mode"] = "live"
    (tmp_path / "demo" / "channels.json").write_text(json.dumps(tpl), encoding="utf-8")
    r = cc.validate_business("demo", data_dir=tmp_path, environ={})
    for name in ("consent text", "privacy text"):
        c = r.get(name)
        assert c and not c.ok and "placeholder" in c.detail and cc.PLACEHOLDER_MARKER in c.fix


# --------------------------------------------------------------------------- repos



@pytest.mark.anyio
async def test_find_by_phone_is_scoped_and_ordered(backend: Backend) -> None:
    c = backend.repos.customers
    wa = await c.get_or_create(A, "whatsapp", "2348031234567", phone_e164=PHONE)
    backend.clock.advance(minutes=1)
    web = await c.get_or_create(A, "web", "web-visitor-1", phone_e164=PHONE)
    await c.get_or_create(A, "whatsapp", "2348099999999", phone_e164="+2348099999999")
    other = await c.get_or_create(B, "whatsapp", "2348031234567", phone_e164=PHONE)
    found = await c.find_by_phone(A, PHONE)
    assert [x.customer_id for x in found] == [wa.customer_id, web.customer_id]
    assert [x.customer_id for x in await c.find_by_phone(B, PHONE)] == [other.customer_id]
    assert await c.find_by_phone(A, "+2348000000000") == []
    assert await c.find_by_phone(A, "") == []
    with pytest.raises(ValueError):
        await c.find_by_phone("BAD ID", PHONE)
    await c.erase_pii(A, wa.customer_id)
    assert [x.customer_id for x in await c.find_by_phone(A, PHONE)] == [web.customer_id]


@pytest.mark.anyio
async def test_erase_personal_data_on_orders(backend: Backend) -> None:
    o = backend.repos.orders
    await o.create(A, _order(A, "ORD-1", "C-1"))
    await o.create(A, _order(A, "ORD-2", None))                       # web order, same phone
    await o.create(A, _order(A, "ORD-3", "C-2", phone="+2348099999999"))
    await o.create(B, _order(B, "ORD-1", "C-1"))                       # other business
    assert await o.erase_personal_data(A) == 0
    assert await o.erase_personal_data(A, customer_id="C-1") == 1
    assert await o.erase_personal_data(A, phone_e164=PHONE) == 1        # ORD-2 only (ORD-1 done)
    assert await o.erase_personal_data(A, customer_id="C-1", phone_e164=PHONE) == 0
    for oid in ("ORD-1", "ORD-2"):
        got = await o.get(A, oid)
        assert got and got.delivery == {"city": "Lagos", "erased": True} and got.total_ngn == 12000
    kept = await o.get(A, "ORD-3")
    assert kept and kept.delivery["phone"] == "+2348099999999"
    theirs = await o.get(B, "ORD-1")
    assert theirs and theirs.delivery["phone"] == PHONE


# --------------------------------------------------------------------------- admin adapter


def _adapter(backend: Backend) -> admin.Repos:
    @asynccontextmanager
    async def open_repos() -> AsyncIterator[Repos]:
        yield backend.repos

    return admin.StorageAdapter(open_repos).as_repos()


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    root = tmp_path / "businesses"
    shutil.copytree(FIXTURES / "businesses" / "demo", root / "demo")
    shutil.copytree(FIXTURES / "demo2", root / "demo2")
    return root


def _cli(data_dir: Path, *args: str, repos: admin.Repos | None = None) -> tuple[int, str]:
    buf = io.StringIO()
    rc = admin.main([*args, "--data-dir", str(data_dir)], out=buf, repos=repos, environ={})
    return rc, buf.getvalue()


def test_admin_cli_on_in_memory_repos(data_dir: Path) -> None:
    """export-orders and optout through the CLI, the adapter and the InMemory repos."""
    import asyncio

    from ijoms_agent.repos import memory_repos

    r = memory_repos(SETTINGS)

    async def seed() -> tuple[str, str]:
        cust = await r.customers.get_or_create(A, "whatsapp", "2348031234567", phone_e164=PHONE)
        await r.customers.set_consent(A, cust.customer_id, reminders=True, marketing=True)
        twin = await r.customers.get_or_create(B, "whatsapp", "2348031234567", phone_e164=PHONE)
        await r.reminders.plan(A, cust.customer_id, "reorder_reminder", cust.created_at + timedelta(days=30))
        await r.orders.create(A, _order(A, "ORD-1", cust.customer_id))
        await r.orders.create(B, _order(B, "ORD-9", twin.customer_id))
        return cust.customer_id, twin.customer_id

    cid, tid = asyncio.run(seed())
    repos = admin.StorageAdapter(lambda: _null(r)).as_repos()
    rc, out = _cli(data_dir, "export-orders", A, "--since", "2000-01-01", repos=repos)
    rows = list(csv.DictReader(io.StringIO(out)))
    assert rc == 0 and [x["order_id"] for x in rows] == ["ORD-1"] and rows[0]["total_ngn"] == "12000"
    rc, out = _cli(data_dir, "optout", A, "0803 123 4567", repos=repos)
    assert rc == 0 and PHONE not in out

    async def check() -> None:
        got = await r.customers.get(A, cid)
        assert got and got.opted_out and not got.consent_reminders
        assert [x.status for x in await r.reminders.list_for_customer(A, cid)] == ["cancelled"]
        other = await r.customers.get(B, tid)
        assert other and not other.opted_out

    asyncio.run(check())
    rc, out = _cli(data_dir, "optout", A, "08099999999", repos=repos)
    assert rc == 1 and "No customer" in out


@pytest.mark.anyio
async def test_admin_adapter_direct(backend: Backend) -> None:
    """The adapter's async methods on both backends (the Postgres pool lives in this loop)."""
    r = backend.repos
    cust = await r.customers.get_or_create(A, "whatsapp", "2348031234567", phone_e164=PHONE, name="Ada")
    twin = await r.customers.get_or_create(B, "whatsapp", "2348031234567", phone_e164=PHONE, name="Bo")
    await r.reminders.plan(A, cust.customer_id, "reorder_reminder", backend.clock.now + timedelta(days=30))
    await r.orders.create(A, _order(A, "ORD-1", cust.customer_id))
    await r.orders.create(A, _order(A, "ORD-2", None))                  # web order with the phone
    await r.orders.create(B, _order(B, "ORD-9", twin.customer_id))
    sid = "admin-session-0000001"
    await r.sessions.save(SessionState(business_id=A, session_id=sid))
    if backend.kind == "postgres":
        await r.sessions.link_customer(A, sid, cust.customer_id, "whatsapp")
    ad = admin.StorageAdapter(lambda: _null(r))

    rows = await ad.export(A, backend.clock.now.date())
    assert sorted(x["order_id"] for x in rows) == ["ORD-1", "ORD-2"]
    assert all(x["business_id"] == A for x in rows) and set(admin.ORDER_EXPORT_COLUMNS) <= set(rows[0])

    assert await ad.opt_out(A, PHONE) is True
    assert await ad.opt_out(A, "+2348000000000") is False
    got = await r.customers.get(A, cust.customer_id)
    assert got and got.opted_out
    assert (await r.customers.get(B, twin.customer_id)).opted_out is False  # type: ignore[union-attr]

    assert await ad.delete_pii(A, PHONE) is True
    got = await r.customers.get(A, cust.customer_id)
    assert got and got.name is None and got.phone_e164 is None
    assert await r.customers.find_by_phone(A, PHONE) == []
    for oid in ("ORD-1", "ORD-2"):
        o = await r.orders.get(A, oid)
        assert o and o.delivery == {"city": "Lagos", "erased": True} and o.total_ngn == 12000
    assert (await r.orders.get(B, "ORD-9")).delivery["phone"] == PHONE  # type: ignore[union-attr]
    assert all(x.status == "cancelled" for x in await r.reminders.list_for_customer(A, cust.customer_id))
    if backend.kind == "postgres":
        assert await r.sessions.get(A, sid) is None                       # linked session deleted
    assert await ad.delete_pii(A, PHONE) is False                          # nothing left to find
    twin_after = await r.customers.get(B, twin.customer_id)
    assert twin_after and twin_after.name == "Bo"


@asynccontextmanager
async def _null(r: Repos) -> AsyncIterator[Repos]:
    yield r


def test_main_installs_the_postgres_adapter_when_configured(monkeypatch: pytest.MonkeyPatch,
                                                            data_dir: Path) -> None:
    built: list[Settings] = []
    monkeypatch.setattr(admin, "_repo_factory", None)
    monkeypatch.setattr(admin, "postgres_factory",
                        lambda s: built.append(s) or (lambda: admin.Repos(_NoOrders(), _NoCustomers())))
    monkeypatch.setenv("STORE", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    try:
        rc, out = _cli(data_dir, "optout", A, "08031234567")
        assert rc == 1 and "No customer" in out and len(built) == 1
    finally:
        admin.configure_repos(None)
    monkeypatch.setenv("STORE", "memory")
    rc, out = _cli(data_dir, "optout", A, "08031234567")
    assert rc == 2 and "storage is not configured" in out


class _NoOrders:
    async def export(self, business_id: str, since: Any) -> list[dict[str, Any]]:
        return []


class _NoCustomers:
    async def opt_out(self, business_id: str, phone_e164: str) -> bool:
        return False

    async def delete_pii(self, business_id: str, phone_e164: str) -> bool:
        return False


@pytest.mark.postgres
@requires_pg
def test_admin_cli_end_to_end_on_postgres(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    """The real factory: each CLI command opens and closes its own pool."""

    async def seed() -> str:
        db = await new_pg()
        try:
            await reset_pg(db)
            from ijoms_agent.repos import postgres_repos

            r = postgres_repos(db, SETTINGS)
            c = await r.customers.get_or_create(A, "whatsapp", "2348031234567", phone_e164=PHONE, name="Ada")
            await r.orders.create(A, _order(A, "ORD-1", c.customer_id))
            return c.customer_id
        finally:
            await db.close()

    async def read(cid: str) -> tuple[Any, Any]:
        db = await new_pg()
        try:
            from ijoms_agent.repos import postgres_repos

            r = postgres_repos(db, SETTINGS)
            return await r.customers.get(A, cid), await r.orders.get(A, "ORD-1")
        finally:
            await db.close()

    cid = anyio.run(seed)
    monkeypatch.setattr(admin, "_repo_factory", None)
    monkeypatch.setenv("STORE", "postgres")
    monkeypatch.setenv("DATABASE_URL", PG_URL)
    try:
        rc, out = _cli(data_dir, "export-orders", A, "--since", "2000-01-01")
        assert rc == 0 and "ORD-1" in out, out
        rc, out = _cli(data_dir, "optout", A, PHONE)
        assert rc == 0, out
        rc, out = _cli(data_dir, "delete-customer", A, PHONE, "--yes")
        assert rc == 0, out
    finally:
        admin.configure_repos(None)
    cust, order = anyio.run(read, cid)
    assert cust.opted_out and cust.phone_e164 is None and cust.name is None
    assert order.delivery == {"city": "Lagos", "erased": True} and order.total_ngn == 12000
