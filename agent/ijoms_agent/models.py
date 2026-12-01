"""Pydantic v2 models: data records, session state and the v1 API contract.

Money is always integer naira (``*_ngn``). The model never does arithmetic; code computes totals.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator

from .config import DEFAULT_MAX_MESSAGE_CHARS

SKU_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,39}$")
BUSINESS_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")

SIMULATED_ORDER_NOTICE = "This is a demo. No order was placed and no payment was taken."

Stage = Literal["enquiry", "intended_purchase", "order_confirmed_simulated"]
OrderStatus = Literal["collecting", "awaiting_confirmation", "confirmed_simulated"]
HandoverReason = Literal[
    "wants_person", "complaint", "refund", "medical_safety", "cannot_answer"
]
ErrorCode = Literal[
    "bad_request",
    "business_not_found",
    "message_too_long",
    "rate_limited",
    "daily_cap_reached",
    "agent_unavailable",
]

NairaInt = Annotated[int, Field(ge=0)]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalise_ng_phone(value: str) -> str:
    """Normalise a Nigerian mobile number to ``+234XXXXXXXXXX``; raise ValueError otherwise.

    Accepts ``0803 123 4567``, ``08031234567``, ``+2348031234567``, ``2348031234567`` and
    spacing, dashes or brackets. Mobile prefixes 070x/080x/081x/090x/091x only.
    """
    if not isinstance(value, str):
        raise ValueError("phone must be text")
    raw = re.sub(r"[\s\-().]", "", value.strip())
    if raw.startswith("+"):
        raw = raw[1:]
    if not raw.isdigit():
        raise ValueError("phone must contain digits only")
    if raw.startswith("234"):
        national = raw[3:]
        if national.startswith("0"):  # +234 0803... typed with the trunk zero
            national = national[1:]
    elif raw.startswith("0"):
        national = raw[1:]
    else:
        raise ValueError("not a Nigerian number")
    if not re.fullmatch(r"[789][01]\d{8}", national):
        raise ValueError("not a valid Nigerian mobile number")
    return "+234" + national


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _check_bid(v: str) -> str:
    if not BUSINESS_ID_RE.fullmatch(v):
        raise ValueError("invalid business_id")
    return v


def _check_sid(v: str) -> str:
    if not SESSION_ID_RE.fullmatch(v):
        raise ValueError("invalid session_id")
    return v


# --------------------------------------------------------------------------- catalogue data


class Business(_Base):
    business_id: str
    brand_name: str = Field(min_length=1)
    assistant_name: str = Field(min_length=1)
    tone: str
    languages: list[str] = Field(default_factory=list)
    description: str
    greeting: str
    disclaimer: str
    handover_contact_label: str
    currency: Literal["NGN"] = "NGN"
    quick_replies: list[str] = Field(default_factory=list, max_length=4)
    placeholder: bool = False

    _bid = field_validator("business_id")(_check_bid)


class Product(_Base):
    business_id: str
    sku: str
    name: str = Field(min_length=1)
    category: str
    size: str | None = None
    price_ngn: NairaInt | None = None  # None = unknown: the agent must say it cannot confirm
    ingredients: list[str] | None = None
    key_actives: list[str] = Field(default_factory=list)
    approved_benefits: list[str] = Field(default_factory=list)
    suitable_skin_types: list[str] = Field(default_factory=list)
    avoid_if: list[str] = Field(default_factory=list)
    usage: str | None = None
    pairs_with: list[str] = Field(default_factory=list)
    avoid_combining_with: list[str] = Field(default_factory=list)
    reorder_interval_days: int | None = Field(default=None, ge=1)
    image: str | None = None
    in_stock: bool = True
    blurb: str | None = None

    _bid = field_validator("business_id")(_check_bid)

    @field_validator("sku", "pairs_with", "avoid_combining_with", mode="before")
    @classmethod
    def _sku(cls, v):  # type: ignore[no-untyped-def]
        items = v if isinstance(v, list) else [v]
        for s in items:
            if not isinstance(s, str) or not SKU_RE.fullmatch(s):
                raise ValueError(f"invalid SKU: {s!r}")
        return v


class FAQ(_Base):
    business_id: str
    id: str
    question: str
    answer: str
    tags: list[str] = Field(default_factory=list)


class DeliveryZone(_Base):
    city: str
    fee_ngn: NairaInt
    eta_text: str


class Delivery(_Base):
    business_id: str
    zones: list[DeliveryZone]
    not_covered_text: str = "We do not deliver to that area yet. A person can help you."
    pickup: str | None = None
    payment_info_text: str | None = None
    returns_policy: str | None = None

    def zone_for(self, city: str) -> DeliveryZone | None:
        c = city.strip().casefold()
        for z in self.zones:
            if z.city.casefold() == c:
                return z
        return None


class Policies(_Base):
    business_id: str
    forbidden_claims: list[str]
    medical_referral_text: str
    handover_triggers: list[str]
    reaction_script: str
    # Phase 2/3 (WhatsApp, reminders). Optional: a demo business needs neither. Live mode requires
    # both to be real, approved wording (channels_config live checks; "[PLACEHOLDER]" text fails).
    consent_text: str | None = None   # the opt-in question for restock reminders
    privacy_text: str | None = None   # how the business uses the customer's number; how to opt out


# --------------------------------------------------------------------------- session state


class Turn(_Base):
    role: Literal["user", "assistant"]
    text: str
    at: datetime = Field(default_factory=utcnow)


class OrderItem(_Base):
    sku: str
    qty: int = Field(ge=1, le=20)


class CustomerDetails(_Base):
    name: str | None = Field(default=None, max_length=80)
    phone: str | None = None
    city: str | None = Field(default=None, max_length=60)
    address: str | None = Field(default=None, max_length=200)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str | None) -> str | None:
        return None if v is None else normalise_ng_phone(v)


class OrderDraft(_Base):
    status: OrderStatus = "collecting"
    items: list[OrderItem] = Field(default_factory=list)
    customer: CustomerDetails = Field(default_factory=CustomerDetails)
    summary_shown_turn: int | None = None  # turn_count at which the summary was shown
    simulated_order_id: str | None = None  # demo mode: the SIM- id shown to the customer
    order_id: str | None = None            # the id the OrderSink returned (every mode)


class Profile(_Base):
    skin_type: str | None = None
    concerns: list[str] = Field(default_factory=list)
    budget_ngn: NairaInt | None = None
    products_in_use: list[str] = Field(default_factory=list)


MAX_TURNS_KEPT = 12


class SessionState(_Base):
    business_id: str
    session_id: str
    turns: list[Turn] = Field(default_factory=list)
    order: OrderDraft | None = None
    profile: Profile = Field(default_factory=Profile)
    handover_open: bool = False
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    turn_count: int = Field(default=0, ge=0)

    _bid = field_validator("business_id")(_check_bid)
    _sid = field_validator("session_id")(_check_sid)

    def add_turn(self, role: Literal["user", "assistant"], text: str) -> None:
        self.turns.append(Turn(role=role, text=text))
        self.turns = self.turns[-MAX_TURNS_KEPT:]
        self.updated_at = utcnow()


# --------------------------------------------------------------------------- API contract (v1)


class ChatRequest(_Base):
    """Default limit only; the service validates with ``chat_request_model(settings.max_message_chars)``."""

    business_id: str
    session_id: str
    message: str = Field(min_length=1, max_length=DEFAULT_MAX_MESSAGE_CHARS)

    _bid = field_validator("business_id")(_check_bid)
    _sid = field_validator("session_id")(_check_sid)


@lru_cache(maxsize=8)
def chat_request_model(max_message_chars: int) -> type[ChatRequest]:
    """ChatRequest whose message limit is ``max_message_chars`` (the MAX_MESSAGE_CHARS setting)."""
    if max_message_chars == DEFAULT_MAX_MESSAGE_CHARS:
        return ChatRequest
    return create_model(  # type: ignore[call-overload,no-any-return]
        "ChatRequest", __base__=ChatRequest,
        message=(str, Field(min_length=1, max_length=max_message_chars)),
    )


class ProductCard(_Base):
    sku: str
    name: str
    size: str | None = None
    price_ngn: NairaInt | None = None
    image: str | None = None
    blurb: str | None = None
    why_recommended: str | None = None
    usage: str | None = None


class OrderLine(_Base):
    sku: str
    name: str
    qty: int
    unit_price_ngn: NairaInt
    line_total_ngn: NairaInt


class OrderView(_Base):
    status: OrderStatus
    items: list[OrderLine] = Field(default_factory=list)
    subtotal_ngn: NairaInt = 0
    delivery_fee_ngn: NairaInt | None = None
    total_ngn: NairaInt = 0
    customer: CustomerDetails = Field(default_factory=CustomerDetails)
    missing: list[str] = Field(default_factory=list)
    simulated_order_id: str | None = None
    simulated: bool = True  # False only for test/live orders (never on the website demo)
    notice: str = SIMULATED_ORDER_NOTICE


BusinessMode = Literal["demo", "test", "live"]
BUSINESS_MODES: tuple[str, ...] = ("demo", "test", "live")


class OrderRecord(_Base):
    """What an ``OrderSink`` returns for a confirmed order. Totals were computed by code."""

    order_id: str
    mode: BusinessMode
    status: Literal["simulated", "pending_payment"]
    subtotal_ngn: NairaInt = 0
    delivery_fee_ngn: NairaInt | None = None
    total_ngn: NairaInt = 0
    created_at: datetime | None = None


class HandoverView(_Base):
    requested: Literal[True] = True
    reason: HandoverReason
    summary: str
    contact_label: str
    simulated: Literal[True] = True


class ChatMeta(_Base):
    turn: int
    latency_ms: int


class ReminderPreview(_Base):
    """Website demo only: the reorder reminder that WOULD be sent ``days`` after the order (with the
    customer's consent). Nothing is planned or sent."""

    sku: str
    days: int = Field(ge=1)
    message: str


class ChatResponse(_Base):
    session_id: str
    reply: str
    stage: Stage = "enquiry"
    cards: list[ProductCard] = Field(default_factory=list)
    quick_replies: list[str] = Field(default_factory=list, max_length=4)
    order: OrderView | None = None
    handover: HandoverView | None = None
    safety_notice: str | None = None
    simulated: Literal[True] = True
    meta: ChatMeta
    reminder_preview: ReminderPreview | None = None  # demo: set on the simulated confirmation turn


class ApiErrorBody(_Base):
    code: ErrorCode
    message: str


class ApiError(_Base):
    error: ApiErrorBody


class PublicBusiness(_Base):
    business_id: str
    brand_name: str
    assistant_name: str
    greeting: str
    disclaimer: str
    quick_replies: list[str]
    simulated_notice: str = SIMULATED_ORDER_NOTICE


class TurnMeter(_Base):
    """Counts for logging and the daily cap. Never message text."""

    llm_calls: int = 0
    tool_calls: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0


class TurnResult(_Base):
    reply: str
    stage: Stage = "enquiry"
    cards: list[ProductCard] = Field(default_factory=list)
    quick_replies: list[str] = Field(default_factory=list, max_length=4)
    order: OrderView | None = None
    handover: HandoverView | None = None
    safety_notice: str | None = None
    state: SessionState
    meter: TurnMeter = Field(default_factory=TurnMeter)
    order_record: OrderRecord | None = None  # set only on the turn that confirmed an order
