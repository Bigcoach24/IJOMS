"""CatalogueRepo protocol and the JSON-file implementation (Supabase repo comes later)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Protocol

from pydantic import TypeAdapter, ValidationError

from .config import load_settings
from .models import (
    BUSINESS_ID_RE,
    FAQ,
    Business,
    Delivery,
    Policies,
    Product,
)


class CatalogueError(Exception):
    """Catalogue data is missing or invalid. The service must refuse to start."""


class CatalogueRepo(Protocol):
    def get_business(self, business_id: str) -> Business | None: ...
    def list_products(self, business_id: str) -> list[Product]: ...
    def get_product(self, business_id: str, sku: str) -> Product | None: ...
    def faqs(self, business_id: str) -> list[FAQ]: ...
    def delivery(self, business_id: str) -> Delivery: ...
    def policies(self, business_id: str) -> Policies: ...


class _Bundle:
    def __init__(
        self,
        business: Business,
        products: list[Product],
        faqs: list[FAQ],
        delivery: Delivery,
        policies: Policies,
    ) -> None:
        self.business = business
        self.products = products
        self.by_sku = {p.sku: p for p in products}
        self.faqs = faqs
        self.delivery = delivery
        self.policies = policies


class JsonCatalogueRepo:
    """Reads ``<data_dir>/<business_id>/*.json``. One business can never read another's folder.

    Data is validated on first load and cached. ``get_business`` returns ``None`` for an unknown
    business id; the other methods raise ``KeyError``. Invalid data raises ``CatalogueError``
    naming the file and the problem. ``validate_all()`` loads every business (call at startup).
    """

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self._root = Path(data_dir) if data_dir is not None else load_settings().data_dir
        self._cache: dict[str, _Bundle] = {}
        self._lock = threading.Lock()

    # ---- discovery
    def business_ids(self) -> list[str]:
        if not self._root.is_dir():
            return []
        return sorted(
            p.name for p in self._root.iterdir() if p.is_dir() and BUSINESS_ID_RE.fullmatch(p.name)
        )

    def validate_all(self) -> None:
        ids = self.business_ids()
        if not ids:
            raise CatalogueError(f"no businesses found under {self._root}")
        for bid in ids:
            self._load(bid)

    # ---- protocol
    def get_business(self, business_id: str) -> Business | None:
        b = self._bundle(business_id, missing_ok=True)
        return b.business if b else None

    def list_products(self, business_id: str) -> list[Product]:
        return list(self._require(business_id).products)

    def get_product(self, business_id: str, sku: str) -> Product | None:
        return self._require(business_id).by_sku.get(sku)

    def faqs(self, business_id: str) -> list[FAQ]:
        return list(self._require(business_id).faqs)

    def delivery(self, business_id: str) -> Delivery:
        return self._require(business_id).delivery

    def policies(self, business_id: str) -> Policies:
        return self._require(business_id).policies

    # ---- internals
    def _folder(self, business_id: str) -> Path | None:
        if not isinstance(business_id, str) or not BUSINESS_ID_RE.fullmatch(business_id):
            return None  # blocks "..", slashes, absolute paths, empty strings
        folder = (self._root / business_id).resolve()
        try:
            folder.relative_to(self._root.resolve())
        except ValueError:
            return None
        return folder if folder.is_dir() else None

    def _require(self, business_id: str) -> _Bundle:
        b = self._bundle(business_id, missing_ok=True)
        if b is None:
            raise KeyError(f"unknown business: {business_id!r}")
        return b

    def _bundle(self, business_id: str, missing_ok: bool = False) -> _Bundle | None:
        with self._lock:
            cached = self._cache.get(business_id)
        if cached:
            return cached
        if self._folder(business_id) is None:
            return None
        return self._load(business_id)

    def _load(self, business_id: str) -> _Bundle:
        folder = self._folder(business_id)
        if folder is None:
            raise CatalogueError(f"business folder not found: {business_id!r}")

        def read(name: str) -> Any:
            path = folder / name
            if not path.is_file():
                raise CatalogueError(f"{business_id}/{name}: file is missing")
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise CatalogueError(f"{business_id}/{name}: cannot read JSON ({e})") from e

        def parse(name: str, tp: Any) -> Any:
            try:
                return TypeAdapter(tp).validate_python(read(name))
            except ValidationError as e:
                raise CatalogueError(f"{business_id}/{name}: invalid data: {e}") from e

        business: Business = parse("business.json", Business)
        products: list[Product] = parse("products.json", list[Product])
        faqs: list[FAQ] = parse("faqs.json", list[FAQ])
        delivery: Delivery = parse("delivery.json", Delivery)
        policies: Policies = parse("policies.json", Policies)

        if business.business_id != business_id:
            raise CatalogueError(
                f"{business_id}/business.json: business_id {business.business_id!r} != folder name"
            )
        for kind, records in (("products", products), ("faqs", faqs)):
            for r in records:
                if r.business_id != business_id:
                    raise CatalogueError(f"{business_id}/{kind}.json: record from another business")
        for kind, rec in (("delivery", delivery), ("policies", policies)):
            if rec.business_id != business_id:
                raise CatalogueError(f"{business_id}/{kind}.json: wrong business_id")

        skus = [p.sku for p in products]
        dupes = {s for s in skus if skus.count(s) > 1}
        if dupes:
            raise CatalogueError(f"{business_id}/products.json: duplicate SKU(s) {sorted(dupes)}")
        known = set(skus)
        for p in products:
            for ref in (*p.pairs_with, *p.avoid_combining_with):
                if ref not in known:
                    raise CatalogueError(
                        f"{business_id}/products.json: {p.sku} references unknown SKU {ref}"
                    )
        fids = [f.id for f in faqs]
        if len(set(fids)) != len(fids):
            raise CatalogueError(f"{business_id}/faqs.json: duplicate FAQ id")

        bundle = _Bundle(business, products, faqs, delivery, policies)
        with self._lock:
            self._cache[business_id] = bundle
        return bundle
