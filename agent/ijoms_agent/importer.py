"""Import a client's filled-in templates into a business data folder.

    python -m ijoms_agent.importer --source <folder> --business-id <id> \
        --out agent/data/businesses/<id> [--images <folder>] [--force] [--check]

The source folder holds the templates from ``agent/templates/``:
``business.json``, ``policies.json``, ``products.csv``, ``faqs.csv``, ``delivery.csv`` and,
optionally, ``delivery_info.json`` (pickup, payment, returns and not-covered wording).

Everything is checked first: the pydantic models, the same checks ``JsonCatalogueRepo`` makes
(duplicate SKUs, unknown ``pairs_with`` SKUs, duplicate FAQ ids), and the claim checks from
``ijoms_agent.safety`` on every approved benefit, blurb and FAQ answer. Problems are printed as a
numbered list with spreadsheet row numbers (the header is row 1). Nothing is written unless the
list is empty. An existing business folder is never overwritten without ``--force``.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from pydantic import BaseModel, ValidationError

from . import safety
from .catalogue import CatalogueError, JsonCatalogueRepo
from .models import BUSINESS_ID_RE, FAQ, SKU_RE, Business, Delivery, DeliveryZone, Policies, Product

LIST_SEP = ";"
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".svg")
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PUBLIC = REPO_ROOT / "public"
# Same words agent/tests/test_sample_data.py refuses in product benefits and blurbs.
MEDICAL_WORDS = ("acne", "eczema", "psoriasis", "dermatitis", "infection", "scar", "disease",
                 "prescription")

PRODUCT_COLUMNS = [
    "sku", "name", "category", "size", "price_ngn", "ingredients", "key_actives",
    "approved_benefits", "suitable_skin_types", "avoid_if", "usage", "pairs_with",
    "avoid_combining_with", "reorder_interval_days", "image", "in_stock", "blurb",
]
PRODUCT_LISTS = {"ingredients", "key_actives", "approved_benefits", "suitable_skin_types",
                 "avoid_if", "pairs_with", "avoid_combining_with"}
PRODUCT_REQUIRED = {"sku", "name", "category", "price_ngn"}
FAQ_COLUMNS = ["id", "question", "answer", "tags"]
FAQ_REQUIRED = {"question", "answer"}
DELIVERY_COLUMNS = ["city", "fee_ngn", "eta_text"]
DELIVERY_REQUIRED = set(DELIVERY_COLUMNS)
DELIVERY_INFO_FIELDS = ("not_covered_text", "pickup", "payment_info_text", "returns_policy")


# --------------------------------------------------------------------------- result types


@dataclass
class Report:
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    listed_skus: set[str] = field(default_factory=set)  # every SKU typed, even on a bad row

    def add(self, where: str, msg: str) -> None:
        self.problems.append(f"{where}: {msg}")

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class Bundle:
    business: Business | None = None
    products: list[Product] = field(default_factory=list)
    faqs: list[FAQ] = field(default_factory=list)
    delivery: Delivery | None = None
    policies: Policies | None = None
    images: dict[str, Path] = field(default_factory=dict)  # sku -> source photo


# --------------------------------------------------------------------------- small parsers


def _split_list(value: str) -> list[str]:
    return [s.strip() for s in value.split(LIST_SEP) if s.strip()]


def _parse_naira(value: str) -> int:
    raw = re.sub(r"[\s,₦]|^NGN|^N(?=\d)", "", value.strip(), flags=re.IGNORECASE)
    if not raw.isdigit():
        raise ValueError(f"{value!r} is not a whole number of naira (write 6500, not 6,500.50)")
    return int(raw)


def _parse_bool(value: str) -> bool:
    v = value.strip().lower()
    if v in ("", "yes", "y", "true", "1", "in stock"):
        return True
    if v in ("no", "n", "false", "0", "out of stock"):
        return False
    raise ValueError(f"{value!r} is not yes or no")


def _pydantic_problems(e: ValidationError) -> list[str]:
    out = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"]) or "row"
        msg = err["msg"].removeprefix("Value error, ")
        out.append(f"{loc}: {msg}")
    return out


def _read_csv(path: Path, columns: Sequence[str], required: set[str], report: Report
              ) -> list[tuple[int, dict[str, str]]]:
    """Rows as (spreadsheet row number, {column: text}). Blank rows and rows starting with # skip."""
    name = path.name
    if not path.is_file():
        report.add(name, "file is missing")
        return []
    data = path.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
        report.warnings.append(f"{name}: not saved as UTF-8; read as Windows text. "
                               "Check that special characters (such as the naira sign) look right.")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows:
        report.add(name, "file is empty")
        return []
    header = [h.strip().lower() for h in rows[0]]
    if len(header) == 1 and LIST_SEP in header[0]:
        report.add(f"{name} row 1", "columns are separated by ';'. Save the sheet as "
                   "'CSV (comma delimited)' so that columns are separated by commas")
        return []
    unknown = [h for h in header if h and h not in columns]
    if unknown:
        report.add(f"{name} row 1", f"unknown column(s) {unknown}; allowed: {list(columns)}")
    missing = [c for c in columns if c in required and c not in header]
    if missing:
        report.add(f"{name} row 1", f"missing required column(s) {missing}")
    if unknown or missing:
        return []
    out = []
    for i, cells in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in cells) or cells[0].lstrip().startswith("#"):
            continue
        if len(cells) > len(header) and any(c.strip() for c in cells[len(header):]):
            report.add(f"{name} row {i}", f"has {len(cells)} cells but the header has "
                       f"{len(header)} columns (a comma inside a cell must be quoted)")
            continue
        out.append((i, {h: (cells[j].strip() if j < len(cells) else "")
                        for j, h in enumerate(header) if h}))
    return out


def _read_json(path: Path, report: Report, optional: bool = False) -> dict[str, Any] | None:
    if not path.is_file():
        if not optional:
            report.add(path.name, "file is missing")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        report.add(path.name, f"is not valid JSON ({e})")
        return None
    if not isinstance(data, dict):
        report.add(path.name, "must be one JSON object { ... }")
        return None
    return data


def _with_bid(data: dict[str, Any], business_id: str, name: str, report: Report) -> dict[str, Any]:
    given = data.get("business_id")
    if given not in (None, "", business_id):
        report.warnings.append(f"{name}: business_id {given!r} replaced by {business_id!r}")
    return {**data, "business_id": business_id}


# --------------------------------------------------------------------------- loading


def _load_products(src: Path, bid: str, report: Report) -> list[tuple[int, Product]]:
    out: list[tuple[int, Product]] = []
    for row_no, row in _read_csv(src / "products.csv", PRODUCT_COLUMNS, PRODUCT_REQUIRED, report):
        where = f"products.csv row {row_no}" + (f" (SKU {row['sku']})" if row.get("sku") else "")
        if row.get("sku"):
            report.listed_skus.add(row["sku"])
        rec: dict[str, Any] = {"business_id": bid}
        bad = False
        for col, val in row.items():
            if col in PRODUCT_LISTS:
                if col == "ingredients" and not val:
                    rec[col] = None  # unknown: the agent says it cannot confirm
                else:
                    rec[col] = _split_list(val)
            elif col == "price_ngn":
                if not val:
                    report.add(where, "price_ngn is empty: enter the price in whole naira, "
                               "or write 'unknown' if it really is not known")
                    bad = True
                elif val.lower() == "unknown":
                    rec[col] = None
                else:
                    try:
                        rec[col] = _parse_naira(val)
                    except ValueError as e:
                        report.add(where, f"price_ngn: {e}")
                        bad = True
            elif col == "reorder_interval_days":
                if val:
                    if not val.isdigit():
                        report.add(where, f"reorder_interval_days: {val!r} is not a whole number")
                        bad = True
                    else:
                        rec[col] = int(val)
            elif col == "in_stock":
                try:
                    rec[col] = _parse_bool(val)
                except ValueError as e:
                    report.add(where, f"in_stock: {e}")
                    bad = True
            elif col == "sku":
                rec[col] = val
                if val and not SKU_RE.fullmatch(val):
                    report.add(where, f"bad SKU {val!r}: use 2-40 capital letters, digits, '-' or "
                               "'_', starting with a letter or digit (for example GR-CLEANSE-150)")
                    bad = True
            else:
                rec[col] = val or None
        if bad:
            continue
        for key in ("name", "category"):
            if not rec.get(key):
                report.add(where, f"{key} is empty")
                bad = True
        if bad:
            continue
        rec["category"] = rec.get("category") or ""
        try:
            out.append((row_no, Product.model_validate(rec)))
        except ValidationError as e:
            for msg in _pydantic_problems(e):
                report.add(where, msg)
    return out


def _load_faqs(src: Path, bid: str, report: Report) -> list[tuple[int, FAQ]]:
    out: list[tuple[int, FAQ]] = []
    for row_no, row in _read_csv(src / "faqs.csv", FAQ_COLUMNS, FAQ_REQUIRED, report):
        where = f"faqs.csv row {row_no}"
        if not row.get("question") or not row.get("answer"):
            report.add(where, "question and answer must both be filled in")
            continue
        rec = {"business_id": bid, "id": row.get("id") or f"faq-{row_no - 1}",
               "question": row["question"], "answer": row["answer"],
               "tags": _split_list(row.get("tags", ""))}
        try:
            out.append((row_no, FAQ.model_validate(rec)))
        except ValidationError as e:
            for msg in _pydantic_problems(e):
                report.add(where, msg)
    return out


def _load_delivery(src: Path, bid: str, report: Report) -> Delivery | None:
    zones: list[DeliveryZone] = []
    seen: dict[str, int] = {}
    for row_no, row in _read_csv(src / "delivery.csv", DELIVERY_COLUMNS, DELIVERY_REQUIRED, report):
        where = f"delivery.csv row {row_no}"
        if not row["city"] or not row["eta_text"] or not row["fee_ngn"]:
            report.add(where, "city, fee_ngn and eta_text must all be filled in")
            continue
        try:
            fee = _parse_naira(row["fee_ngn"])
        except ValueError as e:
            report.add(where, f"fee_ngn: {e}")
            continue
        key = row["city"].casefold()
        if key in seen:
            report.add(where, f"city {row['city']!r} is already on row {seen[key]}")
            continue
        seen[key] = row_no
        zones.append(DeliveryZone(city=row["city"], fee_ngn=fee, eta_text=row["eta_text"]))
    if (src / "delivery.csv").is_file() and not zones and not report.problems:
        report.add("delivery.csv", "has no cities")
    info = _read_json(src / "delivery_info.json", report, optional=True) or {}
    extra = [k for k in info if k not in DELIVERY_INFO_FIELDS and k != "business_id"]
    if extra:
        report.add("delivery_info.json", f"unknown field(s) {extra}; allowed: {list(DELIVERY_INFO_FIELDS)}")
        return None
    info = {k: v for k, v in info.items() if k in DELIVERY_INFO_FIELDS and v not in (None, "")}
    try:
        return Delivery(business_id=bid, zones=zones, **info)
    except ValidationError as e:
        for msg in _pydantic_problems(e):
            report.add("delivery_info.json", msg)
        return None


def _load_model(src: Path, name: str, model: type[BaseModel], bid: str, report: Report) -> Any:
    data = _read_json(src / name, report)
    if data is None:
        return None
    try:
        return model.model_validate(_with_bid(data, bid, name, report))
    except ValidationError as e:
        for msg in _pydantic_problems(e):
            report.add(name, msg)
        return None


# --------------------------------------------------------------------------- checks


def _claim_regex(policies: Policies | None) -> re.Pattern[str]:
    extra = [re.escape(c.strip()) for c in (policies.forbidden_claims if policies else []) if c.strip()]
    return re.compile(r"(?<!\w)(" + "|".join(list(safety._BUILTIN_FORBIDDEN) + extra) + r")(?!\w)",
                      re.IGNORECASE)


# Words that may appear in a FAQ answer when they only DENY a claim or send the customer to a
# professional ("we cannot diagnose", "no result is guaranteed", "see a doctor about a diagnosed
# condition"). Every other forbidden word (100%, bleach, permanent, ...) is refused wherever it is.
_SAFE_MENTION_WORDS = re.compile(
    r"^(cures?|cured|curing|treats?|treated|treating|treatment|guarantee[ds]?|prevent\w*|diagnos\w*)$",
    re.IGNORECASE,
)
_NEGATION_BEFORE = re.compile(
    r"(?:\b(?:no|not|never|cannot|without|unable)\b|n['’]t\b)[^.!?;:]{0,40}$", re.IGNORECASE
)
_PROFESSIONAL_REFERRAL = re.compile(
    r"\b(doctor|pharmacist|dermatologist|healthcare professional|medical professional|"
    r"medical (?:care|advice)|health professional)\b",
    re.IGNORECASE,
)


def _is_safe_mention(text: str, start: int, end: int) -> bool:
    """The word at text[start:end] denies a claim or sits in a referral to a professional."""
    word = text[start:end]
    if not _SAFE_MENTION_WORDS.match(word):
        return False
    sent_start = max(text.rfind(c, 0, start) for c in ".!?;\n") + 1
    sent_end_candidates = [i for i in (text.find(c, end) for c in ".!?;\n") if i != -1]
    sentence = text[sent_start:min(sent_end_candidates) if sent_end_candidates else len(text)]
    if _NEGATION_BEFORE.search(text[max(sent_start, start - 80):start]):
        return True
    return bool(_PROFESSIONAL_REFERRAL.search(sentence))


def claim_problems(text: str, forbidden: re.Pattern[str], *, medical_words: bool,
                   allow_safe_mentions: bool = False) -> list[str]:
    """Why ``text`` may not be shown to customers (empty list = fine).

    ``allow_safe_mentions`` is for free-text answers a person approved (FAQs): a denial such as
    "we cannot diagnose" or a referral such as "ask a doctor about a diagnosed condition" is fine.
    Product benefits and blurbs never get it: they must state only cosmetic feel or look."""
    out = []
    for m in forbidden.finditer(text):
        if allow_safe_mentions and _is_safe_mention(text, m.start(), m.end()):
            continue
        out.append(f"forbidden claim word {m.group(0)!r}")
    for m in safety._DIAGNOSIS.finditer(text):
        if allow_safe_mentions and _is_safe_mention(text, m.start(), m.end()):
            continue
        out.append(f"diagnosis language {m.group(0)!r}")
    if medical_words:
        low = text.lower()
        out += [f"medical word {w!r}" for w in MEDICAL_WORDS if w in low]
    return list(dict.fromkeys(out))


def _check(bundle: Bundle, prows: list[tuple[int, Product]], frows: list[tuple[int, FAQ]],
           report: Report) -> None:
    # The same cross-record checks JsonCatalogueRepo makes, with row numbers.
    first: dict[str, int] = {}
    for row_no, p in prows:
        if p.sku in first:
            report.add(f"products.csv row {row_no} (SKU {p.sku})",
                       f"duplicate SKU: already used on row {first[p.sku]}")
        else:
            first[p.sku] = row_no
    for row_no, p in prows:
        for col in ("pairs_with", "avoid_combining_with"):
            for ref in getattr(p, col):
                if ref not in report.listed_skus:  # a SKU on a row that failed is reported there
                    report.add(f"products.csv row {row_no} (SKU {p.sku})",
                               f"{col} names SKU {ref!r}, which is not in products.csv")
                elif ref == p.sku:
                    report.add(f"products.csv row {row_no} (SKU {p.sku})", f"{col} names itself")
    fid: dict[str, int] = {}
    for row_no, f in frows:
        if f.id in fid:
            report.add(f"faqs.csv row {row_no}", f"duplicate id {f.id!r}: already used on row {fid[f.id]}")
        else:
            fid[f.id] = row_no
    if not prows and (not report.problems):
        report.add("products.csv", "has no products")

    # Safety: no cure / treat / guarantee / bleach / diagnosis claims.
    forbidden = _claim_regex(bundle.policies)
    products = [p for _, p in prows]
    brands = [bundle.business.brand_name] if bundle.business else []
    for row_no, p in prows:
        where = f"products.csv row {row_no} (SKU {p.sku})"
        for col, texts in (("approved_benefits", p.approved_benefits), ("blurb", [p.blurb or ""])):
            for t in texts:
                plain = safety._strip_names(t, products, brands)
                for why in claim_problems(plain, forbidden, medical_words=True):
                    report.add(where, f"{col} {t!r}: {why}. Reword it as a cosmetic feel or look "
                               "(for example 'helps skin feel soft')")
    for row_no, f in frows:
        plain = safety._strip_names(f.answer, products, brands)
        for why in claim_problems(plain, forbidden, medical_words=False, allow_safe_mentions=True):
            report.add(f"faqs.csv row {row_no} (id {f.id})",
                       f"answer: {why}. Reword it without medical promises. Denials such as "
                       "'we cannot diagnose' are fine; claims such as 'this treats acne' are not")


def _check_images(prows: list[tuple[int, Product]], images: Path | None, public: Path,
                  bundle: Bundle, report: Report) -> list[Product]:
    """Return the products with ``image`` set to ``/products/<SKU>.<ext>`` when --images is used."""
    if images is None:
        for row_no, p in prows:
            where = f"products.csv row {row_no} (SKU {p.sku})"
            if not p.image:
                report.warnings.append(f"{where}: no image. Use --images to add product photos")
            elif not (public / p.image.lstrip("/")).is_file():
                report.warnings.append(f"{where}: image {p.image} not found in {public}")
        return [p for _, p in prows]
    if not images.is_dir():
        report.add("--images", f"folder not found: {images}")
        return [p for _, p in prows]
    files = {f.name.lower(): f for f in images.iterdir() if f.is_file()}
    out = []
    for row_no, p in prows:
        where = f"products.csv row {row_no} (SKU {p.sku})"
        found: Path | None = None
        if p.image:  # a file name in the images folder, e.g. "cleanser.jpg"
            found = files.get(Path(p.image).name.lower())
        if found is None:
            found = next((files[n] for n in (p.sku.lower() + e for e in IMAGE_EXTS) if n in files), None)
        if found is None:
            report.add(where, f"missing image: put {p.sku}.jpg (or .png, .webp, .svg) in {images}")
            out.append(p)
            continue
        ext = found.suffix.lower()
        if ext not in IMAGE_EXTS:
            report.add(where, f"image {found.name}: only jpg, png, webp or svg are accepted")
            out.append(p)
            continue
        ext = ".jpg" if ext == ".jpeg" else ext
        bundle.images[p.sku] = found
        out.append(p.model_copy(update={"image": f"/products/{p.sku}{ext}"}))
    return out


# --------------------------------------------------------------------------- public API


def load_source(source: Path, business_id: str, *, images: Path | None = None,
                public: Path = DEFAULT_PUBLIC) -> tuple[Bundle, Report]:
    """Read and check the templates in ``source``. Writes nothing."""
    report = Report()
    bundle = Bundle()
    if not BUSINESS_ID_RE.fullmatch(business_id):
        report.add("--business-id", f"{business_id!r} must be lowercase letters, digits, '-' or '_'")
        return bundle, report
    if not source.is_dir():
        report.add("--source", f"folder not found: {source}")
        return bundle, report
    bundle.business = _load_model(source, "business.json", Business, business_id, report)
    bundle.policies = _load_model(source, "policies.json", Policies, business_id, report)
    prows = _load_products(source, business_id, report)
    frows = _load_faqs(source, business_id, report)
    bundle.delivery = _load_delivery(source, business_id, report)
    _check(bundle, prows, frows, report)
    bundle.products = _check_images(prows, images, public, bundle, report)
    bundle.faqs = [f for _, f in frows]
    return bundle, report


def _dump(obj: Any) -> str:
    if isinstance(obj, list):
        data: Any = [o.model_dump(mode="json") for o in obj]
    else:
        data = obj.model_dump(mode="json")
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def write_bundle(bundle: Bundle, business_id: str, out: Path, public: Path, force: bool) -> None:
    """Write the five JSON files (validated again by JsonCatalogueRepo first) and copy photos."""
    files = {
        "business.json": _dump(bundle.business),
        "products.json": _dump(bundle.products),
        "faqs.json": _dump(bundle.faqs),
        "delivery.json": _dump(bundle.delivery),
        "policies.json": _dump(bundle.policies),
    }
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / business_id
        stage.mkdir()
        for name, text in files.items():
            (stage / name).write_text(text, encoding="utf-8", newline="\n")
        JsonCatalogueRepo(Path(tmp)).validate_all()  # final gate: the loader the service uses
        out.mkdir(parents=True, exist_ok=True)
        for name in files:
            shutil.copyfile(stage / name, out / name)
    if bundle.images:
        dest = public / "products"
        dest.mkdir(parents=True, exist_ok=True)
        for p in bundle.products:
            if p.sku in bundle.images and p.image:
                shutil.copyfile(bundle.images[p.sku], dest / Path(p.image).name)


def has_whatsapp_config(business_id: str, out: Path) -> bool:
    """True when the business folder already has a channels.json that sets up WhatsApp (a phone
    number id, or mode test/live). An unreadable channels.json counts as set up (warn rather than
    stay silent)."""
    from . import channels_config  # noqa: PLC0415

    if not (out / channels_config.CHANNELS_FILE).is_file():
        return False
    try:
        cfg = channels_config.load_channels(business_id, out.parent)
    except channels_config.ChannelsConfigError:
        return True
    return bool(cfg.whatsapp.phone_number_id) or cfg.mode != "demo"


def whatsapp_image_warnings(bundle: Bundle, business_id: str, out: Path) -> list[str]:
    """WhatsApp (Meta) shows only JPEG and PNG pictures: warn for every SVG (or other non-JPEG/PNG)
    product image when the business has WhatsApp config. The website shows them fine."""
    from .channels_config import WHATSAPP_IMAGE_EXTS  # noqa: PLC0415

    if not bundle.products or not has_whatsapp_config(business_id, out):
        return []
    out_list = []
    for p in bundle.products:
        image = (p.image or "").strip()
        if image and not image.lower().split("?", 1)[0].endswith(WHATSAPP_IMAGE_EXTS):
            kind = "SVG" if image.lower().endswith(".svg") else Path(image).suffix.lstrip(".").upper()
            out_list.append(f"SKU {p.sku}: image {image} is {kind or 'not JPEG/PNG'}. This business "
                            "has WhatsApp set up, and WhatsApp only accepts JPEG and PNG, so this "
                            "product is sent as a text card without its picture. Use a .jpg or .png "
                            "photo (--images)")
    return out_list


def run(source: Path, business_id: str, out: Path, *, images: Path | None = None,
        public: Path = DEFAULT_PUBLIC, force: bool = False, check_only: bool = False,
        stream: Any = None) -> int:
    """Import; return 0 on success, 1 when there are problems (nothing written)."""
    stream = stream or sys.stdout
    bundle, report = load_source(source, business_id, images=images, public=public)
    if out.name != business_id:
        report.add("--out", f"the folder name must be the business id: use .../{business_id}")
    if not check_only and out.exists() and any(out.iterdir()) and not force:
        report.add("--out", f"{out} already exists. Nothing was changed. Use --force to replace "
                   "its five JSON files")
    if images is not None and not check_only and not force:
        for p in bundle.products:
            if p.sku in bundle.images and p.image:
                target = public / "products" / Path(p.image).name
                if target.exists() and target.read_bytes() != bundle.images[p.sku].read_bytes():
                    report.add(f"SKU {p.sku}", f"{target} already exists with a different picture. "
                               "Use --force to replace it")

    report.warnings.extend(whatsapp_image_warnings(bundle, business_id, out))
    for w in report.warnings:
        print(f"warning: {w}", file=stream)
    if not report.ok:
        print(f"\n{len(report.problems)} problem(s) found. Nothing was written. "
              "Row numbers count the header as row 1, as in Excel.", file=stream)
        for i, p in enumerate(report.problems, start=1):
            print(f"{i:>3}. {p}", file=stream)
        return 1
    summary = (f"{len(bundle.products)} products, {len(bundle.faqs)} FAQs, "
               f"{len(bundle.delivery.zones) if bundle.delivery else 0} delivery cities")
    if check_only:
        print(f"OK: {summary}. (--check: nothing written)", file=stream)
        return 0
    try:
        write_bundle(bundle, business_id, out, public, force)
    except CatalogueError as e:
        print(f"\n1 problem(s) found. Nothing was written.\n  1. {e}", file=stream)
        return 1
    print(f"OK: wrote {summary} to {out}", file=stream)
    if bundle.images:
        print(f"Copied {len(bundle.images)} photo(s) to {public / 'products'} "
              "(rebuild the website to publish them)", file=stream)
    return 0


# --------------------------------------------------------------------------- export (templates, tests)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        for v in value:
            if LIST_SEP in v:
                raise ValueError(f"list item {v!r} contains {LIST_SEP!r}")
        return f"{LIST_SEP} ".join(value)
    return str(value)


def export_business(data_dir: Path, business_id: str, dest: Path) -> None:
    """Write a business folder back out as filled-in templates (the reverse of ``run``)."""
    repo = JsonCatalogueRepo(data_dir)
    repo.validate_all()
    dest.mkdir(parents=True, exist_ok=True)

    def write_csv(name: str, cols: list[str], rows: Iterable[dict[str, Any]]) -> None:
        with (dest / name).open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            for r in rows:
                w.writerow([_cell(r[c]) for c in cols])

    products = repo.list_products(business_id)
    for p in products:
        if p.ingredients == []:
            raise ValueError(f"{p.sku}: an empty ingredients list cannot be written to CSV")
    write_csv("products.csv", PRODUCT_COLUMNS,
              ({**p.model_dump(), "price_ngn": "unknown" if p.price_ngn is None else p.price_ngn}
               for p in products))
    write_csv("faqs.csv", FAQ_COLUMNS, (f.model_dump() for f in repo.faqs(business_id)))
    delivery = repo.delivery(business_id)
    write_csv("delivery.csv", DELIVERY_COLUMNS, (z.model_dump() for z in delivery.zones))

    def write_json(name: str, data: dict[str, Any]) -> None:
        (dest / name).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                                 encoding="utf-8", newline="\n")

    write_json("delivery_info.json", delivery.model_dump(include=set(DELIVERY_INFO_FIELDS)))
    write_json("business.json", repo.get_business(business_id).model_dump(mode="json"))  # type: ignore[union-attr]
    write_json("policies.json", repo.policies(business_id).model_dump(mode="json"))


# --------------------------------------------------------------------------- CLI


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m ijoms_agent.importer",
        description="Check the client's filled-in templates and write a business data folder.",
    )
    ap.add_argument("--source", required=True, type=Path, help="folder with the filled-in templates")
    ap.add_argument("--business-id", required=True, help="e.g. demo")
    ap.add_argument("--out", required=True, type=Path, help="e.g. agent/data/businesses/demo")
    ap.add_argument("--images", type=Path, help="folder with one photo per product")
    ap.add_argument("--public", type=Path, default=DEFAULT_PUBLIC,
                    help="website public folder (photos go to <public>/products/)")
    ap.add_argument("--force", action="store_true", help="replace an existing business folder")
    ap.add_argument("--check", action="store_true", help="check only, write nothing")
    a = ap.parse_args(argv)
    return run(a.source, a.business_id, a.out, images=a.images, public=a.public,
               force=a.force, check_only=a.check)


if __name__ == "__main__":
    raise SystemExit(main())
