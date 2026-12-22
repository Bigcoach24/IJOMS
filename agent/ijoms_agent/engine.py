"""The one function the service calls: ``run_turn()``.

    result = await run_turn(business, repo, state, message)
    result.reply, result.cards, result.order, result.handover, result.safety_notice
    result.state     # the UPDATED session state: the caller saves it
    result.meter     # counts for logs and the daily cap (never message text)

Flow: safety.precheck -> (short-circuit with fixed text, no model) OR build CONTEXT -> ADK agent
(Gemini + tools, max LLM calls, per-attempt timeout, retry on 429/503/timeout) -> guard -> state update.

Optional keyword seams (defaults keep Phase 1 behaviour exactly):
    order_sink   where a confirmed order goes (order_sink.OrderSink; default SimulatedOrderSink)
    mode         the business mode, demo | test | live (default demo); decides the confirmation
                 wording and the order labels. test/live refuse the simulated sink.

guard() does not trust the model:
  - a picked SKU must be one a tool returned in THIS turn; cards are built from the Product record
  - totals, delivery fees and order status are computed here from the catalogue
  - a confirmation only counts if the tool accepted it (summary shown on an earlier turn, plain yes)
  - the reply is post-checked (safety.postcheck) and replaced with a fixed fallback on any violation
  - handover bookkeeping is made consistent and the summary is built here

The input ``state`` is never mutated: a failed turn leaves the caller's state exactly as it was.
Errors from the model raise ``AgentUnavailable`` (with ``.reason`` and ``.meter``); so does a
failing order sink (reason ``order_failed``). Nothing is swallowed.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from typing import Union

from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.agents.run_config import RunConfig
from google.adk.models.base_llm import BaseLlm
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import ValidationError

from . import safety
from .agent import AgentReply, build_agent
from .catalogue import CatalogueRepo
from .config import Settings, load_settings
from .models import (
    Business,
    BusinessMode,
    CustomerDetails,
    HandoverReason,
    HandoverView,
    OrderDraft,
    OrderLine,
    OrderRecord,
    OrderView,
    Product,
    ProductCard,
    SessionState,
    Stage,
    TurnMeter,
    TurnResult,
)
from .order_sink import (
    SIMULATED_SINK,
    OrderSink,
    SimulatedOrderSink,
    check_mode,
    confirmation_reply,
    demo_confirmation_reply,
    order_notice,
)
from .prompts import build_context, build_message
from .tools import Toolbox, missing_fields

log = logging.getLogger(__name__)

APP_NAME = "ijoms_agent"
MAX_CARDS = 3
RETRY_BACKOFF_S = 2.0          # seconds * attempt number; tests set it to 0

_TRANSIENT = ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "overloaded")
_CANCEL = re.compile(
    r"\b(cancel|forget (it|the order)|no longer|don'?t want|do not want|i no want|stop the order|"
    r"remove (it|everything)|never mind|nevermind)\b",
    re.IGNORECASE,
)
_CLAIMS_CONFIRMED = re.compile(
    r"\b(order|it)\b[^.?!]{0,25}\b(is|has been|was|now) (confirmed|complete|done)\b", re.IGNORECASE
)
_SKIN_TYPES = {"oily", "dry", "combination", "normal", "sensitive"}

NOT_CONFIRMED_REPLY = (
    "Nearly there! Before I confirm, please check the order summary and reply yes if it all looks right."
)


def confirmed_reply(order_id: str) -> str:
    """Demo-mode confirmation text (order_sink.confirmation_reply covers every mode)."""
    return demo_confirmation_reply(order_id)


class AgentUnavailable(Exception):
    """The model could not produce a usable answer. Map to ``agent_unavailable`` (HTTP 503).

    reason: upstream_rate_limited | upstream_unavailable | timeout | llm_call_limit |
            bad_output | model_error | order_failed
    meter:  what was spent before failing (count it against the daily cap).
    """

    def __init__(self, reason: str, meter: TurnMeter | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.meter = meter or TurnMeter()


# --------------------------------------------------------------------------- model call


class _Spend:
    def __init__(self) -> None:
        self.llm_calls = 0
        self.t_in = 0
        self.t_out = 0


def output_tokens(usage: object) -> int:
    """Billed output tokens of one response: the answer plus thinking (billed as output)."""
    answer = getattr(usage, "candidates_token_count", None) or 0
    thinking = getattr(usage, "thoughts_token_count", None) or 0
    return int(answer) + int(thinking)


async def _call_model(agent, text: str, max_llm_calls: int, spend: _Spend) -> AgentReply:  # type: ignore[no-untyped-def]
    runner = InMemoryRunner(agent=agent, app_name=APP_NAME)
    user_id, session_id = "customer", uuid.uuid4().hex
    await runner.session_service.create_session(app_name=APP_NAME, user_id=user_id, session_id=session_id)
    content = types.Content(role="user", parts=[types.Part(text=text)])
    final_text = ""
    async for event in runner.run_async(
        user_id=user_id, session_id=session_id, new_message=content,
        run_config=RunConfig(max_llm_calls=max_llm_calls),
    ):
        usage = getattr(event, "usage_metadata", None)
        if usage is not None:                       # one per model response
            spend.llm_calls += 1
            spend.t_in += usage.prompt_token_count or 0
            spend.t_out += output_tokens(usage)
        if event.is_final_response() and event.content and event.content.parts:
            final_text = "".join(
                p.text or "" for p in event.content.parts if not getattr(p, "thought", False)
            )
    if not final_text.strip():
        raise ValueError("model returned no final response")
    return AgentReply.model_validate_json(final_text)


def _is_transient(exc: BaseException) -> bool:
    code = getattr(exc, "code", None)
    if code in (429, 503):
        return True
    return any(s in str(exc) for s in _TRANSIENT)


# --------------------------------------------------------------------------- order helpers


def settle_order(o: OrderDraft, turn: int) -> bool:
    """Set status from completeness. Returns True when the summary is shown for the first time now."""
    if o.status == "confirmed_simulated":
        return False
    if not missing_fields(o):
        if o.status != "awaiting_confirmation" or o.summary_shown_turn is None:
            o.status = "awaiting_confirmation"
            o.summary_shown_turn = turn
            return True
        return False
    o.status = "collecting"
    o.summary_shown_turn = None
    return False


def order_view(o: OrderDraft, repo: CatalogueRepo, business_id: str,
               mode: BusinessMode = "demo") -> OrderView:
    """Every number here is computed by code from the catalogue and delivery zones. In test/live the
    view is not labelled simulated and carries that mode's notice."""
    lines: list[OrderLine] = []
    for it in o.items:
        p = repo.get_product(business_id, it.sku)
        if p is None or p.price_ngn is None:
            continue
        lines.append(OrderLine(sku=p.sku, name=p.name, qty=it.qty, unit_price_ngn=p.price_ngn,
                               line_total_ngn=p.price_ngn * it.qty))
    subtotal = sum(line.line_total_ngn for line in lines)
    fee = None
    if o.customer.city:
        zone = repo.delivery(business_id).zone_for(o.customer.city)
        fee = zone.fee_ngn if zone else None
    demo = mode == "demo"
    return OrderView(
        status=o.status, items=lines, subtotal_ngn=subtotal, delivery_fee_ngn=fee,
        total_ngn=subtotal + (fee or 0), customer=CustomerDetails(**o.customer.model_dump()),
        missing=missing_fields(o), simulated_order_id=o.simulated_order_id if demo else None,
        simulated=demo, notice=order_notice(mode),
    )


def stage_for(o: OrderDraft | None) -> Stage:
    if o is None:
        return "enquiry"
    return "order_confirmed_simulated" if o.status == "confirmed_simulated" else "intended_purchase"


def _why(p: Product, skin_type: str | None) -> str | None:
    """Built from approved catalogue text only."""
    parts = []
    types_ = [t for t in p.suitable_skin_types if t.lower() != "all"]
    if skin_type and any(skin_type.lower() in t.lower() for t in p.suitable_skin_types):
        parts.append(f"Listed as suitable for {skin_type.lower()} skin.")
    elif types_:
        parts.append(f"Listed for {', '.join(types_[:3])} skin.")
    if p.approved_benefits:
        parts.append(p.approved_benefits[0].rstrip(".") + ".")
    return " ".join(parts) or None


def card_for(p: Product, skin_type: str | None) -> ProductCard:
    return ProductCard(sku=p.sku, name=p.name, size=p.size, price_ngn=p.price_ngn, image=p.image,
                       blurb=p.blurb, why_recommended=_why(p, skin_type), usage=p.usage)


_DEFAULT_SUMMARY: dict[str, str] = {
    "wants_person": "Customer asked to talk to a person.",
    "complaint": "Customer has a complaint.",
    "refund": "Customer asked about a refund or return.",
    "medical_safety": ("Customer raised a medical or skin-safety question. The assistant gave the "
                       "standard referral text and no advice."),
    "cannot_answer": "The assistant could not answer from the approved information.",
}


def handover_summary(reason: HandoverReason, model_summary: str | None, state: SessionState,
                     shown: list[str], repo: CatalogueRepo) -> str:
    parts = [safety.sanitize_short(model_summary, 300) or _DEFAULT_SUMMARY[reason]]
    if shown:
        parts.append("Shown: " + ", ".join(shown[:4]) + ".")
    o = state.order
    if o is not None:
        names = {p.sku: p.name for p in repo.list_products(state.business_id)}
        items = ", ".join(f"{i.qty} x {names.get(i.sku, i.sku)}" for i in o.items) or "no items yet"
        miss = missing_fields(o)
        parts.append(f"Simulated order ({o.status}): {items}"
                     + (f"; missing {', '.join(miss)}." if miss else "."))
    return " ".join(parts)[:600]


def _merge_profile(state: SessionState, out: AgentReply) -> None:
    upd, prof = out.profile_updates, state.profile
    if upd.skin_type:
        st = upd.skin_type.strip().lower()
        if st in _SKIN_TYPES:
            prof.skin_type = st
    for src, dst in ((upd.concerns, prof.concerns), (upd.products_in_use, prof.products_in_use)):
        for item in src:
            clean = safety.sanitize_short(item, 40)
            if clean and clean.lower() not in (d.lower() for d in dst):
                dst.append(clean)
        del dst[:-6]                               # keep the newest six
    if upd.budget_ngn is not None and 0 < upd.budget_ngn <= 10_000_000:
        prof.budget_ngn = int(upd.budget_ngn)


def _quick_replies(raw: list[str], fallback: list[str]) -> list[str]:
    out: list[str] = []
    for q in raw:
        q = " ".join(q.split())
        if safety.quick_reply_ok(q) and q.lower() not in (o.lower() for o in out):
            out.append(q)
    return (out or list(fallback))[:4]


# --------------------------------------------------------------------------- the turn


async def run_turn(
    business: Business,
    repo: CatalogueRepo,
    state: SessionState,
    message: str,
    *,
    llm: Union[str, BaseLlm, None] = None,
    settings: Settings | None = None,
    order_sink: OrderSink | None = None,
    mode: BusinessMode = "demo",
) -> TurnResult:
    """Run one customer turn. Signature per ARCHITECTURE section 6; ``llm``/``settings`` are
    optional test seams (default: ``settings.model_name`` and ``load_settings()``); ``order_sink``
    and ``mode`` are the Phase 2/3 seams (default: simulated orders, demo wording).

    Raises ``ValueError`` for a programming error (state from another business, empty message,
    unknown mode, test/live with the simulated sink) and ``AgentUnavailable`` when the model fails
    after retries or the order sink fails.
    """
    check_mode(mode)
    sink: OrderSink = order_sink if order_sink is not None else SIMULATED_SINK
    if mode != "demo" and isinstance(sink, SimulatedOrderSink):
        raise ValueError("test and live modes need a real order sink (e.g. RepoOrderSink)")
    settings = settings or load_settings()
    started = time.monotonic()
    bid = business.business_id
    if state.business_id != bid:
        raise ValueError("session belongs to a different business")
    message = (message or "").strip()[: settings.max_message_chars]
    if not message:
        raise ValueError("empty message")

    st = state.model_copy(deep=True)
    st.turn_count += 1
    turn = st.turn_count
    policies = repo.policies(bid)
    meter = TurnMeter()

    pre = safety.precheck(message, policies, business.handover_contact_label, turn, mode)
    if pre.secret_found:
        meter.violations.append("secret_in_customer_message")

    # ---- short-circuit: fixed text, no model
    if pre.short_circuit:
        assert pre.reply is not None and pre.handover_reason is not None
        meter.violations.append(f"precheck_{pre.category}")
        st.handover_open = True
        handover = HandoverView(
            reason=pre.handover_reason,
            summary=handover_summary(pre.handover_reason, None, st, [], repo),
            contact_label=business.handover_contact_label,
        )
        st.add_turn("user", safety.mask_phones(pre.redacted))
        st.add_turn("assistant", pre.reply)
        result = TurnResult(
            reply=pre.reply, stage=stage_for(st.order), cards=[], quick_replies=[],
            order=order_view(st.order, repo, bid, mode) if st.order else None, handover=handover,
            safety_notice=pre.notice, state=st, meter=meter,
        )
        _log(bid, turn, meter, started, short_circuit=pre.category)
        return result

    # ---- model call with retry
    products = repo.list_products(bid)
    delivery = repo.delivery(bid)
    model = llm if llm is not None else settings.model_name
    spend = _Spend()
    toolbox: Toolbox | None = None
    out: AgentReply | None = None
    attempts = max(1, settings.retry_attempts)
    for attempt in range(attempts):
        toolbox = Toolbox(repo, st, pre.redacted)   # fresh working copy each attempt
        can_confirm = bool(
            st.order and st.order.status == "awaiting_confirmation"
            and st.order.summary_shown_turn is not None and st.order.summary_shown_turn < turn
        )
        context = build_context(business, delivery, products, st, toolbox.order_for_model(), can_confirm)
        text = build_message(context, st, pre.redacted, settings.history_turns, settings.max_message_chars)
        agent = build_agent(business, policies, toolbox.as_list(), model, settings.max_output_tokens,
                            settings.thinking_level, mode=mode)
        try:
            # Each attempt has its own timeout; the service's request_timeout_s covers all of them.
            out = await asyncio.wait_for(
                _call_model(agent, text, settings.max_llm_calls, spend), settings.model_attempt_timeout_s
            )
            break
        except Exception as exc:  # noqa: BLE001 - classified and re-raised below, never swallowed
            meter = _meter_from(meter, spend, toolbox)
            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                if attempt < attempts - 1:            # a slow attempt is retried like a 503
                    await asyncio.sleep(RETRY_BACKOFF_S * (attempt + 1))
                    continue
                raise AgentUnavailable("timeout", meter) from exc
            if isinstance(exc, LlmCallsLimitExceededError):
                raise AgentUnavailable("llm_call_limit", meter) from exc
            if isinstance(exc, (ValidationError, ValueError)):
                raise AgentUnavailable("bad_output", meter) from exc
            if _is_transient(exc):
                if attempt < attempts - 1:
                    await asyncio.sleep(RETRY_BACKOFF_S * (attempt + 1))
                    continue
                code = getattr(exc, "code", None)
                reason = "upstream_rate_limited" if code == 429 or "429" in str(exc) else "upstream_unavailable"
                raise AgentUnavailable(reason, meter) from exc
            raise AgentUnavailable("model_error", meter) from exc
    assert out is not None and toolbox is not None
    meter = _meter_from(meter, spend, toolbox)

    # ---- guard
    v = meter.violations
    seen_list = list(toolbox.seen.values())

    picks = [s for s in dict.fromkeys(out.pick_skus) if s in toolbox.seen]
    if len(picks) != len(out.pick_skus):
        v.append("invented_or_unseen_pick")
    if len(picks) > MAX_CARDS:
        picks = picks[:MAX_CARDS]
        v.append("too_many_picks")

    # order: the tools worked on a copy; adopt it, then settle status in code
    st.order = toolbox.order
    if out.order_action == "cancel" and st.order and st.order.status != "confirmed_simulated":
        if _CANCEL.search(pre.redacted):
            st.order = None
        else:
            v.append("cancel_without_customer_request")
    if st.order:
        settle_order(st.order, turn)
    if out.order_action == "confirmed" and not toolbox.confirmed_now:
        v.append("claimed_confirmation_without_tool")

    # cards: one per pick, built from the record. Not shown on the confirmation turn.
    skin = st.profile.skin_type or out.profile_updates.skin_type
    cards = [] if toolbox.confirmed_now else [card_for(toolbox.seen[s], skin) for s in picks]

    # the confirmed order goes to the sink (simulated in demo, the orders repo in test/live)
    record: OrderRecord | None = None
    if toolbox.confirmed_now and st.order and st.order.simulated_order_id:
        try:
            record = await sink.create_order(business, st, st.order, mode)
        except Exception as exc:  # noqa: BLE001 - classified and re-raised, never swallowed
            meter.violations.append("order_sink_failed")
            raise AgentUnavailable("order_failed", meter) from exc
        st.order.order_id = record.order_id
        if mode != "demo":
            st.order.simulated_order_id = None

    # reply
    notice = pre.notice
    if toolbox.confirmed_now and record is not None:
        reply = confirmation_reply(record.order_id, mode)
    elif (out.order_action == "confirmed" or _CLAIMS_CONFIRMED.search(out.reply)) and not (
        st.order and st.order.status == "confirmed_simulated"
    ):
        if "claimed_confirmation_without_tool" not in v:
            v.append("claimed_confirmation_without_tool")
        reply = NOT_CONFIRMED_REPLY if st.order else safety.FALLBACK_NO_CARDS
    else:
        pc = safety.postcheck(
            out.reply, policies=policies, catalogue=products, seen=seen_list,
            brand_names=[business.brand_name, business.assistant_name], has_cards=bool(cards),
            free_delivery_ok=any(z.fee_ngn == 0 for z in delivery.zones),
        )
        reply = pc.reply
        v.extend(pc.violations)
        notice = pc.notice or notice

    # handover
    handover = None
    reason = out.handoff_reason
    if out.needs_human and reason is None:
        v.append("handoff_without_reason")
        reason = "cannot_answer"
    if not out.needs_human and reason is not None:
        v.append("reason_without_handoff")
        reason = None
    if out.needs_human and reason is not None:
        st.handover_open = True
        handover = HandoverView(
            reason=reason,
            summary=handover_summary(reason, out.handoff_summary, st, [c.name for c in cards], repo),
            contact_label=business.handover_contact_label,
        )

    _merge_profile(st, out)

    # quick replies
    if st.order and st.order.status == "awaiting_confirmation":
        quick = ["Yes, confirm", "Change something"]
    elif toolbox.city_not_covered and handover is None:
        quick = _quick_replies(out.quick_replies, []) or ["Talk to a person"]
        if "Talk to a person" not in quick:
            quick = (quick[:3] + ["Talk to a person"])
    else:
        quick = _quick_replies(out.quick_replies, [] if st.turn_count > 1 else business.quick_replies)
    st.add_turn("user", safety.mask_phones(pre.redacted))
    st.add_turn("assistant", reply)
    result = TurnResult(
        reply=reply, stage=stage_for(st.order), cards=cards, quick_replies=quick[:4],
        order=order_view(st.order, repo, bid, mode) if st.order else None, handover=handover,
        safety_notice=notice, state=st, meter=meter, order_record=record,
    )
    _log(bid, turn, meter, started)
    return result


def _meter_from(meter: TurnMeter, spend: _Spend, toolbox: Toolbox | None) -> TurnMeter:
    return TurnMeter(
        llm_calls=spend.llm_calls,
        tool_calls=list(toolbox.calls) if toolbox else [],
        violations=list(meter.violations),
        input_tokens=spend.t_in,
        output_tokens=spend.t_out,
    )


def _log(business_id: str, turn: int, meter: TurnMeter, started: float, short_circuit: str | None = None) -> None:
    """Counts only: never message text, names, phones or addresses."""
    log.info(
        "turn_done",
        extra={
            "business_id": business_id, "turn": turn, "llm_calls": meter.llm_calls,
            "tool_calls": meter.tool_calls, "violations": meter.violations,
            "input_tokens": meter.input_tokens, "output_tokens": meter.output_tokens,
            "short_circuit": short_circuit, "latency_ms": int((time.monotonic() - started) * 1000),
        },
    )
