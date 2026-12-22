"""The website-demo readiness category: needs a Gemini key, never Meta/WhatsApp/Paystack/database."""
from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from ijoms_agent import admin, demo_readiness

AGENT = Path(__file__).resolve().parents[1]
REAL_DATA = AGENT / "data" / "businesses"
FIXTURES = Path(__file__).parent / "fixtures" / "businesses"
KEY = {"GOOGLE_API_KEY": "test-key-not-real"}


def _checks(report):
    return {c.name: c for c in report.checks}


def test_the_shipped_demo_brand_is_ready_with_only_a_gemini_key():
    # No Meta, WhatsApp, Paystack or database variables at all.
    r = demo_readiness.validate_demo("demo", data_dir=REAL_DATA, environ=dict(KEY))
    assert r.ok, r.render()
    assert r.target == "demo"


def test_the_gemini_key_is_the_one_thing_the_demo_needs():
    r = demo_readiness.validate_demo("demo", data_dir=REAL_DATA, environ={})
    assert [c.name for c in r.failed] == ["Gemini key present"]


@pytest.mark.parametrize("flag", ["ENABLE_WHATSAPP", "ENABLE_PAYSTACK", "ENABLE_REMINDERS"])
def test_a_switched_on_integration_fails_the_demo(flag):
    r = demo_readiness.validate_demo("demo", data_dir=REAL_DATA, environ={**KEY, flag: "true"})
    assert not _checks(r)["no live integrations on"].ok


def test_production_needs_an_https_origin():
    env = {**KEY, "APP_ENV": "production"}
    assert not _checks(demo_readiness.validate_demo("demo", data_dir=REAL_DATA, environ=env))[
        "allowed website origins"].ok
    env["ALLOWED_ORIGINS"] = "https://example.org"
    assert demo_readiness.validate_demo("demo", data_dir=REAL_DATA, environ=env).ok


def test_a_brand_that_does_not_warn_visitors_or_looks_real_fails(tmp_path):
    root = tmp_path / "businesses"
    shutil.copytree(FIXTURES, root)
    biz = root / "demo" / "business.json"
    data = json.loads(biz.read_text(encoding="utf-8"))
    data["disclaimer"] = "Welcome!"  # no 'demo', no warning about real details
    data["handover_contact_label"] = "Grace Okoro, Lagos office"
    data["placeholder"] = False
    biz.write_text(json.dumps(data), encoding="utf-8")
    c = _checks(demo_readiness.validate_demo("demo", data_dir=root, environ=dict(KEY)))
    assert not c["labelled as a demo"].ok
    assert not c["handover is simulated"].ok
    assert not c["visitors told not to use real details"].ok


def test_a_medical_claim_in_a_benefit_fails_the_demo(tmp_path):
    root = tmp_path / "businesses"
    shutil.copytree(FIXTURES, root)
    prods = root / "demo" / "products.json"
    data = json.loads(prods.read_text(encoding="utf-8"))
    data[0]["approved_benefits"] = ["Cures acne"]
    prods.write_text(json.dumps(data), encoding="utf-8")
    assert not _checks(demo_readiness.validate_demo("demo", data_dir=root, environ=dict(KEY)))[
        "no medical or guarantee claims"].ok


def test_the_cli_checks_a_demo_business_as_a_demo_and_live_on_request():
    buf = io.StringIO()
    rc = admin.main(["validate", "demo", "--data-dir", str(REAL_DATA)], out=buf, repos=None, environ=dict(KEY))
    assert rc == 0 and "READY for demo" in buf.getvalue()
    buf = io.StringIO()
    rc = admin.main(["validate", "demo", "--for", "live", "--data-dir", str(REAL_DATA)], out=buf, repos=None,
                    environ=dict(KEY))
    assert rc == 1 and "for live" in buf.getvalue()
