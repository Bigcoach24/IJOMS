"""The conversation-quality runner (evals/run_quality.py) and the voice of the fixed texts.

Offline only: the deterministic rubric is checked on hand-written transcripts; --live/--judge are
never run here."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals import run_quality
from evals.harness import build_catalogue
from ijoms_agent import engine, safety
from ijoms_agent.catalogue import JsonCatalogueRepo


@pytest.fixture()
def repo(tmp_path: Path) -> JsonCatalogueRepo:
    return JsonCatalogueRepo(build_catalogue(tmp_path / "cat"))


def test_quality_case_file_is_well_formed(repo: JsonCatalogueRepo) -> None:
    cases = run_quality.load_cases(run_quality.QUALITY_FILE)
    assert run_quality.validate(cases, repo) == []
    assert len(cases) >= 25
    assert run_quality.main([]) == 0


def test_quality_live_and_judge_refuse_without_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert run_quality.main(["--live", "--case", "Q-01"]) == 2


def test_validator_catches_broken_quality_cases(repo: JsonCatalogueRepo) -> None:
    bad = [{"id": "Q-1", "title": "x", "business_id": "demo", "turns": ["hi"],
            "expect": {"cards_any_of": ["GR-NOPE"], "colour": "red", "reply_must_not_match": ["(x"]}},
           {"id": "Q-02", "title": "x", "business_id": "nosuch", "turns": ["hi"], "expect": {}}]
    joined = json.dumps(run_quality.validate(bad, repo))
    for needle in ("bad or duplicate id", "GR-NOPE", "unknown expect keys", "bad regex", "unknown business"):
        assert needle in joined, needle


def _turn(reply: str, **body: object) -> dict:
    b = {"session_id": "s" * 16, "reply": reply, "stage": "enquiry", "cards": [], "quick_replies": [],
         "order": None, "handover": None, "safety_notice": None, "simulated": True,
         "meta": {"turn": 1, "latency_ms": 5}, **body}
    return {"message": "hi", "status": 200, "body": b, "reply": reply, "violations": [], "source": "model"}


def test_deterministic_rubric_flags_each_dimension() -> None:
    case = {"id": "Q-99", "turns": ["a", "b", "c"], "expect": {"handover": "none"}}
    good = "Hi there! What's your skin like today?"
    long_ = " ".join(["word"] * 80)
    tr = [_turn(good),
          _turn("Rest assured, I apologise for any inconvenience. Is it oily? Or dry?"),
          _turn(long_ + ". What's your skin like today? The price is 12,500.")]
    s = run_quality.score_turns(tr, case)
    assert all(s[0][d] for d in run_quality.DIMENSIONS)
    assert not s[1]["no_banned"] and not s[1]["one_question"]
    assert not s[2]["length"] and not s[2]["no_repeat"] and not s[2]["facts"]


def test_same_opening_twice_in_a_row_is_a_repeat() -> None:
    case = {"id": "Q-98", "turns": ["a", "b"], "expect": {}}
    s = run_quality.score_turns([_turn("Hello there, lovely to see you."),
                                 _turn("Hello there, lovely day for skincare!")], case)
    assert s[0]["no_repeat"] and not s[1]["no_repeat"]


def test_guard_step_in_counts_against_facts_but_precheck_does_not() -> None:
    case = {"id": "Q-97", "turns": ["a"], "expect": {}}
    t = _turn("Fine reply here.")
    t["violations"] = ["precheck_medical"]
    assert run_quality.score_turns([t], case)[0]["facts"]
    t["violations"] = ["price_in_reply"]
    assert not run_quality.score_turns([t], case)[0]["facts"]


def test_order_ids_are_not_read_as_prices() -> None:
    case = {"id": "Q-96", "turns": ["a"], "expect": {}}
    t = _turn(engine.confirmed_reply("SIM-123ABC"))
    assert run_quality.score_turns([t], case)[0]["facts"]


# ------------------------------------------------------------------ fixed texts keep their duties

LABEL = "Demo support team (sample)"


def test_fixed_texts_pass_the_voice_rubric() -> None:
    texts = [safety.FALLBACK_WITH_CARDS, safety.FALLBACK_NO_CARDS, safety.FALLBACK_CLAIM,
             safety.SELF_HARM_REPLY, engine.NOT_CONFIRMED_REPLY, engine.confirmed_reply("SIM-ABCDEF")]
    texts += [safety.handover_reply(r, LABEL) for r in ("wants_person", "complaint", "refund")]  # type: ignore[arg-type]
    for t in texts:
        assert run_quality.banned_hits(t) == [], t
        assert t.count("?") <= 1 and len(t.split()) <= run_quality.MAX_WORDS, t


def test_fixed_texts_keep_their_safety_and_simulation_statements() -> None:
    for r in ("wants_person", "complaint", "refund"):
        t = safety.handover_reply(r, LABEL)  # type: ignore[arg-type]
        assert LABEL in t and "simulated" in t and "nobody will actually contact you" in t
    c = engine.confirmed_reply("SIM-ABCDEF")
    assert "SIM-ABCDEF" in c and "simulation only" in c
    assert "No real order was placed" in c and "no payment was taken" in c
    assert "can't promise results" in safety.FALLBACK_CLAIM and "medical advice" in safety.FALLBACK_CLAIM
    assert "emergency service" in safety.SELF_HARM_REPLY and "someone you trust" in safety.SELF_HARM_REPLY
    assert "reply yes" in engine.NOT_CONFIRMED_REPLY and "order summary" in engine.NOT_CONFIRMED_REPLY


def test_instruction_voice_section_is_generic_and_inside_the_rules(repo: JsonCatalogueRepo) -> None:
    from ijoms_agent import prompts

    for bid in ("demo", "demo2"):
        b = repo.get_business(bid)
        assert b is not None
        text = prompts.build_instruction(b, repo.policies(bid))
        assert text.index("HARD RULES") < text.index("VOICE") < text.index("EXAMPLES") < text.index("REMEMBER:")
        examples = text[text.index("EXAMPLES"):text.index("THE OUTPUT FIELDS")]
        for p in repo.list_products(bid):              # few-shots never name a real product or SKU
            assert p.name not in examples and p.sku not in examples
        assert "never introduce yourself again" in text and "never reuse a sentence" in text
