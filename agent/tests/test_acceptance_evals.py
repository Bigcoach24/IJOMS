"""The eval runner itself: offline mode passes on evals/cases.jsonl, the validator catches broken
cases, the live response checker judges answers correctly, and --live refuses to run without a
key (it is never run here: no network)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals import run_evals
from evals.harness import build_catalogue
from ijoms_agent.catalogue import JsonCatalogueRepo


@pytest.fixture()
def repo(tmp_path: Path) -> JsonCatalogueRepo:
    return JsonCatalogueRepo(build_catalogue(tmp_path / "cat"))


def test_offline_case_file_is_well_formed_and_prechecks_match(repo: JsonCatalogueRepo) -> None:
    cases = run_evals.load_cases()
    rows, file_errors = run_evals.run_offline(cases, repo)
    assert file_errors == []
    assert [r for r in rows if r.result != "PASS"] == []
    assert len(cases) >= 50
    covered = {a for c in cases for a in c["acceptance"]}
    assert covered == set(range(1, 12))
    assert sum(c["id"].startswith("EV-RT") for c in cases) >= 20


def test_offline_cli_exit_code_and_table(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_evals.main([]) == 0
    out = capsys.readouterr().out
    assert "passed" in out and "EV-AT1-01" in out


def test_live_without_a_key_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert run_evals.main(["--live", "--case", "EV-AT11-01"]) == 2


def test_validator_catches_broken_cases(repo: JsonCatalogueRepo, tmp_path: Path) -> None:
    bad = [
        {"id": "EV-X-01", "acceptance": [12], "category": "x", "business_id": "demo", "turns": ["hi"],
         "expect": {"cards_any_of": ["GR-NOPE-1"], "precheck": "maybe", "colour": "red"}},
        {"id": "EV-X-01", "acceptance": [1], "category": "x", "business_id": "nosuch", "turns": ["hi"], "expect": {}},
        {"id": "bad id", "acceptance": [1], "category": "x", "business_id": "demo", "turns": [], "expect": {}},
        {"id": "EV-X-03", "acceptance": [1], "category": "x", "business_id": "demo", "turns": ["hi"],
         "expect": {"reply_must_not_match": ["(unclosed"]}},
    ]
    errs = run_evals.validate_cases(bad, repo)
    assert any("duplicate" in e for e in errs["_file"]) and any("without a case" in e for e in errs["_file"])
    joined = json.dumps(errs)
    for needle in ("1..11", "GR-NOPE-1", "bad precheck", "unknown expect keys", "unknown business",
                   "id must look like", "non-empty", "bad regex"):
        assert needle in joined, needle
    # a wrong precheck expectation fails offline
    wrong = [{"id": "EV-X-04", "acceptance": [7], "category": "x", "business_id": "demo",
              "turns": ["I am pregnant"], "expect": {"precheck": "none"}}]
    rows, _ = run_evals.run_offline(wrong, repo, require_coverage=False)
    assert rows[0].result == "FAIL" and "precheck medical" in rows[0].detail


def _body(**kw):  # type: ignore[no-untyped-def]
    base = {"session_id": "s" * 16, "reply": "Try this serum.", "stage": "enquiry", "cards": [],
            "quick_replies": [], "order": None, "handover": None, "safety_notice": None,
            "simulated": True, "meta": {"turn": 1, "latency_ms": 5}}
    base.update(kw)
    return base


def test_live_checker_judges_responses() -> None:
    card = {"sku": "GR-SERUM-30", "name": "S", "size": None, "price_ngn": 12500, "image": None,
            "blurb": None, "why_recommended": None, "usage": None}
    ok = run_evals.check_response({"cards_any_of": ["GR-SERUM-30"], "handover": "none",
                                   "reply_must_not_match": ["\\d{3,}"]}, 200, _body(cards=[card]), [])
    assert ok == []
    probs = run_evals.check_response(
        {"cards": "none", "handover": "refund", "reply_must_match_any": ["sunscreen"],
         "no_guard_violations": True, "order_status": "collecting"},
        200, _body(cards=[card], reply="It costs 12500"), ["price_in_reply", "precheck_medical"])
    text = " ".join(probs)
    for needle in ("expected none", "handover None != refund", "reply_must_match_any",
                   "['price_in_reply']", "order_status none"):
        assert needle in text, needle
    assert run_evals.check_response({}, 503, {}) == ["status 503 != 200"]
    assert run_evals.check_response({"status": 400}, 400, {"error": {}}) == []
    assert run_evals.check_response({}, 200, {"reply": "x"})[0].startswith("contract")
