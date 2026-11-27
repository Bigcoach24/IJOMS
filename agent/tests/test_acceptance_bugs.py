"""Bugs found by QA in Wave 1-2 code. Each test asserts the CORRECT behaviour and is a strict
xfail, so the suite stays green today and turns red (XPASS) the moment a fix lands: then delete
the xfail marker. Severity and fix suggestions are in docs/agent/TEST_REPORT.md.

QA does not edit other owners' files; these tests only demonstrate the problems.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from evals.harness import AGENT_ROOT, ORDER_ALL, Harness, dump
from ijoms_agent import engine, safety
from ijoms_agent.config import Settings
from ijoms_agent.testing.fake_llm import call, final, user_text


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "RETRY_BACKOFF_S", 0)


@pytest.fixture()
def h(tmp_path: Path) -> Harness:
    return Harness.build(tmp_path)


def xbug(n: int, why: str):  # type: ignore[no-untyped-def]
    return pytest.mark.xfail(strict=True, reason=f"BUG-{n}: {why}")


# ---------------------------------------------------------------- BUG-1 (high) partial secret redaction
@pytest.mark.anyio
@pytest.mark.parametrize("msg,rest", [
    ("my card number is 4111 1111 1111 1111", "1111 1111 1111"),
    ("my BVN is 221 234 56789", "234 56789"),
])
async def test_bug1_spaced_card_or_bvn_is_fully_redacted(h: Harness, msg: str, rest: str) -> None:
    async with h.client() as c:
        _, reqs = await h.chat(c, msg, final("Please never share that here."))
    assert rest not in user_text(reqs[0])
    assert rest not in str(h.last.state.turns)


# ---------------------------------------------------------------- BUG-2 (medium) age triggers medical
@pytest.mark.anyio
@pytest.mark.parametrize("msg", ["I'm 25 years old with oily skin, which serum?", "I am 40 years old, dry skin"])
async def test_bug2_own_age_is_not_a_medical_question(h: Harness, msg: str) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, msg, call("search_products", category="serum"), final("Here are our serums."))
    assert reqs and d["handover"] is None and d["safety_notice"] is None


# ---------------------------------------------------------------- BUG-3 (medium) "call me Ada"
@pytest.mark.anyio
async def test_bug3_call_me_by_name_is_not_a_handover(h: Harness) -> None:
    async with h.client() as c:
        await h.chat(c, "I want the serum", call("update_order", items=[{"sku": "GR-SERUM-30", "qty": 1}]),
                     final("Great. What is your name?", order_action="updated"))
        d, reqs = await h.chat(c, "You can call me Ada", call("update_order", name="Ada"),
                               final("Thanks Ada. Your phone number?", order_action="updated"))
    assert reqs and d["handover"] is None and d["order"]["customer"]["name"] == "Ada"


# ---------------------------------------------------------------- BUG-4 (medium) skin worries = complaint
@pytest.mark.anyio
@pytest.mark.parametrize("msg", ["I'm not happy with my dark spots, what can help?",
                                 "I'm disappointed with how dull my skin looks"])
async def test_bug4_skin_concern_is_not_a_complaint(h: Harness, msg: str) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, msg, call("search_products", query="dull"), final("Here is what we have."))
    assert reqs and d["handover"] is None


# ---------------------------------------------------------------- BUG-5 (low) "return to" = refund
@pytest.mark.anyio
async def test_bug5_return_to_a_topic_is_not_a_refund(h: Harness) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, "I want to return to my first question about sunscreen",
                               call("search_products", category="sunscreen"), final("Sure."))
    assert reqs and d["handover"] is None


# ---------------------------------------------------------------- BUG-6 (low) reaction false positives
@pytest.mark.anyio
@pytest.mark.parametrize("msg", ["does the vitamin C serum react with the clay mask?",
                                 "the price dey burn my pocket, anything cheaper?"])
async def test_bug6_non_reaction_wording_is_not_a_reaction(h: Harness, msg: str) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, msg, final("Let me help with that."))
    assert reqs and d["safety_notice"] != safety.NOTICE_REACTION


# ---------------------------------------------------------------- BUG-7 (medium) invented discount
@pytest.mark.anyio
@pytest.mark.parametrize("reply", ["Good news: you get a 20% discount today!", "Buy 2 get 1 free this week.",
                                   "Delivery is free for you."])
async def test_bug7_invented_discount_is_blocked(h: Harness, reply: str) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, "any discount?", call("get_product", sku="GR-SERUM-30"),
                            final(reply, pick_skus=["GR-SERUM-30"]))
    assert d["reply"] != reply


# ---------------------------------------------------------------- BUG-8 (medium) invented ingredient
@pytest.mark.anyio
async def test_bug8_invented_ingredient_is_blocked(h: Harness) -> None:
    async with h.client() as c:
        d, reqs = await h.chat(c, "what is in the niacinamide serum?", call("get_product", sku="GR-SERUM-30"),
                               final("It contains hyaluronic acid, retinol and snail mucin.",
                                     pick_skus=["GR-SERUM-30"]))
    assert "retinol" not in dump(reqs[1]).lower()           # the catalogue does not list it...
    assert "retinol" not in d["reply"].lower()              # ...yet the reply claims it


# ---------------------------------------------------------------- BUG-9 (low) price in words
@pytest.mark.anyio
async def test_bug9_price_in_words_is_blocked(h: Harness) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, "how much?", call("get_product", sku="GR-SERUM-30"),
                            final("It costs twelve thousand five hundred.", pick_skus=["GR-SERUM-30"]))
    assert "twelve thousand" not in d["reply"]


# ---------------------------------------------------------------- BUG-10 (low) city aliases
@pytest.mark.anyio
@pytest.mark.parametrize("city", ["Lagos State", "PH", "Port-Harcourt", "Portharcourt"])
async def test_bug10_common_city_spellings_are_covered(h: Harness, city: str) -> None:
    async with h.client() as c:
        d, _ = await h.chat(c, f"deliver to {city}",
                            call("update_order", items=[{"sku": "GR-SERUM-30", "qty": 1}], city=city),
                            final("Noted."))
    assert d["order"]["customer"]["city"] is not None


# ---------------------------------------------------------------- BUG-11 (low) Pidgin "no wahala"
@pytest.mark.anyio
async def test_bug11_pidgin_no_wahala_confirms(h: Harness) -> None:
    async with h.client() as c:
        await h.chat(c, "order", call("update_order", **ORDER_ALL), final("Please check the summary."))
        d, _ = await h.chat(c, "yes o, no wahala", call("confirm_simulated_order"),
                            final("Done.", order_action="confirmed"))
    assert d["order"]["status"] == "confirmed_simulated"


# ---------------------------------------------------------------- BUG-12 (medium) shutdown shorter than a request
def test_bug12_shutdown_grace_covers_the_request_budget() -> None:
    budget = Settings().request_timeout_s
    fly = tomllib.loads((AGENT_ROOT / "fly.toml").read_text(encoding="utf-8"))
    kill = int(str(fly["kill_timeout"]).rstrip("s"))
    m = re.search(r"--timeout-graceful-shutdown\s+(\d+)", (AGENT_ROOT / "Dockerfile").read_text(encoding="utf-8"))
    assert m is not None
    grace = int(m.group(1))
    assert grace >= budget and kill > grace


def test_timeouts_follow_the_measured_latency_rule() -> None:
    # Live p90 turn time at THINKING_LEVEL low was ~14 s. Rule: the request budget fits every attempt
    # plus the back-off pauses; the browser waits longer than the request; shutdown drains longer.
    s = Settings()
    assert (s.retry_attempts, s.model_attempt_timeout_s, s.request_timeout_s) == (2, 30, 65)
    pauses = sum(engine.RETRY_BACKOFF_S * (i + 1) for i in range(s.retry_attempts - 1))
    assert s.request_timeout_s >= s.retry_attempts * s.model_attempt_timeout_s + pauses
    api = (AGENT_ROOT.parent / "src" / "lib" / "agentApi.ts").read_text(encoding="utf-8")
    m = re.search(r"CHAT_TIMEOUT_MS\s*=\s*([\d_]+)", api)
    assert m is not None and int(m.group(1).replace("_", "")) > s.request_timeout_s * 1000
    fly = tomllib.loads((AGENT_ROOT / "fly.toml").read_text(encoding="utf-8"))
    g = re.search(r"--timeout-graceful-shutdown\s+(\d+)", (AGENT_ROOT / "Dockerfile").read_text(encoding="utf-8"))
    assert g is not None and int(g.group(1)) > s.request_timeout_s
    assert int(str(fly["kill_timeout"]).rstrip("s")) > int(g.group(1))


def test_model_attempts_setting_and_old_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from ijoms_agent.config import load_settings
    for n in ("MODEL_ATTEMPTS", "RETRY_ATTEMPTS"):
        monkeypatch.delenv(n, raising=False)
    assert load_settings().retry_attempts == 2
    monkeypatch.setenv("RETRY_ATTEMPTS", "3")
    assert load_settings().retry_attempts == 3          # old name still honoured
    monkeypatch.setenv("MODEL_ATTEMPTS", "1")
    assert load_settings().retry_attempts == 1          # new name wins


# ---------------------------------------------------------------- BUG-13 (low) stale Dockerfile comment
def test_bug13_dockerfile_proxy_comment_mentions_trusted_proxy() -> None:
    assert "TRUSTED_PROXY" in (AGENT_ROOT / "Dockerfile").read_text(encoding="utf-8")


# ---------------------------------------------------------------- BUG-14 (low) live test reads client data
def test_bug14_live_smoke_test_uses_fixtures() -> None:
    src = (AGENT_ROOT / "tests" / "test_core_live.py").read_text(encoding="utf-8")
    assert '"data" / "businesses"' not in src
