"""Tests for the lead-approved Phase 2/3 fixes (TEST_REPORT.md, Phase 2/3 section):

a. safety's fixed handover text takes ``mode``; channels/mapping.py uses only safety's public names.
b. ``handover_alert`` template (optional key; required for live with a handover WhatsApp number).
c. ``order_expired`` template (optional key) for payment expiry outside the window.
d. SVG product images: importer warning for WhatsApp businesses; readiness check for test/live.
f. the session store exposes its pool publicly (``PostgresSessionStore.database``).
h. ``set-mode`` workflow: ``--defer-secret-checks`` and the hint when secrets are not on this machine.
(e, the deterministic test_at10, lives in test_acceptance_core.py; g is documentation.)
"""

from __future__ import annotations

import ast
import io
import json
import re
from pathlib import Path

import pytest

from ijoms_agent import admin, importer, safety
from ijoms_agent import channels_config as cc
from ijoms_agent.channels import commands, mapping
from ijoms_agent.models import Policies
from tests.test_admin import LIVE_KEY, TEST_KEY, _env, _policy_texts, _write_channels, cli
from tests.test_admin import data_dir  # noqa: F401  (fixture)
from tests.test_importer import _run, source  # noqa: F401  (fixture)

AGENT = Path(__file__).resolve().parent.parent
PKG = AGENT / "ijoms_agent"
POL = Policies(business_id="x", forbidden_claims=[], medical_referral_text="m", handover_triggers=[],
               reaction_script="r")


# --------------------------------------------------------------------------- a. handover wording


@pytest.mark.parametrize("reason", ["wants_person", "complaint", "refund"])
def test_a_handover_reply_wording_by_mode(reason: str) -> None:
    for turn in range(3):
        demo = safety.handover_reply(reason, "Team", turn)  # type: ignore[arg-type]
        assert demo == safety.handover_reply(reason, "Team", turn, "demo")  # type: ignore[arg-type]
        assert "simulated" in demo and "nobody will actually contact you" in demo
        test = safety.handover_reply(reason, "Team", turn, "test")  # type: ignore[arg-type]
        live = safety.handover_reply(reason, "Team", turn, "live")  # type: ignore[arg-type]
        assert test.endswith(safety.HANDOVER_TEST_NOTE) and live.endswith(safety.HANDOVER_LIVE_NOTE)
        for t in (test, live):
            assert "simulated" not in t and "demo" not in t.lower() and "Team" in t
    with pytest.raises(ValueError):
        safety.handover_note("staging")


def test_a_precheck_passes_the_mode_through() -> None:
    pc = safety.precheck("can I talk to a real person please", POL, "Team", 1, mode="live")
    assert pc.category == "wants_person" and pc.reply.endswith(safety.HANDOVER_LIVE_NOTE)
    assert safety.precheck("can I talk to a real person please", POL, "Team", 1).reply.endswith(
        safety.HANDOVER_DEMO_NOTES[1])


def test_a_mapping_and_commands_use_only_public_safety_names() -> None:
    for f in (PKG / "channels").glob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("safety"):
                assert all(not a.name.startswith("_") for a in node.names), f.name
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                    and node.value.id == "safety":
                assert not node.attr.startswith("_"), (f.name, node.attr)
    demo = safety.handover_reply("wants_person", "Team", 2)
    assert mapping.handover_text(demo, "test").endswith(safety.HANDOVER_TEST_NOTE)
    assert commands.human_reply("Team", "live").endswith(safety.HANDOVER_LIVE_NOTE)


# --------------------------------------------------------------------------- b/c. optional templates


def _ready_live(data_dir: Path, **templates: str | None) -> None:
    _write_channels(data_dir, "demo", "live")
    p = data_dir / "demo" / "channels.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["whatsapp"]["templates"].update(templates)
    d.update(live_approved_by="Ada", live_approved_at="2026-11-30T10:00:00Z")
    p.write_text(json.dumps(d), encoding="utf-8")
    _policy_texts(data_dir)


def test_bc_optional_template_keys_in_the_model_and_the_template_file() -> None:
    t = cc.WhatsAppTemplates()
    assert t.handover_alert is None and t.order_expired is None
    assert set(cc.OPTIONAL_TEMPLATE_KINDS) == {"handover_alert", "order_expired"}
    assert "handover_alert" not in t.missing() and "order_expired" not in t.missing()
    tpl = json.loads((AGENT / "templates" / "channels.json").read_text(encoding="utf-8"))
    cfg = cc.ChannelsConfig.model_validate(tpl)
    assert cfg.whatsapp.templates.handover_alert and cfg.whatsapp.templates.order_expired


def test_b_live_needs_handover_alert_when_a_handover_number_is_set(data_dir: Path) -> None:  # noqa: F811
    env = _env(LIVE_KEY)
    _ready_live(data_dir)
    assert cc.validate_business("demo", data_dir=data_dir, environ=env).ok
    _ready_live(data_dir, handover_alert=None)
    r = cc.validate_business("demo", data_dir=data_dir, environ=env)
    assert [c.name for c in r.failed] == ["handover alert template"] and "handover_alert" in r.failed[0].fix
    with pytest.raises(cc.StartupRefused):
        cc.assert_startable("demo", data_dir=data_dir, environ=env)
    # no WhatsApp handover number (email only): not required
    p = data_dir / "demo" / "channels.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["handover"] = {"whatsapp_notify_e164": None, "email": "team@example.com"}
    p.write_text(json.dumps(d), encoding="utf-8")
    r = cc.validate_business("demo", data_dir=data_dir, environ=env)
    assert r.ok and r.get("handover alert template") is None
    # test mode never requires it
    _write_channels(data_dir, "demo", "test")
    assert cc.validate_business("demo", data_dir=data_dir, environ=_env(TEST_KEY)).get(
        "handover alert template") is None


# --------------------------------------------------------------------------- d. SVG images


def _svg(data_dir: Path) -> None:
    p = data_dir / "demo" / "products.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d[0]["image"] = "/products/x.svg"
    d[1]["image"] = "/products/y.webp"
    p.write_text(json.dumps(d), encoding="utf-8")


@pytest.mark.parametrize("target", ["test", "live"])
def test_d_readiness_fails_svg_product_images_with_a_fix(data_dir: Path, target: str) -> None:  # noqa: F811
    _ready_live(data_dir)
    env = _env(LIVE_KEY if target == "live" else TEST_KEY)
    if target == "test":
        _write_channels(data_dir, "demo", "test")
    assert cc.validate_business("demo", target=target, data_dir=data_dir, environ=env).get("product images").ok
    _svg(data_dir)
    r = cc.validate_business("demo", target=target, data_dir=data_dir, environ=env)
    chk = r.get("product images")
    assert chk and not chk.ok and "GR-CLEANSE-150" in chk.detail and "GR-TONER-120" in chk.detail
    assert "JPEG and PNG" in chk.fix and "--images" in chk.fix
    assert "fix: WhatsApp (Meta) only accepts JPEG and PNG" in r.render()


def test_d_importer_warns_on_svg_only_for_whatsapp_businesses(source: Path, tmp_path: Path) -> None:  # noqa: F811
    out = tmp_path / "data" / "demo"
    code, text = _run(source, out)  # the fixture brand uses SVG drawings; no channels.json yet
    assert code == 0 and "WhatsApp" not in text
    cc.save_channels("demo", cc.ChannelsConfig.model_validate({"mode": "demo"}), out.parent)
    code, text = _run(source, out, force=True)  # demo mode without a phone id: still website only
    assert code == 0 and "WhatsApp" not in text
    cc.save_channels("demo", cc.ChannelsConfig.model_validate(
        {"mode": "test", "whatsapp": {"phone_number_id": "123"}}), out.parent)
    code, text = _run(source, out, force=True)
    warnings = [l for l in text.splitlines() if l.startswith("warning:") and "WhatsApp" in l]
    assert code == 0 and warnings and all("SVG" in w and "JPEG and PNG" in w for w in warnings)
    assert len(warnings) == len(re.findall(r"\.svg", (out / "products.json").read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- f. public pool accessor


def test_f_no_code_reaches_into_a_private_db_attribute() -> None:
    for f in PKG.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        for m in re.finditer(r"(\w+)\._db\b|getattr\([^)]*\"_db\"", text):
            assert m.group(0).startswith("self._db"), (f.name, m.group(0))
    from ijoms_agent.repos.sessions import PostgresSessionStore

    class FakeDb:  # never connected; the accessor just hands it out
        pass

    db = FakeDb()
    assert PostgresSessionStore(db).database is db  # type: ignore[arg-type]


# --------------------------------------------------------------------------- h. set-mode workflow


def test_h_set_mode_live_without_secrets_refuses_with_the_hint(data_dir: Path) -> None:  # noqa: F811
    _write_channels(data_dir, "demo", "test")
    _policy_texts(data_dir)
    rc, out = cli(data_dir, "set-mode", "demo", "live", "--approved-by", "Ada", environ={})
    assert rc == 1 and "Refused" in out and "--defer-secret-checks" in out
    assert "fly ssh console" in out and cc.load_channels("demo", data_dir).mode == "test"


def test_h_defer_secret_checks_records_the_approval_and_says_fly_enforces(data_dir: Path) -> None:  # noqa: F811
    _write_channels(data_dir, "demo", "test")
    _policy_texts(data_dir)
    rc, out = cli(data_dir, "set-mode", "demo", "live", "--approved-by", "Ada", "--defer-secret-checks",
                  environ={})
    assert rc == 0, out
    cfg = cc.load_channels("demo", data_dir)
    assert cfg.mode == "live" and cfg.live_approved_by == "Ada" and cfg.live_approved_at is not None
    assert "Secret checks deferred" in out and "enforced at startup on Fly" in out
    assert "paystack key" in out and "whatsapp token" in out and "commit" in out
    # and the startup gate does enforce them
    with pytest.raises(cc.StartupRefused):
        cc.assert_startable("demo", data_dir=data_dir, environ={})
    assert cc.assert_startable("demo", data_dir=data_dir, environ=_env(LIVE_KEY)).mode == "live"


def test_h_defer_never_skips_a_wrong_secret_or_a_non_secret_check(data_dir: Path) -> None:  # noqa: F811
    _write_channels(data_dir, "demo", "test")
    _policy_texts(data_dir)
    # a TEST key is present: that is wrong, not missing, so it cannot be deferred
    rc, out = cli(data_dir, "set-mode", "demo", "live", "--approved-by", "Ada", "--defer-secret-checks",
                  environ={"PAYSTACK_SECRET__DEMO": TEST_KEY})
    assert rc == 1 and cc.load_channels("demo", data_dir).mode == "test"
    # a non-secret failure (no privacy text) is never deferred either
    p = data_dir / "demo" / "policies.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["privacy_text"] = "[PLACEHOLDER] x"
    p.write_text(json.dumps(d), encoding="utf-8")
    rc, out = cli(data_dir, "set-mode", "demo", "live", "--approved-by", "Ada", "--defer-secret-checks",
                  environ={})
    assert rc == 1 and "--defer-secret-checks" not in out.split("NOT READY")[-1]


def test_h_help_texts_explain_where_commands_run() -> None:
    buf = io.StringIO()
    parser = admin.build_parser()
    sub = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
    assert "fly ssh console" in sub.choices["validate"].format_help()
    help_ = sub.choices["set-mode"].format_help()
    assert "--defer-secret-checks" in help_ and "commit" in help_
    assert "fly ssh console" in (admin.__doc__ or "") and buf.getvalue() == ""


# --------------------------------------------------------------------------- P23-BUG-1 / P23-BUG-2 (repo level)

from datetime import timedelta  # noqa: E402

from ijoms_agent.config import Settings, load_settings  # noqa: E402
from ijoms_agent.models import OrderDraft, SessionState  # noqa: E402
from ijoms_agent.reminders import consent  # noqa: E402
from ijoms_agent.repos import ALL_BUSINESSES  # noqa: E402
from ijoms_agent.store import InMemorySessionStore  # noqa: E402
from ijoms_agent.worker import Worker  # noqa: E402
from tests.conftest_pg import *  # noqa: E402,F403  (the ``backend`` fixture)
from tests.conftest_pg import Backend  # noqa: E402


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["collecting", "awaiting_confirmation"])
async def test_bug1_open_order_yes_never_reaches_the_consent_handler(status: str) -> None:
    st = SessionState(business_id="demo", session_id="session-open-order-1")
    st.order = OrderDraft(status=status)
    # returns before touching any storage: the yes belongs to the order
    assert await consent.handle_consent_reply("demo", "C-1", "yes", st) is None


PAYLOAD = {"wa_id": "2348031234567", "message_id": "wamid.1", "kind": "text", "text": "my address",
           "name": "Tolu", "timestamp": 1}


@pytest.mark.anyio
async def test_bug2_completed_inbound_job_drops_text_and_name(backend: Backend) -> None:
    jobs = backend.repos.jobs
    await jobs.enqueue("demo", "inbound_message", dict(PAYLOAD), dedupe_key="a")
    pay = await jobs.enqueue("demo", "payment_confirmation", {"action": "link", "order_id": "ORD-1"},
                             dedupe_key="b")
    for j in await jobs.claim("demo", "w", limit=5):
        assert await jobs.complete("demo", j.id, j.claim_token or "")
    inbound, payment = await jobs.list("demo")
    assert inbound.payload == {"wa_id": "2348031234567", "message_id": "wamid.1", "kind": "text",
                               "timestamp": 1}
    assert payment.id == pay.job_id and payment.payload == {"action": "link", "order_id": "ORD-1"}


@pytest.mark.anyio
async def test_bug2_redact_for_customer_any_status_and_only_that_business(backend: Backend) -> None:
    jobs = backend.repos.jobs
    await jobs.enqueue("demo", "inbound_message", dict(PAYLOAD), dedupe_key="q")  # still queued
    await jobs.enqueue("demo", "send_reminder", {"action": "consent_request", "customer_id": "C-1"},
                       dedupe_key="c")
    await jobs.enqueue("demo", "inbound_message", {**PAYLOAD, "wa_id": "2348000000000"}, dedupe_key="o")
    await jobs.enqueue("demo2", "inbound_message", dict(PAYLOAD), dedupe_key="q")
    assert await jobs.redact_for_customer("demo", customer_id="C-1", wa_id="2348031234567") == 2
    a, c, other = await jobs.list("demo")
    assert a.payload == {"message_id": "wamid.1", "kind": "text", "timestamp": 1, "redacted": True}
    assert c.payload == {"action": "consent_request", "customer_id": "C-1", "redacted": True}
    assert other.payload["text"] == "my address"
    [b] = await jobs.list("demo2")
    assert b.payload == PAYLOAD
    assert await jobs.redact_for_customer("demo") == 0


@pytest.mark.anyio
async def test_bug2_housekeeping_redacts_old_finished_payloads(backend: Backend) -> None:
    jobs, clock = backend.repos.jobs, backend.clock
    await jobs.enqueue("demo", "inbound_message", dict(PAYLOAD), dedupe_key="done", max_attempts=1)
    await jobs.enqueue("demo", "inbound_message", {**PAYLOAD, "message_id": "wamid.2"}, dedupe_key="dead",
                       max_attempts=1)
    j1, j2 = await jobs.claim("demo", "w", limit=2)
    await jobs.complete("demo", j1.id, j1.claim_token or "")
    await jobs.fail("demo", j2.id, j2.claim_token or "", "Boom")
    await jobs.enqueue("demo2", "inbound_message", dict(PAYLOAD), dedupe_key="queued")
    w = Worker(jobs, repos=backend.repos, job_timeout_s=1, lease_s=5, payload_retention_days=7, clock=clock)
    clock.advance(days=6)
    assert await w.housekeeping() == 0
    clock.advance(days=2)
    assert await w.housekeeping() == 2  # done and dead, not the queued one of demo2
    done, dead = await jobs.list("demo")
    assert done.payload == {"message_id": "wamid.1", "kind": "text", "timestamp": 1, "redacted": True}
    assert "wa_id" not in dead.payload and "text" not in dead.payload and dead.status == "dead"
    [queued] = await jobs.list("demo2")
    assert queued.payload == PAYLOAD
    assert await jobs.redact_finished_before(ALL_BUSINESSES, clock()) == 0  # idempotent
    assert w.housekeeping in w._schedulers


def test_bug2_retention_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().job_payload_retention_days == 7
    monkeypatch.setenv("JOB_PAYLOAD_RETENTION_DAYS", "30")
    s = load_settings()
    assert s.job_payload_retention_days == 30
    repos_jobs = object()
    w = Worker.from_settings(s, type("R", (), {"jobs": repos_jobs})())  # type: ignore[arg-type]
    assert w.payload_retention_days == 30 and w.housekeeping in w._schedulers
    monkeypatch.setenv("JOB_PAYLOAD_RETENTION_DAYS", "0")
    w = Worker.from_settings(load_settings(), type("R", (), {"jobs": repos_jobs})())  # type: ignore[arg-type]
    assert w._schedulers == []


@pytest.mark.anyio
async def test_memory_store_deletes_a_customers_sessions() -> None:
    store = InMemorySessionStore()
    for sid, cid in (("session-cust-000001", "C-1"), ("session-cust-000002", "C-2")):
        await store.save(SessionState(business_id="demo", session_id=sid))
        await store.link_customer("demo", sid, cid, "whatsapp")
    await store.save(SessionState(business_id="demo2", session_id="session-cust-000001"))
    await store.link_customer("demo2", "session-cust-000001", "C-1", "whatsapp")
    assert await store.delete_for_customer("demo", "C-1") == 1
    assert await store.get("demo", "session-cust-000001") is None
    assert await store.get("demo", "session-cust-000002") is not None
    assert await store.get("demo2", "session-cust-000001") is not None
