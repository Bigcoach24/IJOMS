"""Smoke test of WHATEVER brand data is in agent/data/businesses (the client replaces it).

Every other test uses the fixture copy in tests/fixtures/businesses, so this is the only test that
reads agent/data. It checks only what must hold for any brand: the data loads, product claims
carry no medical language, and every product image exists in public/products/.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ijoms_agent import safety
from ijoms_agent.catalogue import JsonCatalogueRepo

AGENT = Path(__file__).resolve().parent.parent
DATA = AGENT / "data" / "businesses"
PUBLIC = AGENT.parent / "public"
MEDICAL_WORDS = ("acne", "eczema", "psoriasis", "dermatitis", "infection", "scar", "disease", "prescription")

REPO = JsonCatalogueRepo(DATA)
BUSINESS_IDS = REPO.business_ids()


def test_data_folder_loads_and_has_a_business() -> None:
    REPO.validate_all()
    assert BUSINESS_IDS


@pytest.mark.parametrize("business_id", BUSINESS_IDS)
def test_no_medical_claims_and_every_image_exists(business_id: str) -> None:
    products = REPO.list_products(business_id)
    assert products
    extra = [re.escape(c.strip()) for c in REPO.policies(business_id).forbidden_claims if c.strip()]
    forbidden = re.compile(r"(?<!\w)(" + "|".join(list(safety._BUILTIN_FORBIDDEN) + extra) + r")(?!\w)",
                           re.IGNORECASE)
    for p in products:
        assert p.image, f"{p.sku}: no image"
        assert p.image.startswith("/") and (PUBLIC / p.image.lstrip("/")).is_file(), (p.sku, p.image)
        for text in [*p.approved_benefits, p.blurb or ""]:
            assert not forbidden.search(text), (p.sku, text)
            assert not any(w in text.lower() for w in MEDICAL_WORDS), (p.sku, text)
