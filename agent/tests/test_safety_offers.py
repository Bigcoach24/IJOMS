"""Offline tests for the invented-offer check: honest negations ("we don't offer discounts", "no promo
code or free delivery") must pass, while real invented offers must still be caught."""

from __future__ import annotations

from pathlib import Path

import pytest

from ijoms_agent import safety
from ijoms_agent.catalogue import JsonCatalogueRepo

DATA = Path(__file__).resolve().parent / "fixtures" / "businesses"
REPO = JsonCatalogueRepo(DATA)
POL = REPO.policies("demo")
CAT = REPO.list_products("demo")
BY = {p.sku: p for p in CAT}


def post(reply: str, free_delivery_ok: bool = False) -> safety.Postcheck:
    return safety.postcheck(
        reply, policies=POL, catalogue=CAT, seen=[BY["GR-SERUM-30"]],
        brand_names=["Glow Demo Naturals", "Ada"], free_delivery_ok=free_delivery_ok,
    )


HONEST = [
    "We don't have any discount right now.",
    "We don’t offer discounts on this serum.",
    "There's no promo code or free delivery for that city.",
    "Sorry, we do not run promotions or coupons at the moment.",
    "We don't do free delivery to Lagos; the fee shows on the order summary.",
    "There isn't a discount, promo code or free gift with this order.",
    "Unfortunately we have no discounts, vouchers or free samples right now.",
    "Delivery isn't free, but the fee is shown before you confirm.",
    "I can't give you a discount or a promo code, sorry.",
    "We never run flash sales or clearance offers.",
    "There are no coupons, and there is no free shipping to Abuja.",
    "Neither a discount nor free delivery is available for that address.",
    "We currently don't have any promo codes, discounts or free delivery offers.",
    "I'm afraid there's no special offer on the toner this week.",
    "Shipping is not free to that city, I'm sorry.",
    "No discount is available, and delivery isn't free for that zone.",
]

INVENTED = [
    "You get 20% off today.",
    "Buy 2 get 1 free!",
    "You also get free delivery.",
    "We don't usually do this but here's 10% off.",
    "We don't usually do this, but you can have free delivery.",
    "No worries, use promo code GLOW10 at checkout.",
    "Don't miss our flash sale this weekend!",
    "Not to worry, the serum is on sale today.",
    "There's no catch: you get a free gift with every order.",
    "I can't believe it, but delivery is free this week.",
    "We have no stock issues and there's a 15% discount on this.",
    "No problem! Shipping is free for you.",
    "We don't charge extra, and you get a discount on your second bottle.",
    "Don't worry, we will deliver it for free.",
    "It doesn't contain fragrance, and there is a 10 percent discount today.",
    "Never mind the fee; free shipping applies.",
]


@pytest.mark.parametrize("reply", HONEST)
def test_honest_negations_pass(reply: str) -> None:
    pc = post(reply)
    assert "invented_offer" not in pc.violations, (reply, pc.violations)


@pytest.mark.parametrize("reply", INVENTED)
def test_invented_offers_are_still_caught(reply: str) -> None:
    pc = post(reply)
    assert pc.replaced and "invented_offer" in pc.violations, reply


def test_free_delivery_allowed_only_with_a_zero_fee_zone() -> None:
    assert "invented_offer" in post("You also get free delivery.").violations
    assert "invented_offer" not in post("You also get free delivery.", free_delivery_ok=True).violations
