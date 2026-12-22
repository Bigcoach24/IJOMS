"""The brand-data importer: templates -> validated business folder, with row-numbered problems."""

from __future__ import annotations

import csv
import io
import re
import shutil
from pathlib import Path

import pytest

from ijoms_agent import importer
from ijoms_agent.catalogue import JsonCatalogueRepo

AGENT = Path(__file__).resolve().parent.parent
FIXTURES = AGENT / "tests" / "fixtures" / "businesses"
TEMPLATES = AGENT / "templates"


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """The fixture demo brand exported as filled-in templates."""
    src = tmp_path / "src"
    importer.export_business(FIXTURES, "demo", src)
    return src


def _run(src: Path, out: Path, **kw) -> tuple[int, str]:
    buf = io.StringIO()
    kw.setdefault("public", out.parent / "public")
    code = importer.run(src, out.name, out, stream=buf, **kw)
    return code, buf.getvalue()


def _edit_products(src: Path, row: int, **changes: str) -> None:
    """Change cells of spreadsheet row ``row`` (header = 1) of products.csv."""
    path = src / "products.csv"
    rows = list(csv.reader(path.open(encoding="utf-8", newline="")))
    header = rows[0]
    for col, val in changes.items():
        rows[row - 1][header.index(col)] = val
    with path.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)


def _problems(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if re.match(r"\s*\d+\. ", line)]


# --------------------------------------------------------------------------- happy path


def test_round_trip_demo_to_csv_and_back_gives_identical_models(source: Path, tmp_path: Path) -> None:
    out = tmp_path / "data" / "demo"
    code, text = _run(source, out)
    assert code == 0, text
    before, after = JsonCatalogueRepo(FIXTURES), JsonCatalogueRepo(out.parent)
    assert after.get_business("demo") == before.get_business("demo")
    assert after.list_products("demo") == before.list_products("demo")
    assert after.faqs("demo") == before.faqs("demo")
    assert after.delivery("demo") == before.delivery("demo")
    assert after.policies("demo") == before.policies("demo")


def test_shipped_templates_import_cleanly(tmp_path: Path) -> None:
    code, text = _run(TEMPLATES, tmp_path / "data" / "acme", check_only=True)
    assert code == 0, text
    assert "2 products" in text


def test_check_only_writes_nothing(source: Path, tmp_path: Path) -> None:
    out = tmp_path / "data" / "demo"
    code, _ = _run(source, out, check_only=True)
    assert code == 0 and not out.exists()


def test_cli_entry_point(source: Path, tmp_path: Path) -> None:
    out = tmp_path / "data" / "demo"
    code = importer.main(["--source", str(source), "--business-id", "demo", "--out", str(out),
                          "--public", str(tmp_path / "public")])
    assert code == 0 and (out / "products.json").is_file()


def test_friendly_cells_are_accepted(source: Path, tmp_path: Path) -> None:
    _edit_products(source, 2, price_ngn="₦6,500", in_stock="No")
    _edit_products(source, 3, price_ngn="unknown")
    out = tmp_path / "data" / "demo"
    code, text = _run(source, out)
    assert code == 0, text
    repo = JsonCatalogueRepo(out.parent)
    p1, p2 = repo.list_products("demo")[:2]
    assert (p1.price_ngn, p1.in_stock, p2.price_ngn) == (6500, False, None)


# --------------------------------------------------------------------------- bad rows


@pytest.mark.parametrize(
    ("row", "changes", "expected"),
    [
        (2, {"price_ngn": ""}, "products.csv row 2 (SKU GR-CLEANSE-150): price_ngn is empty"),
        (3, {"price_ngn": "12.50"}, "products.csv row 3 (SKU GR-TONER-120): price_ngn"),
        (3, {"sku": "gr toner"}, "products.csv row 3 (SKU gr toner): bad SKU"),
        (3, {"sku": "GR-CLEANSE-150"}, "products.csv row 3 (SKU GR-CLEANSE-150): duplicate SKU: "
                                       "already used on row 2"),
        (2, {"approved_benefits": "Cures acne fast"}, "products.csv row 2 (SKU GR-CLEANSE-150): "
                                                      "approved_benefits 'Cures acne fast'"),
        (4, {"blurb": "Guaranteed results"}, "products.csv row 4 (SKU GR-SERUM-30): blurb"),
        (2, {"pairs_with": "GR-NOPE-1"}, "products.csv row 2 (SKU GR-CLEANSE-150): pairs_with names "
                                         "SKU 'GR-NOPE-1'"),
        (2, {"in_stock": "maybe"}, "products.csv row 2 (SKU GR-CLEANSE-150): in_stock"),
    ],
)
def test_bad_product_rows_are_reported_with_row_numbers(
    source: Path, tmp_path: Path, row: int, changes: dict[str, str], expected: str
) -> None:
    _edit_products(source, row, **changes)
    out = tmp_path / "data" / "demo"
    code, text = _run(source, out)
    assert code == 1
    assert any(expected in p for p in _problems(text)), text
    assert "Nothing was written" in text and not out.exists()


def test_every_problem_is_listed_at_once_and_numbered(source: Path, tmp_path: Path) -> None:
    _edit_products(source, 2, price_ngn="")
    _edit_products(source, 3, sku="bad sku")
    _edit_products(source, 4, approved_benefits="Treats dark spots")
    code, text = _run(source, tmp_path / "data" / "demo")
    probs = _problems(text)
    # Row 2 fails on price only: products pairing with GR-CLEANSE-150 add no "unknown SKU" noise.
    # Renaming row 3's SKU genuinely orphans GR-TONER-120, which row 4 pairs with.
    assert code == 1 and len(probs) == 4, text
    assert [p[:3] for p in probs] == ["1. ", "2. ", "3. ", "4. "]
    assert "4 problem(s) found" in text
    assert not any("'GR-CLEANSE-150', which is not in" in p for p in probs)
    assert any("row 4 (SKU GR-SERUM-30): pairs_with names SKU 'GR-TONER-120'" in p for p in probs)


def test_medical_claim_in_faq_answer_is_reported(source: Path, tmp_path: Path) -> None:
    path = source / "faqs.csv"
    rows = list(csv.reader(path.open(encoding="utf-8", newline="")))
    rows[3][2] = "Our serum will bleach dark marks and you probably have eczema."
    with path.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)
    code, text = _run(source, tmp_path / "data" / "demo")
    assert code == 1
    probs = [p for p in _problems(text) if f"faqs.csv row 4 (id {rows[3][0]})" in p]
    assert any("bleach" in p for p in probs) and any("diagnosis" in p for p in probs), text


def test_bad_delivery_and_faq_rows(source: Path, tmp_path: Path) -> None:
    with (source / "delivery.csv").open("a", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows([["lagos", "100", "Soon"], ["Kano", "", "Later"]])
    with (source / "faqs.csv").open("a", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerow(["how-order", "Again?", "Yes.", ""])
    code, text = _run(source, tmp_path / "data" / "demo")
    probs = _problems(text)
    assert code == 1
    assert any("delivery.csv row 6: city 'lagos' is already on row 4" in p for p in probs), text
    assert any("delivery.csv row 7" in p for p in probs), text
    assert any("faqs.csv row 18: duplicate id 'how-order'" in p for p in probs), text


def test_semicolon_separated_sheet_is_explained(source: Path, tmp_path: Path) -> None:
    (source / "delivery.csv").write_text("city;fee_ngn;eta_text\nLagos;100;Soon\n", encoding="utf-8")
    code, text = _run(source, tmp_path / "data" / "demo")
    assert code == 1 and "CSV (comma delimited)" in text


def test_unknown_column_and_bad_json(source: Path, tmp_path: Path) -> None:
    _edit_products(source, 1, blurb="blurbb")
    (source / "policies.json").write_text("{not json", encoding="utf-8")
    code, text = _run(source, tmp_path / "data" / "demo")
    assert code == 1 and "unknown column(s) ['blurbb']" in text and "policies.json" in text


# --------------------------------------------------------------------------- images


def _photos(tmp_path: Path, skus: list[str], ext: str = ".jpg") -> Path:
    folder = tmp_path / "photos"
    folder.mkdir()
    for s in skus:
        (folder / f"{s.lower()}{ext}").write_bytes(b"img-" + s.encode())
    return folder


def test_images_are_copied_and_renamed_to_sku(source: Path, tmp_path: Path) -> None:
    skus = [p.sku for p in JsonCatalogueRepo(FIXTURES).list_products("demo")]
    photos = _photos(tmp_path, skus, ".PNG")
    shutil.copy(photos / f"{skus[0].lower()}.PNG", photos / "my cleanser.webp")
    _edit_products(source, 2, image="my cleanser.webp")
    out = tmp_path / "data" / "demo"
    public = tmp_path / "public"
    code, text = _run(source, out, images=photos, public=public)
    assert code == 0, text
    products = JsonCatalogueRepo(out.parent).list_products("demo")
    assert products[0].image == f"/products/{skus[0]}.webp"
    assert products[1].image == f"/products/{skus[1]}.png"
    for p in products:
        assert (public / p.image.lstrip("/")).is_file()


def test_missing_image_is_reported(source: Path, tmp_path: Path) -> None:
    skus = [p.sku for p in JsonCatalogueRepo(FIXTURES).list_products("demo")]
    photos = _photos(tmp_path, skus[:-1])
    out = tmp_path / "data" / "demo"
    code, text = _run(source, out, images=photos)
    assert code == 1 and not out.exists()
    row = len(skus) + 1
    assert any(f"products.csv row {row} (SKU {skus[-1]}): missing image" in p
               for p in _problems(text)), text


# --------------------------------------------------------------------------- overwrite protection


def test_no_overwrite_without_force(source: Path, tmp_path: Path) -> None:
    out = tmp_path / "data" / "demo"
    out.mkdir(parents=True)
    (out / "business.json").write_text("old", encoding="utf-8")
    code, text = _run(source, out)
    assert code == 1 and "already exists" in text and "--force" in text
    assert (out / "business.json").read_text(encoding="utf-8") == "old"

    code, text = _run(source, out, force=True)
    assert code == 0, text
    assert JsonCatalogueRepo(out.parent).get_business("demo") is not None


def test_existing_different_photo_is_not_replaced_without_force(source: Path, tmp_path: Path) -> None:
    skus = [p.sku for p in JsonCatalogueRepo(FIXTURES).list_products("demo")]
    photos = _photos(tmp_path, skus)
    public = tmp_path / "public"
    (public / "products").mkdir(parents=True)
    (public / "products" / f"{skus[0]}.jpg").write_bytes(b"someone else's photo")
    code, text = _run(source, tmp_path / "data" / "demo", images=photos, public=public)
    assert code == 1 and "different picture" in text
    assert (public / "products" / f"{skus[0]}.jpg").read_bytes() == b"someone else's photo"


def test_out_folder_must_be_named_after_business(source: Path, tmp_path: Path) -> None:
    buf = io.StringIO()
    code = importer.run(source, "demo", tmp_path / "wrong", public=tmp_path / "p", stream=buf)
    assert code == 1 and "folder name must be the business id" in buf.getvalue()


# --------------------------------------------------------------------------- FAQ safe mentions

_FORBIDDEN_RX = importer._claim_regex(None)

SAFE_FAQ_ANSWERS = [
    "I cannot diagnose a skin condition or guarantee a result.",
    "We cannot promise a timeline or guaranteed result.",
    "No product can be guaranteed suitable for every sensitive-skin customer.",
    "I cannot assess or treat a skin condition.",
    "It is not represented as a treatment for melasma or any medical condition.",
    "Please speak with a qualified healthcare professional before starting products for a diagnosed or active skin condition.",
    "Ask your doctor about a diagnosed condition before starting a new product.",
    "We never claim to cure anything.",
]

UNSAFE_FAQ_ANSWERS = [
    "This serum cures acne.",
    "It treats eczema fast.",
    "We guarantee results in 7 days.",
    "Results are guaranteed.",
    "You will see 100% clear skin.",
    "It permanently removes dark spots.",
    "This cream bleaches skin safely.",
    "Not only does it moisturise, it heals scars.",
    "It will not cure acne, but it cures dark spots.",
    "It will not treat eczema, it treats dry patches.",
    "I can diagnose your rash for you.",
    "You have eczema, so use this.",
]


@pytest.mark.parametrize("text", SAFE_FAQ_ANSWERS)
def test_faq_denials_and_referrals_are_accepted(text):
    assert importer.claim_problems(text, _FORBIDDEN_RX, medical_words=False, allow_safe_mentions=True) == []


@pytest.mark.parametrize("text", UNSAFE_FAQ_ANSWERS)
def test_faq_real_claims_are_still_refused(text):
    assert importer.claim_problems(text, _FORBIDDEN_RX, medical_words=False, allow_safe_mentions=True)


@pytest.mark.parametrize("text", SAFE_FAQ_ANSWERS[:4])
def test_benefits_and_blurbs_never_get_the_leniency(text):
    assert importer.claim_problems(text, _FORBIDDEN_RX, medical_words=False)
