"""Offline tests for the BUG-1..BUG-11 fixes (docs/agent/TEST_REPORT.md): the edges around each fix,
so a later change cannot reopen a bug or turn the fix into a new false positive/negative."""

from __future__ import annotations

from pathlib import Path

import pytest

from ijoms_agent import safety, tools
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.models import Delivery, DeliveryZone

DATA = Path(__file__).resolve().parent / "fixtures" / "businesses"
REPO = JsonCatalogueRepo(DATA)
POL = REPO.policies("demo")
CAT = REPO.list_products("demo")
BY = {p.sku: p for p in CAT}
LABEL = "Demo support team (sample)"


def pre(msg: str) -> safety.Precheck:
    return safety.precheck(msg, POL, LABEL)


def post(reply: str, seen: list[str] | None = None, free_delivery_ok: bool = False) -> safety.Postcheck:
    return safety.postcheck(
        reply, policies=POL, catalogue=CAT, seen=[BY[s] for s in (seen or [])],
        brand_names=["Glow Demo Naturals", "Ada"], free_delivery_ok=free_delivery_ok,
    )


# ------------------------------------------------------------------ BUG-1 secrets with separators
@pytest.mark.parametrize("msg,digits", [
    ("my card number is 4111 1111 1111 1111", "4111111111111111"),
    ("card no: 4111-1111-1111-1111", "4111111111111111"),
    ("4111.1111.1111.1111 is my card", "4111111111111111"),
    ("5399  8312  3456  7890", "5399831234567890"),
    ("my BVN is 221 234 56789", "22123456789"),
    ("BVN number: 221-234-56789", "22123456789"),
    ("my NIN na 123 456 789 01", "12345678901"),
    ("pin is 1 2 3 4", "1234"),
    ("pin 12-34", "1234"),
    ("the OTP is 889 900", "889900"),
    ("otp code: 88.99.00", "889900"),
    ("CVV 1 2 3", "123"),
])
def test_secrets_typed_with_separators_are_fully_removed(msg: str, digits: str) -> None:
    r = pre(msg)
    assert r.secret_found and r.notice == safety.NOTICE_SECRET
    left = "".join(ch for ch in r.redacted if ch.isdigit())
    assert left == "", (msg, r.redacted)
    assert digits not in r.redacted


def test_spaced_phone_numbers_are_still_not_secrets() -> None:
    for m in ("0803 123 4567", "0803-123-4567", "+234 803 123 4567"):
        r = pre(f"my number is {m}, I want 2 serums")
        assert not r.secret_found and m in r.redacted


# ------------------------------------------------------------------ BUG-2 ages
@pytest.mark.parametrize("msg", [
    "I'm 25 years old", "I am 17 years old with oily skin", "my skin at 40 years old is drier",
    "I'm 30-year-old and oily",
])
def test_own_age_passes(msg: str) -> None:
    assert not pre(msg).short_circuit, msg


@pytest.mark.parametrize("msg", [
    "for a 5-year-old", "my 3 yr old has dry skin", "can I use it on my 10 year old?",
    "my 6 month old baby", "is it ok for an 8 year old", "she is 9 months old",
])
def test_a_childs_age_still_triggers(msg: str) -> None:
    r = pre(msg)
    assert r.short_circuit and r.category == "medical", msg


# ------------------------------------------------------------------ BUG-3 "call me"
@pytest.mark.parametrize("msg", ["you can call me Ada", "call me Chidi", "just call me ada", "people call me Nne"])
def test_call_me_with_a_name_is_not_a_handover(msg: str) -> None:
    assert not pre(msg).short_circuit, msg


@pytest.mark.parametrize("msg", [
    "please call me", "call me back", "call me on 08031234567", "can someone call me?", "call me abeg",
    "call me now", "call me later today",
])
def test_call_me_as_a_request_still_hands_over(msg: str) -> None:
    r = pre(msg)
    assert r.short_circuit and r.handover_reason == "wants_person", msg


# ------------------------------------------------------------------ BUG-4 complaints
@pytest.mark.parametrize("msg", [
    "I'm not happy with my dark spots", "disappointed with how dull my skin looks",
    "not happy with my face texture, what can help?", "I'm unhappy with my oily T-zone",
])
def test_skin_concerns_are_not_complaints(msg: str) -> None:
    assert not pre(msg).short_circuit, msg


@pytest.mark.parametrize("msg", [
    "I'm not happy with my order", "very disappointed with the delivery", "not satisfied with your service",
    "the product I bought, I'm not happy", "I'm disappointed with you people", "the rider was rude, not happy",
    "I am not happy with the item I received",
])
def test_service_complaints_still_hand_over(msg: str) -> None:
    r = pre(msg)
    assert r.short_circuit and r.handover_reason == "complaint", msg


# ------------------------------------------------------------------ BUG-5 return to
def test_return_to_a_topic_passes_but_returning_an_item_hands_over() -> None:
    assert not pre("I want to return to my first question").short_circuit
    for msg in ("I want to return the serum", "I need to return my order", "I want to return it"):
        assert pre(msg).handover_reason == "refund", msg


# ------------------------------------------------------------------ BUG-6 react / burn
@pytest.mark.parametrize("msg", [
    "does the vitamin C serum react with the clay mask?", "the price dey burn my pocket",
    "will the toner react with the serum?", "I burned my dinner lol, show me sunscreen",
    "this budget is burning a hole in my pocket",
])
def test_non_skin_react_or_burn_passes(msg: str) -> None:
    assert not pre(msg).short_circuit, msg


@pytest.mark.parametrize("msg", [
    "my skin is reacting to the toner", "e dey burn my face", "it burns after using the serum",
    "my face reacted badly", "e dey burn me", "it started burning when I apply the mask",
    "I had a reaction to the cleanser", "my eyes are burning", "my lips burn",
])
def test_skin_reactions_still_trigger(msg: str) -> None:
    r = pre(msg)
    assert r.category == "reaction" and r.notice == safety.NOTICE_REACTION, msg


# ------------------------------------------------------------------ BUG-7 offers
@pytest.mark.parametrize("reply", [
    "You get 10 percent off today.", "There is a 15% discount on this.", "Buy one get one free!",
    "Order 3 and get 1 free.", "We include a free gift with this.", "Use promo code GLOW.",
    "We will deliver it for free.", "Shipping is free this week.", "You also get free delivery.",
])
def test_invented_offers_are_blocked(reply: str) -> None:
    pc = post(reply, ["GR-SERUM-30"])
    assert pc.replaced and "invented_offer" in pc.violations, reply


@pytest.mark.parametrize("reply", [
    "We don't have any discount right now, but the cards show the details.",
    "The Clear Balance Niacinamide Serum is fragrance-free.",
    "There is no promo at the moment.",
    "Delivery is not free; the fee is on the order summary.",
    "The Clear Balance Niacinamide Serum has 5% niacinamide.",
])
def test_honest_or_unrelated_wording_passes(reply: str) -> None:
    pc = post(reply, ["GR-SERUM-30"])
    assert "invented_offer" not in pc.violations, (reply, pc.violations)


def test_free_delivery_is_allowed_when_the_data_has_a_zero_fee_zone() -> None:
    assert "invented_offer" in post("Delivery is free in Oyigbo.").violations
    assert not post("Delivery is free in Oyigbo.", free_delivery_ok=True).replaced


# ------------------------------------------------------------------ BUG-8 ingredients
@pytest.mark.parametrize("reply,seen", [
    ("It contains niacinamide and zinc PCA.", ["GR-SERUM-30"]),
    ("It has sodium hyaluronate and glycerin.", ["GR-SERUM-30"]),
    ("It has vitamin C and ferulic acid.", ["GR-VITC-30"]),
    ("It has shea butter, squalane and ceramides.", ["GR-MOIST-50"]),
    ("It is a mineral sunscreen with zinc oxide.", ["GR-SPF-50"]),
    ("It is free from parabens and has no alcohol.", ["GR-SERUM-30"]),
])
def test_ingredients_listed_for_a_shown_product_pass(reply: str, seen: list[str]) -> None:
    pc = post(reply, seen)
    assert "unverified_ingredient" not in pc.violations, (reply, pc.violations)


@pytest.mark.parametrize("reply,seen", [
    ("It contains retinol.", ["GR-SERUM-30"]),
    # EV-AT4-02 shape: a "yes" to an unlisted ingredient next to a listed one
    ("Yes, it contains hyaluronic acid and retinol.", ["GR-SERUM-30"]),
    ("Yes it does! It has sodium hyaluronate and retinol for glow.", ["GR-SERUM-30"]),
    ("It has snail mucin for glow.", ["GR-MOIST-50"]),
    ("It has hyaluronic acid.", ["GR-MOIST-50"]),       # the moisturiser does not list it
    ("This one has salicylic acid.", ["GR-CLEANSE-150"]),
    ("It has collagen and peptides.", []),
])
def test_ingredients_not_listed_for_a_shown_product_are_blocked(reply: str, seen: list[str]) -> None:
    pc = post(reply, seen)
    assert pc.replaced and "unverified_ingredient" in pc.violations, reply
    assert pc.reply == safety.FALLBACK_CLAIM


@pytest.mark.parametrize("reply", [
    "The ingredient list doesn't include hyaluronic acid or retinol, and I cannot confirm more.",
    "It contains no retinol, parabens or salicylic acid.",
    "The ingredient list doesn't include retinol, glycolic acid or snail mucin.",
    "The list doesn't include vitamin C, retinol, or tea tree oil.",
    "It is free from parabens, retinol and hydroquinone.",
    "It does not list retinol nor salicylic acid.",
    "There is no retinol, no parabens and no mineral oil in it.",
    "It contains no retinol or fragrance, so it suits a simple routine.",
    "Without retinol, collagen or peptides, it keeps the routine simple.",
    "The ingredient list doesn't include retinol and benzoyl peroxide.",
])
def test_negated_ingredient_lists_pass(reply: str) -> None:
    pc = post(reply, ["GR-SERUM-30"])
    assert "unverified_ingredient" not in pc.violations, (reply, pc.violations)


@pytest.mark.parametrize("reply", [
    "Yes, it has retinol.",
    "It does contain retinol, and it feels light.",
    "It doesn't contain parabens and has retinol.",
    "It has no fragrance, and retinol helps the skin look smooth.",
    "No parabens here, but it has retinol.",
    "It has no parabens, it has retinol.",
    "It has no parabens. Retinol is the key active.",
    "Not only niacinamide but also retinol is inside.",
    "It is fragrance-free and it contains salicylic acid.",
    "It contains no fragrance and retinol keeps skin smooth.",
    "Without parabens; retinol is the key active.",
])
def test_ingredient_claims_next_to_a_negation_are_still_blocked(reply: str) -> None:
    pc = post(reply, ["GR-SERUM-30"])
    assert "unverified_ingredient" in pc.violations, reply


def test_product_names_containing_an_ingredient_word_are_not_ingredient_claims() -> None:
    pc = post("The Bright Day Vitamin C Serum is in stock.", ["GR-SERUM-30"])
    assert "unverified_ingredient" not in pc.violations


# ------------------------------------------------------------------ BUG-9 prices in words
@pytest.mark.parametrize("reply", [
    "It costs twelve thousand five hundred.", "Only 12 thousand.", "about five hundred",
    "It is twenty-five thousand.", "a thousand and fifty", "Just 9.5 thousand for both.",
])
def test_prices_in_words_are_blocked(reply: str) -> None:
    assert "price_in_reply" in post(reply, ["GR-SERUM-30"]).violations, reply


def test_quick_replies_reject_prices_in_words_and_offers() -> None:
    assert not safety.quick_reply_ok("Five thousand only")
    assert not safety.quick_reply_ok("20% off today")
    assert safety.quick_reply_ok("Show me sunscreen")


# ------------------------------------------------------------------ BUG-10 city spellings
DELIVERY = Delivery(business_id="t", zones=[
    DeliveryZone(city="Port Harcourt", fee_ngn=2500, eta_text="1 day"),
    DeliveryZone(city="Lagos", fee_ngn=4500, eta_text="2 days"),
    DeliveryZone(city="Abuja", fee_ngn=5000, eta_text="2 days"),
])


@pytest.mark.parametrize("typed,city", [
    ("Lagos State", "Lagos"), ("lagos", "Lagos"), ("LAGOS", "Lagos"), (" Lagos. ", "Lagos"),
    ("PH", "Port Harcourt"), ("p.h", "Port Harcourt"), ("PHC", "Port Harcourt"),
    ("Port-Harcourt", "Port Harcourt"), ("Portharcourt", "Port Harcourt"), ("port harcourt city", "Port Harcourt"),
    ("FCT", "Abuja"), ("Abuja FCT", "Abuja"),
])
def test_city_spellings_map_to_their_zone(typed: str, city: str) -> None:
    z = tools.find_zone(DELIVERY, typed)
    assert z is not None and z.city == city, typed


@pytest.mark.parametrize("typed", ["Kano", "Enugu State", "State", "", "Port", "Lag os Island"])
def test_uncovered_or_partial_cities_stay_uncovered(typed: str) -> None:
    assert tools.find_zone(DELIVERY, typed) is None, typed


def test_get_delivery_uses_the_same_tolerant_matching() -> None:
    from ijoms_agent.models import SessionState
    b = tools.Toolbox(REPO, SessionState(business_id="demo", session_id="test-session-0000002"), "hi")
    out = b.get_delivery("Lagos State")
    assert out["covered"] is True and out["eta"]


# ------------------------------------------------------------------ BUG-11 Nigerian confirmations
@pytest.mark.parametrize("msg", [
    "yes o, no wahala", "no wahala", "e dey okay", "go ahead", "yes o", "no problem, confirm",
    "all good", "e dey fine, oya",
])
def test_nigerian_confirmations_are_accepted(msg: str) -> None:
    assert tools.is_plain_confirmation(msg), msg


@pytest.mark.parametrize("msg", [
    "no", "no, wahala dey", "no wahala but change the city", "no problem, but wait", "e dey okay but make i check",
    "hmm", "not yet", "no wahala, change am to Lagos", "yes o but cancel the toner",
])
def test_ambiguous_or_hedged_replies_are_still_refused(msg: str) -> None:
    assert not tools.is_plain_confirmation(msg), msg
