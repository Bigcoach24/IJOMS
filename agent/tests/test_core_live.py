"""Optional live smoke test against the real Gemini model.

SKIPPED unless GOOGLE_API_KEY is set. It costs a few model calls. Run deliberately:

    GOOGLE_API_KEY=... .venv/Scripts/python -m pytest tests/test_core_live.py -q
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ijoms_agent import engine
from ijoms_agent.catalogue import JsonCatalogueRepo
from ijoms_agent.config import load_settings
from ijoms_agent.models import SessionState

pytestmark = pytest.mark.skipif(not os.environ.get("GOOGLE_API_KEY"), reason="GOOGLE_API_KEY not set")

# Fixture data, not agent/data (the client's brand data, which will be replaced).
DATA = Path(__file__).resolve().parent / "fixtures" / "businesses"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_live_recommendation_turn() -> None:
    repo = JsonCatalogueRepo(DATA)
    business = repo.get_business("demo")
    assert business is not None
    state = SessionState(business_id="demo", session_id="live-smoke-test-0001")
    res = await engine.run_turn(business, repo, state, "I have oily skin. Which serum do you have?",
                                settings=load_settings())
    known = {p.sku for p in repo.list_products("demo")}
    assert res.reply and all(c.sku in known for c in res.cards)
    assert 1 <= res.meter.llm_calls <= load_settings().max_llm_calls
    assert "₦" not in res.reply and "naira" not in res.reply.lower()
