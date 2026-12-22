"""Data minimisation: phone numbers are not kept in chat history; the engine loads off the event loop."""
from __future__ import annotations

from pathlib import Path

import pytest

from ijoms_agent import safety
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.models import SessionState
from ijoms_agent.service import _LazyEngine

FIXTURES = Path(__file__).parent / "fixtures" / "businesses"

PHONES = [
    "0803 123 4567",
    "08031234567",
    "+2348031234567",
    "+234 803 123 4567",
    "0803-123-4567",
    "2348031234567",
    "(0803) 123 4567",
]
NOT_PHONES = [
    "I want 2 of the serum",
    "my budget is 15000 naira",
    "order 12345678 please",
    "I am 25 years old",
    "call me at 5pm",
    "number 0000000000",
    "The price was 8500 and 12000",
]


@pytest.mark.parametrize("phone", PHONES)
def test_phone_numbers_are_masked(phone):
    out = safety.mask_phones(f"my number is {phone}, thanks")
    assert "[phone number]" in out
    assert "803" not in out
    assert out.endswith(", thanks")


@pytest.mark.parametrize("text", NOT_PHONES)
def test_other_numbers_are_left_alone(text):
    assert safety.mask_phones(text) == text


def test_two_numbers_in_one_message_are_both_masked():
    out = safety.mask_phones("call 08031234567 or 07012345678")
    assert out == "call [phone number] or [phone number]"


@pytest.mark.anyio
async def test_the_phone_is_not_kept_in_the_stored_history():
    from ijoms_agent import engine

    repo = JsonCatalogueRepo(FIXTURES)
    business = repo.get_business("demo")
    state = SessionState(business_id="demo", session_id="privacycheck0000001")
    # This message is answered by a code-level rule (a request for a person), so no model is called.
    result = await engine.run_turn(business, repo, state, "I want to talk to a person, my number is 0803 123 4567")
    kept = " ".join(t.text for t in result.state.turns)
    assert "803" not in kept and "[phone number]" in kept


@pytest.mark.anyio
async def test_lazy_engine_loads_once_in_a_thread(monkeypatch):
    eng = _LazyEngine()
    calls = []
    real = eng._load
    monkeypatch.setattr(eng, "_load", lambda: (calls.append(1), real())[1])
    await eng.warm()
    await eng.warm()
    assert len(calls) == 1 and eng._fn is not None
