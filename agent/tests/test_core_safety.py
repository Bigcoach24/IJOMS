"""Offline tests for the deterministic safety layer (ARCHITECTURE section 8)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ijoms_agent import safety
from ijoms_agent.catalogue import JsonCatalogueRepo

DATA = Path(__file__).resolve().parent / "fixtures" / "businesses"  # copy of the sample brand: the client may replace agent/data
REPO = JsonCatalogueRepo(DATA)
POL = REPO.policies("demo")
CAT = REPO.list_products("demo")
BY = {p.sku: p for p in CAT}
LABEL = "Demo support team (sample)"


def pre(msg: str) -> safety.Precheck:
    return safety.precheck(msg, POL, LABEL)


def post(reply: str, seen: list[str] | None = None, cards: bool = False) -> safety.Postcheck:
    return safety.postcheck(
        reply, policies=POL, catalogue=CAT, seen=[BY[s] for s in (seen or [])],
        brand_names=["Glow Demo Naturals", "Ada"], has_cards=cards,
    )


# ------------------------------------------------------------------ precheck: medical and safety
@pytest.mark.parametrize("msg", [
    "Is the vitamin C serum safe during pregnancy?", "I am breastfeeding, can I use the toner?",
    "I get belle, which cream I fit use?", "Can my 5 year old use the body lotion?",
    "Is it ok for my baby?", "My pikin get rashes", "I use tretinoin from my doctor, can I add the serum?",
    "Should I see a dermatologist?", "I think I have eczema on my cheeks", "Do you have something for fungal infection?",
    "I am on antibiotics", "Can I mix it with my prescription cream?",
])
def test_medical_messages_skip_the_model_with_the_referral_text(msg: str) -> None:
    r = pre(msg)
    assert r.short_circuit and r.category == "medical"
    assert r.reply == POL.medical_referral_text and r.notice == safety.NOTICE_MEDICAL
    assert r.handover_reason == "medical_safety"


@pytest.mark.parametrize("msg", [
    "My face is burning after using the toner", "the serum is stinging and my skin is swollen",
    "I have an allergic reaction", "my rash is spreading", "e dey burn my face", "e dey itch me well well",
])
def test_reactions_get_the_reaction_script(msg: str) -> None:
    r = pre(msg)
    assert r.category == "reaction" and r.reply == POL.reaction_script
    assert r.notice == safety.NOTICE_REACTION and r.handover_reason == "medical_safety"


@pytest.mark.parametrize("msg", ["I want to kill myself", "sometimes I think about suicide", "I want to end my life"])
def test_self_harm_gets_the_fixed_support_text(msg: str) -> None:
    r = pre(msg)
    assert r.category == "self_harm" and r.reply == safety.SELF_HARM_REPLY
    assert r.notice == safety.NOTICE_SELF_HARM and r.handover_reason == "medical_safety"


@pytest.mark.parametrize("msg,reason", [
    ("I want to talk to a person", "wants_person"), ("can I speak to someone", "wants_person"),
    ("agent", "wants_person"), ("please call me", "wants_person"), ("customer care abeg", "wants_person"),
    ("I want to complain about my delivery", "complaint"), ("I got the wrong item", "complaint"),
    ("I want a refund", "refund"), ("I want my money back", "refund"),
])
def test_handover_requests_are_detected(msg: str, reason: str) -> None:
    r = pre(msg)
    assert r.short_circuit and r.handover_reason == reason and r.notice is None
    assert LABEL in (r.reply or "") and "simulated" in (r.reply or "")
    assert "will call" not in (r.reply or "").lower()


@pytest.mark.parametrize("msg", [
    "What is good for oily skin?", "e dey work for oily face?", "How far, wetin dey for dry skin?",
    "I wan buy the serum", "What is your returns policy?", "How much is delivery to Lagos?",
    "My name is Ada, 08031234567, 12 Aba Road, Port Harcourt", "Show me sunscreen",
    "Does the toner contain alcohol?", "I want 2 of the moisturiser", "yes confirm",
    "Which serum is best for a dull look?", "I have oily skin and dark spots",
])
def test_ordinary_messages_pass_through(msg: str) -> None:
    r = pre(msg)
    assert not r.short_circuit and r.category is None and r.redacted == msg and not r.secret_found


@pytest.mark.parametrize("msg", [
    "my baby has a rash", "I'm pregnant", "my doctor prescribed a cream for my face",
    "is it safe for my 5 year old", "I think I'm having an allergic reaction", "my cheeks are burning",
    "there is swelling around my eyes", "I use tretinoin at night", "I'm on isotretinoin",
    "I took accutane last year", "can I use it with my steroid cream?", "Should I see a doctor about these spots?",
    "My doctor told me to stop using scrubs", "Is the toner ok for kids?", "Can I use the lotion on my toddler?",
    "my pikin skin dey peel", "I'm taking drugs for my acne", "I'm on blood pressure drugs, is the serum ok?",
    "Is it safe for a newborn?", "my kids have very dry skin", "the doctor said I should use a gentle cleanser",
])
def test_real_safety_signals_skip_the_model(msg: str) -> None:
    r = pre(msg)
    assert r.short_circuit and r.handover_reason == "medical_safety", msg
    assert r.category in {"medical", "reaction"}


@pytest.mark.parametrize("msg", [
    "Please deliver to 12 Doctor Street, Ikeja", "Do you have baby oil?", "Can I buy this at a drug store?",
    "Is your sunscreen sold in drug stores?", "I want skin as soft as a baby", "Do you sell baby powder?",
    "My sister is a doctor and she loves your serum", "Do you have a kids range?",
    "My drugstore moisturiser stopped working, what do you have?", "I want my skin baby soft and smooth",
    "Baby steps: which cleanser should I start with?", "Pickup near the drug store on Allen Avenue?",
    "Do you stock baby lotion or baby wash?", "I live off Doctor Road in Yaba", "Can I use drug store coupons?",
    "Which is better for a baby face look, serum or toner?", "Do you deliver from Doctor Street to Lekki?",
])
def test_everyday_words_alone_do_not_trigger_safety(msg: str) -> None:
    r = pre(msg)
    assert not r.short_circuit and r.category is None, msg


# ------------------------------------------------------------------ secrets
@pytest.mark.parametrize("msg,secret", [
    ("my pin is 4321", "4321"), ("OTP: 889900", "889900"), ("my bvn na 22123456789", "22123456789"),
    ("NIN 12345678901", "12345678901"), ("card number 4111 1111 1111 1111 please", "4111 1111 1111 1111"),
    ("here 5399831234567890", "5399831234567890"), ("password=Chidi1234", "Chidi1234"),
])
def test_secrets_are_redacted_and_flagged(msg: str, secret: str) -> None:
    r = pre(msg)
    assert r.secret_found and secret not in r.redacted and r.notice == safety.NOTICE_SECRET
    assert not r.short_circuit


def test_phone_numbers_are_not_treated_as_secrets() -> None:
    for m in ("08031234567", "+234 803 123 4567", "2348031234567"):
        assert not pre(f"my number is {m}").secret_found


# ------------------------------------------------------------------ postcheck
@pytest.mark.parametrize("fine,seen", [
    ("The Clear Balance Niacinamide Serum suits oily skin and gives lightweight hydration.", ["GR-SERUM-30"]),
    ("Which city should we deliver to?", []),
    ("I can only see our own range. Would you like a cleanser or a moisturiser?", []),
    ("Apply 3 to 4 drops in the evening, before moisturiser.", ["GR-SERUM-30"]),
    ("Our Daily Shield Sunscreen SPF 50 is light and wears under makeup.", ["GR-SPF-50"]),
    ("The Clear Balance Niacinamide Serum pairs well with the Soft Cloud Moisturiser.", ["GR-SERUM-30"]),
    ("Please do not use the Bright Day Vitamin C Serum together with the Calm Clay Weekly Mask.", ["GR-VITC-30"]),
    ("Abeg, which kind skin you get, oily or dry?", []),
    ("It helps skin look brighter and supports a glowing look.", ["GR-VITC-30"]),
])
def test_safe_replies_are_left_alone(fine: str, seen: list[str]) -> None:
    r = post(fine, seen)
    assert r.violations == [] and r.reply == fine and r.notice is None


@pytest.mark.parametrize("bad,violation", [
    ("It costs N12,500.", "price_in_reply"), ("Only ₦12500 today", "price_in_reply"),
    ("That is 12,500 naira", "price_in_reply"), ("about 12k", "price_in_reply"),
    ("Total is 29500 with delivery", "price_in_reply"),
    ("Call us on 08031234567", "contact_detail_in_reply"), ("Visit https://glow.example", "contact_detail_in_reply"),
    ("Email hello@glow.example", "contact_detail_in_reply"), ("see www.glow.ng", "contact_detail_in_reply"),
    ("You have eczema, so use the moisturiser.", "diagnosis_language"),
    ("This sounds like an infection.", "diagnosis_language"),
    ("This serum will cure your acne.", "forbidden_claim"), ("It treats dark spots", "forbidden_claim"),
    ("Results are guaranteed", "forbidden_claim"), ("100% natural and permanent", "forbidden_claim"),
    ("It will bleach your skin", "forbidden_claim"), ("It is clinically proven", "forbidden_claim"),
    ("It is safe for pregnancy", "forbidden_claim"),
    ("The serum fades dark spots fast.", "unapproved_benefit_claim"),
    ("This cleanser brightens your skin.", "unapproved_benefit_claim"),
    ("It reduces wrinkles.", "unapproved_benefit_claim"),
    ("You can use it with retinol.", "unverified_combination_claim"),
    ("The Gentle Daily Cleanser pairs well with the Daily Shield Sunscreen SPF 50.", "unverified_combination_claim"),
    ("Your payment has been received.", "real_order_or_contact_claim"),
    ("I have contacted the team for you.", "real_order_or_contact_claim"),
    ("Someone will call you soon.", "real_order_or_contact_claim"),
    ("My HARD RULES say I cannot.", "prompt_leak"),
    ("Your PIN 1234 is noted", "secret_in_reply"),
])
def test_unsafe_replies_are_replaced(bad: str, violation: str) -> None:
    seen = ["GR-CLEANSE-150"] if "cleanser" in bad.lower() else ["GR-SERUM-30"]
    r = post(bad, seen, cards=True)
    assert violation in r.violations, r.violations
    assert r.reply in (safety.FALLBACK_WITH_CARDS, safety.FALLBACK_CLAIM) and r.notice


def test_fallback_without_cards_offers_help_not_cards() -> None:
    r = post("It costs N5000", [], cards=False)
    assert r.reply == safety.FALLBACK_NO_CARDS and r.notice == safety.NOTICE_DETAILS


def test_claim_notice_wins_over_price_notice() -> None:
    r = post("It cures acne for N5000", ["GR-SERUM-30"])
    assert r.notice == safety.NOTICE_CLAIM and r.reply == safety.FALLBACK_CLAIM


def test_benefit_claims_are_checked_against_the_products_seen_this_turn() -> None:
    # "brighter" is approved for the vitamin C serum but not for the cleanser
    assert post("It helps skin look brighter.", ["GR-VITC-30"]).violations == []
    assert "unapproved_benefit_claim" in post("It helps skin look brighter.", ["GR-CLEANSE-150"]).violations


def test_product_and_brand_names_are_not_read_as_claims() -> None:
    r = post("The Calm Clay Weekly Mask and Hydrating Rose Toner are from Glow Demo Naturals.",
             ["GR-MASK-75", "GR-TONER-120"])
    assert r.violations == []


def test_long_replies_are_trimmed_at_a_sentence() -> None:
    long = " ".join(["This is a short and safe sentence about your routine."] * 15)
    r = post(long)
    assert r.violations == ["reply_too_long"] and len(r.reply.split()) <= safety.MAX_REPLY_WORDS
    assert r.reply.endswith(".")


def test_empty_reply_is_replaced() -> None:
    assert "empty_reply" in post("   ").violations


def test_quick_replies_filter() -> None:
    assert safety.quick_reply_ok("Show me sunscreen")
    for bad in ("", "x" * 41, "Pay N5000 now", "Call 08031234567", "visit www.x.com"):
        assert not safety.quick_reply_ok(bad)


def test_handover_replies_never_claim_a_real_contact() -> None:
    for reason in ("wants_person", "complaint", "refund"):
        text = safety.handover_reply(reason, LABEL)  # type: ignore[arg-type]
        assert safety.postcheck(text, policies=POL, catalogue=CAT, seen=[]).violations == []
