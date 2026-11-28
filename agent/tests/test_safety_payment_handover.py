"""Payment-claim negation in the postcheck, and rotating fixed handover texts (lead decisions after
the voice pass). Offline only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ijoms_agent import safety
from ijoms_agent.models import Policies, Product

FIX = Path(__file__).parent / "fixtures" / "businesses" / "demo"
POL = Policies(**json.loads((FIX / "policies.json").read_text(encoding="utf-8")))
CAT = [Product(**p) for p in json.loads((FIX / "products.json").read_text(encoding="utf-8"))]
LABEL = "Demo support team (sample)"
CLAIM = "real_order_or_contact_claim"


def _violations(text: str) -> list[str]:
    return safety.postcheck(text, policies=POL, catalogue=CAT, seen=[]).violations


@pytest.mark.parametrize("text", [
    "This is a demo, so no payment is taken.",
    "We don't take payment here: it is a simulated demo.",
    "This demo does not take any payment.",
    "Nothing is charged and no payment has been made.",
    "We never collect payment in this demo.",
    "No payment was received, because nothing here is real.",
    "There is no delivery fee or payment taken in this demo.",
    # the approved FAQ answer itself (it used to be replaced by the fallback)
    "This is a demo, so no payment is taken. In a real shop the team would share approved payment "
    "options after you confirm your order.",
])
def test_negated_payment_statements_pass(text: str) -> None:
    assert CLAIM not in _violations(text)


@pytest.mark.parametrize("text", [
    "Payment is taken on delivery.",
    "Great news, your payment has been received.",
    "We take payment on delivery in Lagos.",
    "There is no delivery fee, and payment is taken at the door.",   # "and" ends the negation
    "Don't worry, payment was successful.",                          # idiom, not a negation
    "No stress, we accept payment by transfer.",                     # idiom, not a negation
    "It is not a problem: payment is confirmed.",                    # clause break
    "No fee, so payment is made when it arrives.",                   # "so" hands a claim over
])
def test_payment_claims_are_still_caught(text: str) -> None:
    assert CLAIM in _violations(text)


@pytest.mark.parametrize("reason", ["wants_person", "complaint", "refund"])
def test_handover_texts_rotate_and_keep_every_element(reason: str) -> None:
    texts = [safety.handover_reply(reason, LABEL, turn) for turn in range(1, 7)]  # type: ignore[arg-type]
    for a, b in zip(texts, texts[1:]):
        assert a != b                                   # consecutive turns never get the same text
    assert len(set(texts)) == 3 and texts[0] == texts[3]   # deterministic from the turn count
    for t in texts:
        assert LABEL in t and "simulated" in t and "nobody will actually contact you" in t
        assert "person on the team" in t
        assert _violations(t) == []


def test_a_repeated_person_request_gets_a_different_text() -> None:
    first = safety.precheck("Can I talk to a person?", POL, LABEL, turn=1)
    second = safety.precheck("I still want to talk to a person", POL, LABEL, turn=2)
    assert first.category == second.category == "wants_person"
    assert first.reply and second.reply and first.reply != second.reply
    # no sentence of the first reply comes back in the second
    s1 = {s.strip() for s in first.reply.split(".") if s.strip()}
    s2 = {s.strip() for s in second.reply.split(".") if s.strip()}
    assert not s1 & s2
