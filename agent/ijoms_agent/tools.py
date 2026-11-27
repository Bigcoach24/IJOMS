"""The agent's tools, bound to ONE business at construction (the model can never choose one).

Read-only, over the CatalogueRepo:
  search_products   keyword / skin type / category / budget search
  get_product       full approved details of one product
  get_faq           approved FAQ answers
  get_delivery      covered cities and delivery times

State tools, over this turn's working copy of the order draft:
  update_order            items, name, phone, city, address. Phone and city validated by CODE.
  confirm_simulated_order allowed only after a summary was shown on an EARLIER turn, the draft is
                          unchanged since, and the customer's message is a plain confirmation.

The model never sees a price number: tools say ``price_known`` and filter by budget in code, so a
price cannot be repeated or invented in the reply. Cards, totals and fees are rendered by the
engine from the catalogue record. Every product a tool returns is recorded in ``seen`` so the
engine can verify the model's picks (a pick must be a SKU a tool returned in THIS turn).
"""

from __future__ import annotations

import re
import secrets
import string
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

from .catalogue import CatalogueRepo
from .models import Delivery, DeliveryZone, OrderDraft, OrderItem, Product, SessionState, normalise_ng_phone

MAX_RESULTS = 9
MAX_FAQS = 3

_CONFIRM = re.compile(
    r"\b(yes|yeah|yep|yup|confirm(ed)?|go ahead|proceed|place (it|the order|am)|ok(ay)?|sure|"
    r"correct|that'?s (right|correct|fine)|do am|oya|na so|e correct|send am|i agree)\b",
    re.IGNORECASE,
)
_NOT_CONFIRM = re.compile(
    r"\b(no|not|don'?t|do not|wait|hold on|cancel|change|instead|stop|but|abeg wait|make i)\b",
    re.IGNORECASE,
)


# Common Nigerian ways to say yes. "no wahala" / "no problem" contain "no" but mean yes, so they are
# taken out BEFORE the hedge check; anything else with "no", "but", "change"... is still refused.
_YES_PHRASES = re.compile(
    r"\b(no wahala|no problem|no issues?|no qualms|e dey (okay|ok|fine|correct)|e good|all (good|correct)|"
    r"sounds good|perfect|go on|yes o+|yes ma|yes sir|na im|na so)\b",
    re.IGNORECASE,
)


def is_plain_confirmation(message: str) -> bool:
    """A short yes with no hedge. 'Yes but change the city' is not a confirmation.

    Only ever consulted after the order summary was shown (confirm_simulated_order checks that).
    """
    m = message.strip()
    if len(m.split()) > 12:
        return False
    rest = _YES_PHRASES.sub(" ", m)
    said_yes = bool(_CONFIRM.search(m)) or rest != m
    return said_yes and not _NOT_CONFIRM.search(rest)


# City spellings customers use, per covered city (normalised: lower case, letters only). Kept in
# code so the client's delivery.json stays a plain list of zones.
_CITY_ALIASES: dict[str, tuple[str, ...]] = {
    "portharcourt": ("ph", "phc", "portharcourtcity", "porthacourt", "portharcourt"),
    "lagos": ("lag", "lasgidi", "eko"),
    "abuja": ("fct", "abujafct", "fctabuja"),
}
_CITY_NOISE = re.compile(r"\b(state|city|metropolis|town|nigeria|ng)\b", re.IGNORECASE)


def _city_key(city: str) -> str:
    c = _CITY_NOISE.sub(" ", city.casefold())
    return re.sub(r"[^a-z]", "", c)


def find_zone(delivery: Delivery, city: str) -> DeliveryZone | None:
    """zone_for() plus tolerance: case, "State"/"City", hyphens, dots, spaces and common aliases."""
    z = delivery.zone_for(city)
    if z is not None:
        return z
    key = _city_key(city)
    if not key:
        return None
    for z in delivery.zones:
        zkey = _city_key(z.city)
        if key == zkey or key in _CITY_ALIASES.get(zkey, ()):
            return z
    return None


def new_simulated_order_id() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "SIM-" + "".join(secrets.choice(alphabet) for _ in range(6))


def _words(text: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split() if len(w) >= 3}


class OrderItemIn(BaseModel):
    """One line of the order as the model sends it."""

    sku: str = Field(description="A SKU returned by search_products or get_product.")
    qty: int = Field(default=1, description="Quantity, 1 to 20.")


class Toolbox:
    """All tools for one business and one turn. Build a new one per model attempt."""

    def __init__(self, repo: CatalogueRepo, state: SessionState, message: str) -> None:
        self.business_id = state.business_id
        self.repo = repo
        self.turn = state.turn_count          # the CURRENT turn number
        self.message = message                # redacted customer message, for the confirm check
        self.order: OrderDraft | None = state.order.model_copy(deep=True) if state.order else None
        self.order_changed = False
        self.confirmed_now = False
        self.city_not_covered: str | None = None
        self.seen: dict[str, Product] = {}    # sku -> record, every product a tool returned
        self.calls: list[str] = []

    # ------------------------------------------------------------------ helpers
    def _products(self) -> list[Product]:
        return self.repo.list_products(self.business_id)

    def _remember(self, products: list[Product]) -> None:
        for p in products:
            self.seen[p.sku] = p

    @staticmethod
    def _slim(p: Product) -> dict[str, Any]:
        return {
            "sku": p.sku, "name": p.name, "category": p.category, "size": p.size,
            "suitable_skin_types": p.suitable_skin_types, "key_actives": p.key_actives,
            "approved_benefits": p.approved_benefits, "in_stock": p.in_stock,
            "price_known": p.price_ngn is not None,
        }

    def _find(self, sku_or_name: str) -> Product | None:
        key = (sku_or_name or "").strip()
        p = self.repo.get_product(self.business_id, key.upper())
        if p:
            return p
        low = key.lower()
        for q in self._products():
            if q.name.lower() == low:
                return q
        return None

    # ------------------------------------------------------------------ read-only tools
    def search_products(
        self, query: str = "", skin_type: str = "", category: str = "", max_price_ngn: int = 0
    ) -> dict:
        """Search this shop's products. Leave everything empty to see the whole range.

        Args:
          query: words the customer used, e.g. "oily skin serum" or "sunscreen".
          skin_type: oily, dry, combination, normal or sensitive. Empty if unknown.
          category: cleanser, toner, serum, moisturiser, sunscreen, body, mask or bundle. Empty for any.
          max_price_ngn: the customer's budget in naira as a whole number, 0 if none.
        """
        self.calls.append("search_products")
        products = self._products()
        q = _words(query)
        st = skin_type.strip().lower()
        cat = category.strip().lower()
        scored: list[tuple[int, int, Product]] = []
        for idx, p in enumerate(products):
            if cat and p.category.lower() != cat:
                continue
            types_ = [t.lower() for t in p.suitable_skin_types]
            if st and not any(st in t for t in types_) and "all" not in types_:
                continue
            if max_price_ngn and max_price_ngn > 0 and (p.price_ngn is None or p.price_ngn > max_price_ngn):
                continue
            hay = _words(" ".join([p.name, p.category, p.blurb or "", *p.approved_benefits,
                                   *p.key_actives, *p.suitable_skin_types]))
            score = len(q & hay)
            if q and score == 0:
                continue
            scored.append((-score, idx, p))
        scored.sort(key=lambda t: (t[0], t[1]))
        hits = [p for _, _, p in scored][:MAX_RESULTS]
        status = "ok"
        if not hits and (q or cat or st):
            status = "no_match"
        self._remember(hits)
        return {"status": status, "results": [self._slim(p) for p in hits]}

    def get_product(self, sku: str) -> dict:
        """Full approved details of one product: ingredients, usage, who should avoid it, what it pairs with.

        Args:
          sku: the product SKU from search_products (a product name also works).
        """
        self.calls.append("get_product")
        p = self._find(sku)
        if p is None:
            return {"status": "not_found",
                    "note": "This shop has no such product. Do not describe it. Offer the real range."}
        self._remember([p])
        names = {q.sku: q.name for q in self._products()}
        return {
            "status": "ok",
            **self._slim(p),
            "ingredients": p.ingredients if p.ingredients is not None else "not confirmed",
            "usage": p.usage or "not confirmed",
            "avoid_if": p.avoid_if,
            "pairs_with": [{"sku": s, "name": names.get(s, s)} for s in p.pairs_with],
            "avoid_combining_with": [{"sku": s, "name": names.get(s, s)} for s in p.avoid_combining_with],
            "blurb": p.blurb,
        }

    def get_faq(self, query: str) -> dict:
        """Approved answers to common questions (delivery, payment, returns, routine, patch test...).

        Args:
          query: the customer's question in a few words.
        """
        self.calls.append("get_faq")
        q = _words(query)
        scored = []
        for f in self.repo.faqs(self.business_id):
            score = len(q & _words(" ".join([f.question, f.answer, *f.tags]))) + 2 * len(q & set(f.tags))
            if score:
                scored.append((score, f))
        scored.sort(key=lambda t: -t[0])
        hits = [{"id": f.id, "question": f.question, "answer": f.answer} for _, f in scored[:MAX_FAQS]]
        return {"status": "ok" if hits else "no_match", "faqs": hits}

    def get_delivery(self, city: str = "") -> dict:
        """Delivery cities and times. Fees are shown by the app on the order summary, never in your reply.

        Args:
          city: the customer's city, or empty to list all covered cities.
        """
        self.calls.append("get_delivery")
        d = self.repo.delivery(self.business_id)
        out: dict[str, Any] = {
            "covered_cities": [z.city for z in d.zones],
            "pickup": d.pickup, "payment_info": d.payment_info_text, "returns_policy": d.returns_policy,
        }
        if city.strip():
            z = find_zone(d, city)
            out["city"] = city.strip()
            out["covered"] = z is not None
            out["eta"] = z.eta_text if z else None
            if z is None:
                out["note"] = d.not_covered_text
        return out

    # ------------------------------------------------------------------ state tools
    def update_order(
        self,
        items: Optional[list[OrderItemIn]] = None,
        name: Optional[str] = None,
        phone: Optional[str] = None,
        city: Optional[str] = None,
        address: Optional[str] = None,
    ) -> dict:
        """Create or change the order draft. Send only what the customer just told you; null keeps a value.

        Args:
          items: the FULL list of products and quantities the customer now wants (replaces the old list).
          name: the customer's name.
          phone: the customer's Nigerian phone number exactly as they typed it.
          city: the delivery city.
          address: the delivery address.
        """
        self.calls.append("update_order")
        errors: list[str] = []
        if self.order is None or self.order.status == "confirmed_simulated":
            self.order = OrderDraft()          # a new order after a confirmed one starts fresh
            self.order_changed = True
        o = self.order
        before = o.model_dump(include={"items", "customer"})

        if items is not None:
            new_items: list[OrderItem] = []
            for it in items:
                if isinstance(it, dict):
                    it = OrderItemIn.model_validate(it)
                p = self._find(it.sku)
                if p is None:
                    errors.append(f"unknown_product:{it.sku}")
                    continue
                if not p.in_stock:
                    errors.append(f"out_of_stock:{p.sku}")
                    continue
                if p.price_ngn is None:
                    errors.append(f"price_not_confirmed:{p.sku}")
                    continue
                if not 1 <= int(it.qty) <= 20:
                    errors.append(f"bad_quantity:{p.sku}")
                    continue
                self._remember([p])
                merged = next((n for n in new_items if n.sku == p.sku), None)
                if merged:
                    merged.qty = min(20, merged.qty + int(it.qty))
                else:
                    new_items.append(OrderItem(sku=p.sku, qty=int(it.qty)))
            if new_items or not errors:
                o.items = new_items
        if name is not None and name.strip():
            o.customer.name = " ".join(name.split())[:80]
        if phone is not None and phone.strip():
            try:
                o.customer.phone = normalise_ng_phone(phone)
            except ValueError:
                errors.append("phone_invalid")
        if city is not None and city.strip():
            zone = find_zone(self.repo.delivery(self.business_id), city)
            if zone is None:
                errors.append("city_not_covered")
                self.city_not_covered = city.strip()[:60]
            else:
                o.customer.city = zone.city
        if address is not None and address.strip():
            o.customer.address = " ".join(address.split())[:200]

        if o.model_dump(include={"items", "customer"}) != before:
            self.order_changed = True
            o.status = "collecting"            # any change invalidates an earlier summary
            o.summary_shown_turn = None
        return {
            "status": "error" if errors and not self.order_changed else "ok",
            "errors": errors,
            "order": self.order_for_model(),
        }

    def confirm_simulated_order(self) -> dict:
        """Confirm the SIMULATED order. Only after the summary was shown and the customer clearly said yes."""
        self.calls.append("confirm_simulated_order")
        o = self.order
        if o is None:
            return {"status": "refused", "reason": "no_order"}
        if o.status == "confirmed_simulated":
            return {"status": "already_confirmed", "simulated_order_id": o.simulated_order_id}
        if o.status != "awaiting_confirmation" or o.summary_shown_turn is None or self.order_changed:
            return {"status": "refused", "reason": "summary_not_shown_yet",
                    "note": "Show the summary first; confirm on a later turn."}
        if o.summary_shown_turn >= self.turn:
            return {"status": "refused", "reason": "summary_shown_this_turn"}
        if missing_fields(o):
            return {"status": "refused", "reason": "missing_details", "missing": missing_fields(o)}
        if not is_plain_confirmation(self.message):
            return {"status": "refused", "reason": "customer_did_not_clearly_confirm"}
        o.status = "confirmed_simulated"
        o.simulated_order_id = new_simulated_order_id()
        self.confirmed_now = True
        return {"status": "confirmed_simulated", "simulated_order_id": o.simulated_order_id,
                "note": "Simulated only: no order was placed and no payment was taken."}

    # ------------------------------------------------------------------ views
    def order_for_model(self) -> dict | None:
        """The draft as the model may see it: names and quantities, no prices, phone masked."""
        o = self.order
        if o is None:
            return None
        names = {p.sku: p.name for p in self._products()}
        c = o.customer
        return {
            "status": o.status,
            "items": [{"sku": i.sku, "name": names.get(i.sku, i.sku), "qty": i.qty} for i in o.items],
            "name": c.name, "phone": "on file" if c.phone else None, "city": c.city,
            "address": c.address, "missing": missing_fields(o),
        }

    def as_list(self) -> list[Callable[..., dict]]:
        return [self.search_products, self.get_product, self.get_faq, self.get_delivery,
                self.update_order, self.confirm_simulated_order]


def missing_fields(o: OrderDraft) -> list[str]:
    out = []
    if not o.items:
        out.append("items")
    for f in ("name", "phone", "city", "address"):
        if not getattr(o.customer, f):
            out.append(f)
    return out
