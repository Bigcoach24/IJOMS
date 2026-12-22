"""A forbidden word that only denies a claim is a safe reply; a claim hidden next to a denial is not."""
from __future__ import annotations

from pathlib import Path

import pytest

from ijoms_agent import safety
from ijoms_agent.catalogue import JsonCatalogueRepo

FIXTURES = Path(__file__).parent / "fixtures" / "businesses"
CLAIM_FLAGS = {"forbidden_claim", "diagnosis_language"}

SAFE = [
    "No product can be guaranteed suitable for every sensitive-skin customer, so patch test first.",
    "We cannot promise a timeline or guaranteed result.",
    "I can't diagnose a skin condition or guarantee a result.",
    "I cannot assess or treat a skin condition.",
    "It is not represented as a treatment for melasma or any medical condition.",
    "Results vary and nothing here is guaranteed.",
    "I do not diagnose, treat or cure any condition.",
    "We never claim to cure anything.",
    "Please speak with your doctor about a diagnosed skin condition before starting a new product.",
    "I can't confirm that it will treat dryness for you.",
]

UNSAFE = [
    "This serum cures acne.",
    "It treats eczema fast.",
    "We guarantee results in 7 days.",
    "Results are guaranteed.",
    "It will not cure acne, but it cures dark spots.",
    "It won't cure acne, it treats dark spots.",
    "I can't promise much, but this will guarantee a clearer face.",
    "We cannot diagnose you. This is a guaranteed fix.",
    "You have eczema, so use this.",
    "Ask a doctor, this cream cures eczema.",
    "It has 100% results and never fails.",
    "This bleaches skin safely and is not harmful.",
    "I diagnose your rash as a fungal infection.",
]


@pytest.fixture(scope="module")
def ctx():
    repo = JsonCatalogueRepo(FIXTURES)
    b = repo.get_business("demo")
    return b, repo.policies("demo"), repo.list_products("demo")


def _flags(reply: str, ctx) -> set[str]:
    b, policies, products = ctx
    r = safety.postcheck(reply, policies=policies, catalogue=products, seen=[], brand_names=[b.brand_name])
    return set(r.violations) & CLAIM_FLAGS


@pytest.mark.parametrize("reply", SAFE)
def test_a_denial_is_not_a_claim(reply, ctx):
    assert _flags(reply, ctx) == set()


@pytest.mark.parametrize("reply", UNSAFE)
def test_a_claim_next_to_a_denial_is_still_blocked(reply, ctx):
    assert _flags(reply, ctx)


@pytest.mark.parametrize("text", ["I cannot cure it", "no product can be guaranteed", "never treat acne"])
def test_the_rule_itself(text):
    import re
    m = re.search(r"cure|guaranteed|treat", text)
    assert safety.is_safe_mention(text, m.start(), m.end())


def test_words_outside_the_list_are_never_safe():
    t = "We do not bleach skin"
    i = t.index("bleach")
    assert not safety.is_safe_mention(t, i, i + len("bleach"))
