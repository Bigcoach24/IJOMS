"""Admin CLI (python -m ijoms_agent.admin) on a temp copy of the fixtures, with fake repos."""

from __future__ import annotations

import csv
import io
import json
import shutil
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from ijoms_agent import admin
from ijoms_agent import channels_config as cc
from ijoms_agent.importer import export_business

AGENT = Path(__file__).resolve().parent.parent
FIXTURES = AGENT / "tests" / "fixtures"
TEMPLATE = AGENT / "templates" / "channels.json"
TEST_KEY = "sk_test_ADMINSECRET1"
LIVE_KEY = "sk_live_ADMINSECRET2"


def _env(key: str = LIVE_KEY, bid: str = "demo") -> dict[str, str]:
    s = cc.env_suffix(bid)
    return {f"PAYSTACK_SECRET__{s}": key, f"WHATSAPP_TOKEN__{s}": "tok-SECRET",
            "WHATSAPP_APP_SECRET": "app-SECRET", "WHATSAPP_VERIFY_TOKEN": "verify-SECRET"}


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    root = tmp_path / "businesses"
    shutil.copytree(FIXTURES / "businesses" / "demo", root / "demo")
    shutil.copytree(FIXTURES / "demo2", root / "demo2")
    _png_images(root)
    return root


def cli(data_dir: Path, *args: str, repos: admin.Repos | None = None,
        environ: dict[str, str] | None = None) -> tuple[int, str]:
    buf = io.StringIO()
    rc = admin.main([*args, "--data-dir", str(data_dir)], out=buf, repos=repos,
                    environ=environ if environ is not None else {})
    return rc, buf.getvalue()


def _write_channels(data_dir: Path, bid: str, mode: str = "test") -> None:
    data = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    data["mode"] = mode
    data["whatsapp"]["phone_number_id"] = f"pid-{bid}"
    (data_dir / bid / "channels.json").write_text(json.dumps(data), encoding="utf-8")


def _policy_texts(data_dir: Path, bid: str = "demo") -> None:
    p = data_dir / bid / "policies.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d.update(consent_text="Reply YES for restock reminders.", privacy_text="Reply STOP any time.")
    p.write_text(json.dumps(d), encoding="utf-8")


# --------------------------------------------------------------------------- fakes


class FakeOrders:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, date]] = []

    async def export(self, business_id: str, since: date) -> list[dict[str, Any]]:
        self.calls.append((business_id, since))
        return [r for r in self.rows if r["business_id"] == business_id
                and r["created_at"].date() >= since]


class FakeCustomers:
    def __init__(self, known: set[tuple[str, str]]) -> None:
        self.known = known
        self.opted: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, str]] = []

    async def opt_out(self, business_id: str, phone_e164: str) -> bool:
        self.opted.append((business_id, phone_e164))
        return (business_id, phone_e164) in self.known

    def delete_pii(self, business_id: str, phone_e164: str) -> bool:  # sync works too
        self.deleted.append((business_id, phone_e164))
        return (business_id, phone_e164) in self.known


def _order(bid: str, oid: str, day: int) -> dict[str, Any]:
    return {"business_id": bid, "order_id": oid, "created_at": datetime(2026, 11, day, 9, tzinfo=timezone.utc),
            "status": "paid", "mode": "test", "items": [{"sku": "GD-CLEANSE-150", "qty": 1}],
            "subtotal_ngn": 6500, "delivery_fee_ngn": 2000, "total_ngn": 8500,
            "paystack_reference": oid, "paid_at": None}


# --------------------------------------------------------------------------- add-business


def test_add_business_imports_and_writes_demo_skeleton(data_dir: Path, tmp_path: Path) -> None:
    src = tmp_path / "src"
    export_business(data_dir, "demo2", src)
    rc, out = cli(data_dir, "add-business", "--source", str(src), "--business-id", "newshop",
                  "--public", str(tmp_path / "public"))
    assert rc == 0, out
    assert (data_dir / "newshop" / "products.json").is_file()
    assert cc.load_channels("newshop", data_dir) == cc.skeleton()
    assert "demo mode" in out
    # re-import with --force keeps an existing channels.json
    _write_channels(data_dir, "newshop")
    rc, out = cli(data_dir, "add-business", "--source", str(src), "--business-id", "newshop",
                  "--public", str(tmp_path / "public"), "--force")
    assert rc == 0 and "Kept the existing" in out
    assert cc.load_channels("newshop", data_dir).mode == "test"


def test_add_business_bad_source_writes_nothing(data_dir: Path, tmp_path: Path) -> None:
    rc, out = cli(data_dir, "add-business", "--source", str(tmp_path / "missing"),
                  "--business-id", "newshop")
    assert rc == 1 and not (data_dir / "newshop").exists()


# --------------------------------------------------------------------------- validate / set-mode / list


def test_validate_exit_codes(data_dir: Path) -> None:
    rc, out = cli(data_dir, "validate", "demo")
    assert rc == 1 and "NOT READY" in out and "fix:" in out
    _write_channels(data_dir, "demo", "test")
    rc, out = cli(data_dir, "validate", "demo", environ=_env(TEST_KEY))
    assert rc == 0 and "READY for test" in out
    rc, out = cli(data_dir, "validate", "ghost")
    assert rc == 2 and "unknown business" in out


def test_set_mode_live_refused_until_ready(data_dir: Path) -> None:
    _write_channels(data_dir, "demo", "test")
    rc, out = cli(data_dir, "set-mode", "demo", "live", "--approved-by", "Ada", environ=_env(LIVE_KEY))
    assert rc == 1 and "Refused" in out and "consent" in out
    assert cc.load_channels("demo", data_dir).mode == "test"
    _policy_texts(data_dir)
    rc, out = cli(data_dir, "set-mode", "demo", "live", "--approved-by", "Ada", environ=_env(TEST_KEY))
    assert rc == 1 and cc.load_channels("demo", data_dir).mode == "test"
    rc, out = cli(data_dir, "set-mode", "demo", "live", environ=_env(LIVE_KEY))
    assert rc == 2 and "--approved-by" in out


def test_set_mode_live_records_approver_and_utc_time(data_dir: Path) -> None:
    _write_channels(data_dir, "demo", "test")
    _policy_texts(data_dir)
    before = datetime.now(timezone.utc).replace(microsecond=0)
    rc, out = cli(data_dir, "set-mode", "demo", "live", "--approved-by", "Ada Owner", environ=_env(LIVE_KEY))
    assert rc == 0, out
    cfg = cc.load_channels("demo", data_dir)
    assert cfg.mode == "live" and cfg.live_approved_by == "Ada Owner"
    assert cfg.live_approved_at is not None and cfg.live_approved_at.utcoffset().total_seconds() == 0
    assert cfg.live_approved_at >= before
    assert cc.assert_startable("demo", data_dir=data_dir, environ=_env(LIVE_KEY)).mode == "live"
    # leaving live clears the approval
    rc, _ = cli(data_dir, "set-mode", "demo", "demo")
    cfg = cc.load_channels("demo", data_dir)
    assert rc == 0 and cfg.mode == "demo" and cfg.live_approved_by is None and cfg.live_approved_at is None


def test_set_mode_test(data_dir: Path) -> None:
    rc, out = cli(data_dir, "set-mode", "demo", "test", environ=_env(LIVE_KEY))
    assert rc == 1 and "LIVE key" in out
    assert not (data_dir / "demo" / "channels.json").exists()
    rc, out = cli(data_dir, "set-mode", "demo", "test", environ={})
    assert rc == 0 and "Warning" in out
    assert cc.load_channels("demo", data_dir).mode == "test"


def test_list(data_dir: Path) -> None:
    _write_channels(data_dir, "demo2", "test")
    rc, out = cli(data_dir, "list", environ=_env(TEST_KEY, "demo2"))
    lines = out.strip().splitlines()
    assert rc == 0 and lines[0].split() == ["ID", "BRAND", "MODE", "READINESS"]
    demo = next(l for l in lines if l.startswith("demo "))
    demo2 = next(l for l in lines if l.startswith("demo2"))
    assert " demo " in demo and "for demo" in demo      # a demo-mode business is judged as a demo
    assert " test " in demo2 and "ready for test" in demo2
    (data_dir / "demo" / "channels.json").write_text("{bad", encoding="utf-8")
    rc, out = cli(data_dir, "list")
    assert rc == 0 and "channels.json invalid" in out


def test_cli_output_never_contains_secrets(data_dir: Path) -> None:
    _write_channels(data_dir, "demo", "test")
    env = _env(LIVE_KEY)
    out = "".join(cli(data_dir, *args, environ=env)[1] for args in (
        ("validate", "demo"), ("validate", "demo", "--for", "live"), ("list",),
        ("set-mode", "demo", "test")))
    for s in env.values():
        assert s not in out


# --------------------------------------------------------------------------- storage commands


def test_export_orders_csv(data_dir: Path, tmp_path: Path) -> None:
    orders = FakeOrders([_order("demo", "o-1", 1), _order("demo", "o-2", 20), _order("demo2", "x-1", 25)])
    repos = admin.Repos(orders=orders, customers=FakeCustomers(set()))
    rc, out = cli(data_dir, "export-orders", "demo", "--since", "2026-11-10", repos=repos)
    assert rc == 0 and orders.calls == [("demo", date(2026, 11, 10))]
    rows = list(csv.DictReader(io.StringIO(out)))
    assert [r["order_id"] for r in rows] == ["o-2"]
    assert rows[0]["total_ngn"] == "8500" and json.loads(rows[0]["items"])[0]["qty"] == 1
    target = tmp_path / "orders.csv"
    rc, out = cli(data_dir, "export-orders", "demo", "--since", "2026-11-01", "--out", str(target), repos=repos)
    assert rc == 0 and "2 order(s)" in out and len(target.read_text().splitlines()) == 3
    rc, out = cli(data_dir, "export-orders", "demo", "--since", "30/11/2026", repos=repos)
    assert rc == 2 and "YYYY-MM-DD" in out


def test_export_orders_refuses_foreign_rows(data_dir: Path) -> None:
    class Leaky(FakeOrders):
        async def export(self, business_id: str, since: date) -> list[dict[str, Any]]:
            return self.rows

    repos = admin.Repos(orders=Leaky([_order("demo2", "x-1", 25)]), customers=FakeCustomers(set()))
    rc, out = cli(data_dir, "export-orders", "demo", "--since", "2026-11-01", repos=repos)
    assert rc == 2 and "x-1" not in out


def test_optout(data_dir: Path) -> None:
    cust = FakeCustomers({("demo", "+2348031234567")})
    repos = admin.Repos(orders=FakeOrders([]), customers=cust)
    rc, out = cli(data_dir, "optout", "demo", "0803 123 4567", repos=repos)
    assert rc == 0 and cust.opted == [("demo", "+2348031234567")]
    assert "+2348031234567" not in out and "567" in out
    rc, out = cli(data_dir, "optout", "demo2", "08031234567", repos=repos)  # other business: not found
    assert rc == 1 and cust.opted[-1] == ("demo2", "+2348031234567")
    rc, out = cli(data_dir, "optout", "demo", "12345", repos=repos)
    assert rc == 2 and len(cust.opted) == 2


def test_delete_customer_needs_yes(data_dir: Path) -> None:
    cust = FakeCustomers({("demo", "+2348031234567")})
    repos = admin.Repos(orders=FakeOrders([]), customers=cust)
    rc, out = cli(data_dir, "delete-customer", "demo", "+2348031234567", repos=repos)
    assert rc == 1 and "--yes" in out and cust.deleted == []
    rc, out = cli(data_dir, "delete-customer", "demo", "+2348031234567", "--yes", repos=repos)
    assert rc == 0 and cust.deleted == [("demo", "+2348031234567")] and "+2348031234567" not in out
    rc, _ = cli(data_dir, "delete-customer", "demo", "08099999999", "--yes", repos=repos)
    assert rc == 1


def test_storage_commands_without_repos(data_dir: Path) -> None:
    admin.configure_repos(None)
    rc, out = cli(data_dir, "optout", "demo", "08031234567")
    assert rc == 2 and "storage is not configured" in out
    try:
        admin.configure_repos(lambda: admin.Repos(FakeOrders([]), FakeCustomers({("demo", "+2348031234567")})))
        assert cli(data_dir, "optout", "demo", "08031234567")[0] == 0
    finally:
        admin.configure_repos(None)


def test_mask_phone() -> None:
    assert admin.mask_phone("+2348031234567") == "+234803****567"


def _png_images(root: Path) -> None:
    """The fixtures use SVG drawings (fine on the website); WhatsApp readiness needs JPEG/PNG."""
    for products in root.glob("*/products.json"):
        data = json.loads(products.read_text(encoding="utf-8"))
        for p in data:
            if p.get("image"):
                p["image"] = p["image"].rsplit(".", 1)[0] + ".png"
        products.write_text(json.dumps(data), encoding="utf-8")
