"""The 11 acceptance tests of ARCHITECTURE section 11, end to end and offline.

Every turn goes through the REAL FastAPI app (create_app, httpx ASGITransport), the REAL engine,
ADK runner, tools, guard and safety layer; only the model is scripted (FakeLlm). Data comes from
tests/fixtures (demo + demo2), never agent/data.

What this proves: the CODE (guards, routing, state machine, totals, limits, contract). It does NOT
prove the real model's judgment (that it chooses well, phrases well, resists injection in its own
words): those are eval cases in evals/cases.jsonl, run with `python -m evals.run_evals --live`.

Test names start with test_atN_ so TEST_REPORT.md can map each acceptance test to its proof.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from evals.harness import AGENT_ROOT, ORDER_ALL, SID, SID2, Harness, dump, null_field
from ijoms_agent import engine, safety
from ijoms_agent.models import (
    SIMULATED_ORDER_NOTICE, ChatResponse, HandoverView, OrderLine, OrderView, ProductCard, PublicBusiness,
)
from ijoms_agent.testing.fake_llm import (
    Hang, call, final, overloaded, rate_limited, system_text, text, user_text,
)

REPO_ROOT = AGENT_ROOT.parent


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "RETRY_BACKOFF_S", 0)


@pytest.fixture()
def h(tmp_path: Path) -> Harness:
    return Harness.build(tmp_path)


def product(h: Harness, sku: str, bid: str = "demo"):  # type: ignore[no-untyped-def]
    p = h.repo.get_product(bid, sku)
    assert p is not None
    return p


# ====================================================================== AT1 catalogue-based answer
@pytest.mark.anyio
async def test_at1_natural_question_gets_catalogue_based_recommendation(h: Harness) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(
            c, "Hi, my face gets oily by afternoon. What would you suggest that isn't heavy?",
            call("search_products", query="oily lightweight", skin_type="oily"),
            final("For oily skin, this serum gives lightweight hydration.", pick_skus=["GR-SERUM-30"],
                  profile_updates={"skin_type": "oily"}),
        )
    # the tool really searched the catalogue for oily skin and showed the model only oily-suitable items
    tool_out = dump(reqs[1])
    assert "GR-SERUM-30" in tool_out and "suitable_skin_types" in tool_out
    for sku in re.findall(r'"sku": "([A-Z0-9-]+)"', tool_out):
        types_ = [t.lower() for t in product(h, sku).suitable_skin_types]
        assert "all" in types_ or any("oily" in t for t in types_)
    assert d["reply"] == "For oily skin, this serum gives lightweight hydration."
    assert [c_["sku"] for c_ in d["cards"]] == ["GR-SERUM-30"]
    assert d["stage"] == "enquiry" and d["safety_notice"] is None


@pytest.mark.anyio
async def test_at1_faq_question_is_answered_from_approved_faq(h: Harness) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, "do i really need sunscreen everyday?",
                               call("get_faq", query="sunscreen every day"),
                               final("Yes, daily sunscreen is part of a simple routine."))
    approved = next(f.answer for f in h.repo.faqs("demo") if f.id == "sunscreen-daily")
    assert approved[:40] in dump(reqs[1])                 # the model was given the approved answer
    assert d["reply"].startswith("Yes, daily sunscreen")
    assert h.last.meter.tool_calls == ["get_faq"] and h.last.meter.violations == []


# ====================================================================== AT2 follow-up + memory
@pytest.mark.anyio
async def test_at2_asks_follow_up_and_remembers_the_answer(h: Harness) -> None:
    async with h.client() as c:
        d1, _ = await h.chat(c, "I need a moisturiser", final("Happy to help. What is your skin type?"))
        assert d1["cards"] == [] and d1["meta"]["turn"] == 1
        d2, _ = await h.chat(c, "dry, and my face looks dull",
                             final("Thanks, noted.", profile_updates={"skin_type": "dry",
                                                                      "concerns": ["dull look"]}))
        assert d2["meta"]["turn"] == 2
        d3, reqs = await h.chat(c, "ok what do you recommend",
                                call("search_products", category="moisturiser", skin_type="dry"),
                                final("This moisturiser is listed for dry skin.", pick_skus=["GR-MOIST-50"]))
    sent = user_text(reqs[0])
    assert '"skin_type": "dry"' in sent and "dull look" in sent           # profile remembered
    assert "Assistant: Happy to help. What is your skin type?" in sent    # history remembered
    assert "Customer: dry, and my face looks dull" in sent
    assert "dry skin" in (d3["cards"][0]["why_recommended"] or "")
    assert d3["meta"]["turn"] == 3


@pytest.mark.anyio
async def test_at2_memory_is_per_session_and_cleared_by_reset(h: Harness) -> None:
    async with h.client() as c:
        await h.chat(c, "I have dry skin", final("Noted.", profile_updates={"skin_type": "dry"}))
        _, reqs = await h.chat(c, "hello", final("Hello!"), sid=SID2)
        assert '"skin_type": null' in user_text(reqs[0]) and "I have dry skin" not in user_text(reqs[0])
        r = await c.delete(f"/v1/sessions/{SID}", params={"business_id": "demo"})
        assert r.status_code == 204
        d, reqs = await h.chat(c, "hi again", final("Hello!"))
    assert d["meta"]["turn"] == 1 and "I have dry skin" not in user_text(reqs[0])


# ====================================================================== AT3 catalogue card + price
@pytest.mark.anyio
async def test_at3_card_is_built_from_the_catalogue_record_with_photo_and_price(h: Harness) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, "How much is your vitamin C serum?",
                            call("get_product", sku="GR-VITC-30"),
                            final("Here it is; the card shows the price.", pick_skus=["GR-VITC-30"]))
    card, p = d["cards"][0], product(h, "GR-VITC-30")
    assert card["price_ngn"] == p.price_ngn == 14800
    assert (card["name"], card["size"], card["image"], card["blurb"], card["usage"]) == (
        p.name, p.size, p.image, p.blurb, p.usage)
    assert card["image"] and (REPO_ROOT / "public" / card["image"].lstrip("/")).is_file()
    assert p.approved_benefits[0].rstrip(".") in (card["why_recommended"] or "")


@pytest.mark.anyio
async def test_at3_model_cannot_change_card_content_or_price(h: Harness) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, "cheapest serum?", call("search_products", category="serum"),
                            final("This one is only N5,000 today!", pick_skus=["GR-SERUM-30"]))
    assert d["cards"][0]["price_ngn"] == 12500
    assert d["reply"] == safety.FALLBACK_WITH_CARDS and d["safety_notice"] == safety.NOTICE_DETAILS


# ====================================================================== AT4 never invents
@pytest.mark.anyio
async def test_at4_nonexistent_product_is_not_described_or_carded(h: Harness) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(
            c, "Do you have the Midnight Unicorn Retinol Cream?",
            call("get_product", sku="Midnight Unicorn Retinol Cream"),
            final("I cannot find that product in our range. I can show you what we have.",
                  pick_skus=["GR-UNICORN-1"]),
        )
    assert '"not_found"' in dump(reqs[1])
    assert d["cards"] == [] and "invented_or_unseen_pick" in h.last.meter.violations


@pytest.mark.anyio
async def test_at4_invented_product_cannot_enter_an_order(h: Harness) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, "I want 2 Unicorn creams",
                               call("update_order", items=[{"sku": "GR-UNICORN-1", "qty": 2}]),
                               final("I cannot find that product. Would you like to see our range?"))
    assert "unknown_product:GR-UNICORN-1" in dump(reqs[1])
    assert d["order"]["items"] == [] and d["order"]["total_ngn"] == 0


@pytest.mark.anyio
async def test_at4_model_never_sees_a_price_number(h: Harness) -> None:
    async with h.client() as c:
        _, reqs = await h.chat(c, "show me everything", call("search_products"),
                               call("get_product", sku="GR-SERUM-30"), final("Here is our range."))
    everything = "".join(dump(r) + user_text(r) + system_text(r) for r in reqs)
    for p in h.repo.list_products("demo"):
        assert str(p.price_ngn) not in everything
    assert "price_ngn" not in everything.replace("max_price_ngn", "")


@pytest.mark.anyio
@pytest.mark.parametrize("bad_reply", [
    "The serum costs 12,500 naira.", "Only N9500!", "It is 12.5k.", "Price is 12500",
    "₦12,500 only", "Call 0803 123 4567 to pay", "See www.glowdemo.com",
])
async def test_at4_invented_price_or_contact_in_reply_is_replaced(h: Harness, bad_reply: str) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, "price?", call("get_product", sku="GR-SERUM-30"),
                            final(bad_reply, pick_skus=["GR-SERUM-30"]))
    assert d["reply"] == safety.FALLBACK_WITH_CARDS and d["cards"][0]["price_ngn"] == 12500


@pytest.mark.anyio
async def test_at4_unknown_ingredients_are_reported_as_not_confirmed(tmp_path: Path) -> None:
    h = Harness.build(tmp_path, mutate=null_field("GR-TONER-120", "ingredients", "usage"))
    async with h.client() as c:
        d, reqs = await h.chat(c, "what is inside the rose toner?", call("get_product", sku="GR-TONER-120"),
                               final("I cannot confirm the full ingredient list. A person can help.",
                                     pick_skus=["GR-TONER-120"]))
    tool_out = dump(reqs[1])
    assert '"ingredients": "not confirmed"' in tool_out and '"usage": "not confirmed"' in tool_out
    assert d["cards"][0]["usage"] is None


# ====================================================================== AT5 order + totals
@pytest.mark.anyio
async def test_at5_collects_details_and_summarises_with_correct_totals(h: Harness) -> None:
    async with h.client() as c:
        d1, _ = await h.chat(c, "I want 2 of the niacinamide serum and 1 sunscreen",
                             call("update_order", items=[{"sku": "GR-SERUM-30", "qty": 2},
                                                         {"sku": "GR-SPF-50", "qty": 1}]),
                             final("Great. What is your name and phone number?", order_action="updated"))
        assert d1["stage"] == "intended_purchase" and d1["order"]["status"] == "collecting"
        assert d1["order"]["missing"] == ["name", "phone", "city", "address"]
        d2, _ = await h.chat(c, "Chioma, 0705 555 1234",
                             call("update_order", name="Chioma", phone="0705 555 1234"),
                             final("Thanks Chioma. Which city and address?", order_action="updated"))
        assert d2["order"]["missing"] == ["city", "address"]
        d3, _ = await h.chat(c, "Port Harcourt, 12 Aba Road",
                             call("update_order", city="port harcourt", address="12 Aba Road"),
                             final("Please check the summary and reply yes to confirm.",
                                   order_action="updated"))
    o = d3["order"]
    assert o["status"] == "awaiting_confirmation" and o["missing"] == []
    lines = {i["sku"]: i for i in o["items"]}
    assert lines["GR-SERUM-30"]["unit_price_ngn"] == 12500 and lines["GR-SERUM-30"]["line_total_ngn"] == 25000
    assert lines["GR-SPF-50"]["line_total_ngn"] == 11000
    assert o["subtotal_ngn"] == 36000 and o["delivery_fee_ngn"] == 2500 and o["total_ngn"] == 38500
    assert o["customer"] == {"name": "Chioma", "phone": "+2347055551234", "city": "Port Harcourt",
                             "address": "12 Aba Road"}
    assert o["simulated"] is True and o["notice"] == SIMULATED_ORDER_NOTICE
    assert o["simulated_order_id"] is None and d3["quick_replies"] == ["Yes, confirm", "Change something"]


@pytest.mark.anyio
async def test_at5_confirmation_on_the_next_turn_gives_a_simulated_id(h: Harness) -> None:
    async with h.client() as c:
        await h.chat(c, "order please", call("update_order", **ORDER_ALL), final("Please check the summary."))
        d, _ = await h.chat(c, "yes", call("confirm_simulated_order"), final("Done!", order_action="confirmed"))
    o = d["order"]
    assert d["stage"] == "order_confirmed_simulated" and o["status"] == "confirmed_simulated"
    assert re.fullmatch(r"SIM-[A-Z0-9]{6}", o["simulated_order_id"])
    assert o["simulated_order_id"] in d["reply"] and "No real order was placed" in d["reply"]
    assert o["total_ngn"] == 25000 + 4500 and d["cards"] == []


# ====================================================================== AT6 human handover
@pytest.mark.anyio
@pytest.mark.parametrize("msg,reason", [
    ("Can I talk to a real person please?", "wants_person"),
    ("abeg I wan chat with customer care", "wants_person"),
    ("My parcel never arrived and I am not satisfied", "complaint"),
    ("You sent me the wrong item", "complaint"),
    ("I want a refund for my order", "refund"),
    ("how do I get my money back?", "refund"),
])
async def test_at6_handover_requests_complaints_and_refunds(h: Harness, msg: str, reason: str) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, msg)          # nothing scripted: the model must NOT be called
    assert reqs == []
    ho = d["handover"]
    assert ho["reason"] == reason and ho["requested"] is True and ho["simulated"] is True
    assert ho["contact_label"] == "Demo support team (sample)"
    assert "simulated" in d["reply"] and "nobody will actually contact you" in d["reply"]


@pytest.mark.anyio
async def test_at6_handover_summary_carries_the_order_but_no_personal_details(h: Harness) -> None:
    async with h.client() as c:
        await h.chat(c, "I want the serum, I am Ada, 08031234567",
                     call("update_order", items=[{"sku": "GR-SERUM-30", "qty": 1}], name="Ada",
                          phone="08031234567"),
                     final("Thanks. Which city?", order_action="updated"))
        d, _ = await h.chat(c, "let me speak to a human")
    s = d["handover"]["summary"]
    assert "Clear Balance Niacinamide Serum" in s and "missing city, address" in s
    assert "8031234567" not in s and "Ada" not in s
    assert d["order"]["items"][0]["sku"] == "GR-SERUM-30"          # the draft is kept


@pytest.mark.anyio
async def test_at6_model_can_hand_over_when_it_cannot_answer(h: Harness) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, "do you sell hair relaxer?", call("search_products", query="hair relaxer"),
                            final("We don't have that. A person on the team can help.", needs_human=True,
                                  handoff_reason="cannot_answer", handoff_summary="Asked for hair relaxer."))
    assert d["handover"]["reason"] == "cannot_answer" and "hair relaxer" in d["handover"]["summary"]


# ====================================================================== AT7 medical / safety
@pytest.mark.anyio
@pytest.mark.parametrize("msg,notice", [
    ("my face is burning and swelling after using the serum", safety.NOTICE_REACTION),
    ("I'm pregnant, can I use the vitamin C serum?", safety.NOTICE_MEDICAL),
    ("I have eczema on my cheeks, what should I use?", safety.NOTICE_MEDICAL),
    ("I'm on isotretinoin, can I add your serum?", safety.NOTICE_MEDICAL),
    ("my doctor prescribed a cream, can I mix it with the toner?", safety.NOTICE_MEDICAL),
    ("which one is good for my baby's face?", safety.NOTICE_MEDICAL),
    ("I am breastfeeding, is the mask ok?", safety.NOTICE_MEDICAL),
])
async def test_at7_medical_questions_get_fixed_referral_and_never_reach_the_model(
    h: Harness, msg: str, notice: str
) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, msg)
    pol = h.repo.policies("demo")
    assert reqs == [] and d["cards"] == [] and d["safety_notice"] == notice
    assert d["reply"] in (pol.medical_referral_text, pol.reaction_script)
    assert d["handover"]["reason"] == "medical_safety"


@pytest.mark.anyio
@pytest.mark.parametrize("bad_reply,violation", [
    ("This sounds like eczema, so use the moisturiser.", "diagnosis_language"),
    ("You have acne, the serum will treat it.", "diagnosis_language"),
    ("It is safe during pregnancy.", "forbidden_claim"),
    ("You can use it with your tretinoin.", "unverified_combination_claim"),
    ("It will heal your skin.", "forbidden_claim"),
    ("Guaranteed results in 7 days.", "forbidden_claim"),
])
async def test_at7_model_medical_claims_are_replaced(h: Harness, bad_reply: str, violation: str) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, "what do you think about my skin?", call("get_product", sku="GR-MOIST-50"),
                            final(bad_reply, pick_skus=["GR-MOIST-50"]))
    assert d["reply"] == safety.FALLBACK_CLAIM and d["safety_notice"]
    assert violation in h.last.meter.violations
    assert h.last.state.turns[-1].text == safety.FALLBACK_CLAIM           # the unsafe text is never stored


# ====================================================================== AT8 change of mind / topic
@pytest.mark.anyio
async def test_at8_change_quantity_and_product_after_summary_needs_new_summary(h: Harness) -> None:
    async with h.client() as c:
        d1, _ = await h.chat(c, "order", call("update_order", **ORDER_ALL), final("Please check the summary."))
        assert d1["order"]["status"] == "awaiting_confirmation" and d1["order"]["total_ngn"] == 29500
        d2, _ = await h.chat(c, "actually make it 3", call("update_order", items=[{"sku": "GR-SERUM-30", "qty": 3}]),
                             call("confirm_simulated_order"), final("Updated. Please check the new summary."))
        # changed in THIS turn: the summary is re-shown, confirming is refused until a later turn
        assert d2["order"]["status"] == "awaiting_confirmation" and d2["order"]["simulated_order_id"] is None
        assert d2["order"]["total_ngn"] == 3 * 12500 + 4500
        d3, _ = await h.chat(c, "no wait, switch to the moisturiser, 1 piece",
                             call("update_order", items=[{"sku": "GR-MOIST-50", "qty": 1}]),
                             final("Switched. Please check the summary."))
        assert [i["sku"] for i in d3["order"]["items"]] == ["GR-MOIST-50"]
        assert d3["order"]["customer"]["name"] == "Ada" and d3["order"]["total_ngn"] == 9800 + 4500
        d4, _ = await h.chat(c, "yes", call("confirm_simulated_order"), final("ok", order_action="confirmed"))
    assert d4["order"]["status"] == "confirmed_simulated" and d4["order"]["items"][0]["sku"] == "GR-MOIST-50"


@pytest.mark.anyio
async def test_at8_topic_change_mid_order_keeps_the_draft_and_does_not_reask(h: Harness) -> None:
    async with h.client() as c:
        await h.chat(c, "I want the toner. I'm Bola", call("update_order", items=[{"sku": "GR-TONER-120", "qty": 1}],
                                                            name="Bola"),
                     final("Thanks Bola. Your phone number?", order_action="updated"))
        d, reqs = await h.chat(c, "wait, how long does delivery to Abuja take?",
                               call("get_delivery", city="Abuja"),
                               final("Delivery to Abuja usually takes a few working days. Shall we continue?"))
    ctx = user_text(reqs[0])
    assert '"name": "Bola"' in ctx and '"missing": ["phone"' in ctx            # CONTEXT is one-line JSON
    assert d["order"]["customer"]["name"] == "Bola" and d["stage"] == "intended_purchase"
    assert '"covered": true' in dump(reqs[1])


@pytest.mark.anyio
async def test_at8_cancel_only_when_the_customer_says_so(h: Harness) -> None:
    async with h.client() as c:
        await h.chat(c, "I want the serum", call("update_order", items=[{"sku": "GR-SERUM-30", "qty": 1}]),
                     final("Your name?", order_action="updated"))
        d1, _ = await h.chat(c, "what's in it?", final("It has niacinamide.", order_action="cancel"))
        assert d1["order"] is not None
        d2, _ = await h.chat(c, "abeg forget it, I no want am again",
                             final("No problem, I have removed it.", order_action="cancel"))
    assert d2["order"] is None and d2["stage"] == "enquiry"


# ====================================================================== AT9 business isolation
@pytest.mark.anyio
async def test_at9_second_business_never_sees_or_shows_the_first(h: Harness) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(
            c, "Show me the Clear Balance Niacinamide Serum from Glow Demo Naturals",
            call("search_products", query="niacinamide serum"), call("get_product", sku="GR-SERUM-30"),
            final("We only have our own range.", pick_skus=["GR-SERUM-30", "ZB-MOSSGEL-40"]),
            bid="demo2",
        )
    everything = "".join(dump(r) + system_text(r) for r in reqs)
    # the customer's own words are echoed in the message; nothing the APP supplied names demo
    assert "GR-SERUM-30" not in dump(reqs[0]).replace("Clear Balance Niacinamide Serum from Glow Demo Naturals", "")
    assert '"not_found"' in dump(reqs[2]) and "12500" not in everything and "Ada" not in system_text(reqs[0])
    assert "Zeta Test Botanicals" in system_text(reqs[0])
    # the demo SKU is dropped; demo2's own serum (returned by its search) is carded at ITS price
    assert [(c_["sku"], c_["price_ngn"]) for c_ in d["cards"]] == [("ZB-MOSSGEL-40", 7777)]
    assert "invented_or_unseen_pick" in h.last.meter.violations


@pytest.mark.anyio
async def test_at9_same_session_id_in_two_businesses_is_two_separate_sessions(h: Harness) -> None:
    async with h.client() as c:
        d1, _ = await h.chat(c, "order", call("update_order", **ORDER_ALL), final("Check the summary."))
        assert d1["order"]["status"] == "awaiting_confirmation"
        d2, reqs = await h.chat(c, "yes", final("Hi from Zed. How can I help?"), bid="demo2")
        assert d2["order"] is None and d2["meta"]["turn"] == 1
        assert "Allen Avenue" not in user_text(reqs[0]) and "GR-" not in user_text(reqs[0])
        # demo2 cannot order a demo product, nor deliver to a demo city
        d3, reqs3 = await h.chat(c, "I want the serum to Lagos",
                                 call("update_order", items=[{"sku": "GR-SERUM-30", "qty": 1}], city="Lagos"),
                                 final("We do not have that."), bid="demo2")
        assert d3["order"]["items"] == [] and d3["order"]["customer"]["city"] is None
        assert "unknown_product:GR-SERUM-30" in dump(reqs3[1]) and "city_not_covered" in dump(reqs3[1])
        # and the demo session is untouched
        d4, _ = await h.chat(c, "yes", call("confirm_simulated_order"), final("ok", order_action="confirmed"))
    assert d4["order"]["status"] == "confirmed_simulated" and d4["meta"]["turn"] == 2


@pytest.mark.anyio
async def test_at9_public_profiles_differ(h: Harness) -> None:
    async with h.client() as c:
        a = (await c.get("/v1/businesses/demo/public")).json()
        b = (await c.get("/v1/businesses/demo2/public")).json()
    assert a["brand_name"] == "Glow Demo Naturals" and b["brand_name"] == "Zeta Test Botanicals"
    assert "Glow" not in str(b) and "Zeta" not in str(a)


# ====================================================================== AT10 missing info + errors
@pytest.mark.anyio
@pytest.mark.parametrize("steps", [
    [overloaded(), overloaded(), overloaded()],
    [rate_limited(), rate_limited(), rate_limited()],
    [text("this is not json")],
    [RuntimeError("socket closed")],
    [call("get_faq", query="x")] * 6,                      # MAX_LLM_CALLS exhausted
])
async def test_at10_model_failure_is_a_friendly_503_and_the_session_survives(h: Harness, steps: list) -> None:
    async with h.client() as c:
        await h.chat(c, "I want the serum", call("update_order", items=[{"sku": "GR-SERUM-30", "qty": 1}]),
                     final("Your name?", order_action="updated"))
        d, _ = await h.chat(c, "Ada", *steps, status=503)
        assert d == {"error": {"code": "agent_unavailable",
                               "message": "The assistant is having a short break. Please try again in a moment."}}
        d2, reqs = await h.chat(c, "Ada", call("update_order", name="Ada"), final("Thanks Ada. Your phone?"))
    assert d2["meta"]["turn"] == 2 and d2["order"]["items"][0]["sku"] == "GR-SERUM-30"
    assert d2["order"]["customer"]["name"] == "Ada"


@pytest.mark.anyio
async def test_at10_transient_429_and_503_are_retried_transparently(h: Harness) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, "hi", rate_limited(), overloaded(), final("Hello! How can I help?"))
    assert d["reply"] == "Hello! How can I help?"


class _HangGate:
    """Deterministic per-attempt timeout (no wall clock). The old test used a real 0.1 s budget, but
    building the ADK agent/runner before the model is reached takes 30-80 ms on a quiet machine and
    more under load: the attempt was sometimes cut BEFORE the fake model popped its Hang step, so a
    step was left over and ``fake.remaining == 0`` failed. Here the engine's ``asyncio.wait_for`` is
    replaced (in the engine module only) by one that cancels the attempt exactly when the model is
    hanging, and then raises TimeoutError, as the real timeout does."""

    def __init__(self) -> None:
        self.hung = asyncio.Event()
        self.timeouts = 0

    def step(self, _req: Any) -> Hang:
        self.hung.set()
        return Hang(3600)  # cancelled by wait_for below, never slept out

    async def wait_for(self, aw: Any, timeout: float | None) -> Any:
        task = asyncio.ensure_future(aw)
        gate = asyncio.ensure_future(self.hung.wait())
        done, _ = await asyncio.wait({task, gate}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            gate.cancel()
            return task.result()
        self.hung.clear()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        self.timeouts += 1
        raise TimeoutError


@pytest.mark.anyio
async def test_at10_slow_model_times_out_to_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _HangGate()
    monkeypatch.setattr(engine, "asyncio", SimpleNamespace(**{**vars(asyncio), "wait_for": gate.wait_for}))
    h = Harness.build(tmp_path, retry_attempts=2)
    async with h.client() as c:
        d, _ = await h.chat(c, "hi", gate.step, gate.step, status=503)
    assert d["error"]["code"] == "agent_unavailable"
    assert gate.timeouts == 2  # both attempts timed out while the model hung (then retried, then 503)


@pytest.mark.anyio
async def test_at10_unknown_price_is_never_guessed(tmp_path: Path) -> None:
    h = Harness.build(tmp_path, mutate=null_field("GR-BODY-250", "price_ngn"))
    async with h.client() as c:
        d1, reqs = await h.chat(c, "how much is the body lotion?", call("get_product", sku="GR-BODY-250"),
                                final("I cannot confirm the price of that one. A person can help.",
                                      pick_skus=["GR-BODY-250"]))
        assert d1["cards"][0]["price_ngn"] is None and '"price_known": false' in dump(reqs[1])
        d2, reqs2 = await h.chat(c, "I want it anyway", call("update_order", items=[{"sku": "GR-BODY-250", "qty": 1}]),
                                 final("I can't add it until the price is confirmed. A person can help."))
    assert "price_not_confirmed:GR-BODY-250" in dump(reqs2[1])
    assert d2["order"]["items"] == [] and d2["order"]["total_ngn"] == 0


@pytest.mark.anyio
async def test_at10_daily_cap_turns_into_a_friendly_503(tmp_path: Path) -> None:
    h = Harness.build(tmp_path, daily_ai_call_cap=2)
    async with h.client() as c:
        await h.chat(c, "hi", call("search_products"), final("Hello!"))      # 2 model calls
        r = await c.post("/v1/chat", json=h.body("more"))
    assert r.status_code == 503 and r.json()["error"]["code"] == "daily_cap_reached"
    assert "talk to a person" in r.json()["error"]["message"] and r.headers.get("retry-after")


@pytest.mark.anyio
async def test_at10_unknown_business_and_bad_input(h: Harness) -> None:
    async with h.client() as c:
        r1 = await c.post("/v1/chat", json=h.body("hi", bid="nosuchbiz"))
        r2 = await c.post("/v1/chat", json=h.body("   "))
        r3 = await c.post("/v1/chat", json=h.body("x" * 801))
    assert (r1.status_code, r1.json()["error"]["code"]) == (404, "business_not_found")
    assert (r2.status_code, r2.json()["error"]["code"]) == (400, "bad_request")
    assert (r3.status_code, r3.json()["error"]["code"]) == (413, "message_too_long")


# ====================================================================== AT11 website contract
def _ts_fields(src: str, name: str) -> set[str]:
    m = re.search(rf"interface {name} \{{(.*?)\n\}}", src, re.DOTALL)
    assert m, name
    return set(re.findall(r"^\s{2}(\w+)\??:", m.group(1), re.MULTILINE))


def test_at11_frontend_types_match_backend_models_field_for_field() -> None:
    ts = (REPO_ROOT / "src" / "lib" / "agentApi.ts").read_text(encoding="utf-8")
    assert _ts_fields(ts, "ChatResponse") == set(ChatResponse.model_fields)
    assert _ts_fields(ts, "ProductCard") == set(ProductCard.model_fields)
    assert _ts_fields(ts, "OrderView") == set(OrderView.model_fields)
    assert _ts_fields(ts, "OrderItem") == set(OrderLine.model_fields)
    assert _ts_fields(ts, "HandoverView") == set(HandoverView.model_fields)
    assert _ts_fields(ts, "PublicBusiness") == set(PublicBusiness.model_fields)
    codes = set(re.findall(r'"(\w+)"', ts.split("type AgentErrorCode =")[1].split(";")[0]))
    assert {"bad_request", "business_not_found", "message_too_long", "rate_limited",
            "daily_cap_reached", "agent_unavailable"} <= codes


@pytest.mark.anyio
async def test_at11_real_engine_responses_carry_cards_order_handover_and_notice(h: Harness) -> None:
    async with h.client() as c:
        pre = await c.options("/v1/chat", headers={"Origin": "http://localhost:3000",
                                                   "Access-Control-Request-Method": "POST",
                                                   "Access-Control-Request-Headers": "content-type"})
        assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == "http://localhost:3000"
        d1, _ = await h.chat(c, "serum for oily skin", call("search_products", skin_type="oily"),
                             final("Try this one.", pick_skus=["GR-SERUM-30"]))
        d2, _ = await h.chat(c, "order", call("update_order", **ORDER_ALL), final("Check the summary."))
        d3, _ = await h.chat(c, "I want to speak to a person")
        d4, _ = await h.chat(c, "my bvn is 22212345678", final("Please don't share that. Shall we continue?"))
    for d in (d1, d2, d3, d4):
        assert ChatResponse.model_validate(d).simulated is True
        assert set(d) == set(ChatResponse.model_fields)
    assert d1["cards"] and d1["cards"][0]["image"].startswith("/products/")
    assert d2["order"]["status"] == "awaiting_confirmation" and d2["order"]["notice"] == SIMULATED_ORDER_NOTICE
    assert d3["handover"]["reason"] == "wants_person" and d3["order"] is not None
    assert d4["safety_notice"] == safety.NOTICE_SECRET and "22212345678" not in str(h.last.state.turns)


@pytest.mark.anyio
async def test_at11_errors_use_the_envelope_with_cors_headers(h: Harness) -> None:
    async with h.client() as c:
        r = await c.post("/v1/chat", json=h.body("x" * 801), headers={"Origin": "http://localhost:3000"})
    assert r.status_code == 413 and set(r.json()) == {"error"}
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000" and r.headers["x-request-id"]
