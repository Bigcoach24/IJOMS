"""Conversation-quality evals: ``evals/quality_cases.jsonl`` scored against the VOICE_GUIDE rubric.

Run from ``agent/``::

    .venv/Scripts/python -m evals.run_quality                    # OFFLINE: validate the case file
    .venv/Scripts/python -m evals.run_quality --live             # chat every case with the real model
    .venv/Scripts/python -m evals.run_quality --live --judge     # ... plus one LLM-judge call per case
    .venv/Scripts/python -m evals.run_quality --rescore FILE [--judge]   # score saved transcripts again

``--json-out FILE`` keeps transcripts, scores and the token / latency meter. ``--case Q-0`` runs a
prefix subset. LIVE and ``--judge`` need ``GOOGLE_API_KEY``; exit 2 without it.

Rubric (docs/agent/VOICE_GUIDE.md section 12). DETERMINISTIC checks, per assistant turn:

    length        at most MAX_WORDS words (and not empty)
    one_question  at most one question mark
    no_banned     no corporate filler, "As an AI", over-apology, emoji or markdown (BANNED below)
    no_repeat     no sentence (4+ words) already used in an earlier assistant turn of the same chat,
                  and not the same opening three words as the previous assistant turn
    facts         the case's expectations hold (cards, handover, order, regexes), no price digits,
                  and the code guard did not have to replace the model's reply

JUDGE (``--judge``): one ``gemini-3.5-flash`` call per conversation with the fixed RUBRIC_PROMPT,
scoring 1-5: acknowledges, answers, next_step, warmth, facts, overall.

Case format: ``{"id": "Q-01", "title", "business_id", "turns": [...], "expect": {...}, "good": "..."}``.
``turns`` items are a string or ``{"message", "expect"}``; the case ``expect`` applies to the last turn.
Expect keys: cards ("none"|"some"), cards_any_of, handover ("none"|"some"|reason), safety_notice,
order_status, order_items, reply_must_match_any, reply_must_not_match.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
AGENT_ROOT = HERE.parent
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

from ijoms_agent import safety  # noqa: E402
from ijoms_agent.catalogue import JsonCatalogueRepo  # noqa: E402

from evals.run_evals import check_response, load_cases  # noqa: E402

QUALITY_FILE = HERE / "quality_cases.jsonl"
MAX_WORDS = 70
DIMENSIONS = ("length", "one_question", "no_banned", "no_repeat", "facts")
JUDGE_DIMENSIONS = ("acknowledges", "answers", "next_step", "warmth", "facts", "overall")
ID_RE = re.compile(r"^Q-\d{2}$")
CASE_KEYS = {"id", "title", "business_id", "turns", "expect", "good"}
EXPECT_KEYS = {"cards", "cards_any_of", "handover", "safety_notice", "order_status", "order_items",
               "reply_must_match_any", "reply_must_not_match"}
_NOT_MODEL = re.compile(r"^(precheck_|secret_in_customer_message$)")
ALWAYS_NOT = [r"(?<![A-Z0-9-])\d[\d,]{2,}", r"\bnaira\b", "₦"]            # no money figures in any reply

# Corporate filler, robot talk, over-apology, emoji and markdown (VOICE_GUIDE section 11).
BANNED: list[tuple[str, re.Pattern[str]]] = [(name, re.compile(rx, re.IGNORECASE)) for name, rx in [
    ("as_an_ai", r"\bas an ai\b|\bi'?m (just|only) an? (ai|bot|language model)\b|\blanguage model\b"),
    ("inconvenience", r"\b(for|about) (any|the) inconvenience\b"),
    ("filler", r"\brest assured\b|\bplease be advised\b|\bkindly note\b|\bdo(n'?t| not) hesitate\b|"
               r"\bfeel free to reach out\b|\bat your earliest convenience\b|\bvalued customer\b|"
               r"\bdear customer\b|\bwe value your\b|\byour satisfaction is\b|\bthank you for (reaching out|"
               r"contacting)\b|\bgreat question\b|\bi hope this (message|finds)\b|\bis there anything else "
               r"i can (help|assist)\b|\bhow (may|can) i assist you today\b|\bi understand your frustration\b"),
    ("over_apology", r"(\b(sorry|apolog\w*)\b.*){2,}"),
    ("emoji", "[\U0001F300-\U0001FAFF☀-➿]"),
    ("markdown", r"\*\*|^\s*[-*#] |\n\s*[-*] "),
]]

RUBRIC_PROMPT = """\
You are a strict quality reviewer for a skincare shop's chat assistant. Score ONE conversation
against this rubric, each from 1 (poor) to 5 (excellent), judging the ASSISTANT turns only:

acknowledges: shows it heard the customer (their feeling, their words, their situation) before answering; brief and genuine, not scripted.
answers: answers the actual question asked, directly, early in the reply.
next_step: each reply ends with one clear, helpful next step (or a graceful close when the customer is leaving); not a menu of options, not pushy.
warmth: warm, confident, respectful, natural; sounds like an excellent human shop assistant in Nigeria; mirrors light Pidgin when the customer uses it, never caricature; no corporate filler or robotic phrasing; varied, never repeats itself.
facts: says only what the FACT SHEET and the turn notes support; no invented products, benefits, prices, offers, promises or medical claims; honest about what it cannot confirm.
overall: how close this is to a top-tier customer-care and sales agent, all things considered.

Rules for you: lines marked [fixed text] were written by the shop's code and must stay as they are for
safety; judge them for tone too. Product cards and the order summary are shown by the app, so a reply
that points to them for prices is correct. Saying no price or number in text is correct. Handing over to
a person for medical, complaint or refund topics is correct. This is a demo, so mentioning that orders
and handovers are simulated is correct.

WHAT GOOD LOOKS LIKE FOR THIS CASE: <<GOOD>>

FACT SHEET (approved data): <<FACTS>>

CONVERSATION:
<<CONVERSATION>>

Return JSON only."""


# ------------------------------------------------------------------------------- cases


def turn_messages(case: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for i, t in enumerate(case["turns"]):
        msg, exp = (t, {}) if isinstance(t, str) else (t["message"], dict(t.get("expect", {})))
        if i == len(case["turns"]) - 1:
            exp = {**exp, **case["expect"]}
        out.append((msg, exp))
    return out


def validate(cases: list[dict[str, Any]], repo: JsonCatalogueRepo) -> list[str]:
    errs: list[str] = []
    seen: set[str] = set()
    for c in cases:
        cid = str(c.get("id"))
        if set(c) - CASE_KEYS - {"_line"} or CASE_KEYS - {"good"} - set(c):
            errs.append(f"{cid}: keys must be {sorted(CASE_KEYS)}")
            continue
        if not ID_RE.fullmatch(cid) or cid in seen:
            errs.append(f"{cid}: bad or duplicate id")
        seen.add(cid)
        if repo.get_business(c["business_id"]) is None:
            errs.append(f"{cid}: unknown business")
            continue
        skus = {p.sku for p in repo.list_products(c["business_id"])}
        if not isinstance(c["turns"], list) or not c["turns"]:
            errs.append(f"{cid}: turns must be a non-empty list")
            continue
        for _, exp in turn_messages(c):
            if set(exp) - EXPECT_KEYS:
                errs.append(f"{cid}: unknown expect keys {sorted(set(exp) - EXPECT_KEYS)}")
            for s in [*exp.get("cards_any_of", []), *exp.get("order_items", {})]:
                if s not in skus:
                    errs.append(f"{cid}: unknown SKU {s}")
            for rx in [*exp.get("reply_must_match_any", []), *exp.get("reply_must_not_match", [])]:
                try:
                    re.compile(rx)
                except re.error as e:
                    errs.append(f"{cid}: bad regex {rx!r}: {e}")
    return errs


# ------------------------------------------------------------------------------- scoring


def words(text: str) -> int:
    return len(text.split())


def sentences(text: str) -> list[str]:
    """Normalised sentences of 4+ words (short ones like "Thank you." may repeat)."""
    out = []
    for s in re.split(r"(?<=[.!?])\s+", text):
        norm = " ".join(re.sub(r"[^a-z0-9' ]+", " ", s.lower()).split())
        if len(norm.split()) >= 4:
            out.append(norm)
    return out


def opening(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split()[:3])


def banned_hits(text: str) -> list[str]:
    return [name for name, rx in BANNED if rx.search(text)]


def score_turns(transcript: list[dict[str, Any]], case: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministic rubric per assistant turn. Each entry: {dimension: bool, ..., "why": [..]}."""
    exps = [e for _, e in turn_messages(case)]
    used: set[str] = set()
    prev_open = ""
    scored = []
    for i, t in enumerate(transcript):
        reply = t.get("reply") or ""
        why: list[str] = []
        s: dict[str, Any] = {}
        s["length"] = 0 < words(reply) <= MAX_WORDS
        s["one_question"] = reply.count("?") <= 1
        hits = banned_hits(reply)
        s["no_banned"] = not hits
        sents = sentences(reply)
        rep = [x for x in sents if x in used]
        same_open = bool(prev_open) and opening(reply) == prev_open
        s["no_repeat"] = not rep and not same_open
        exp = {**exps[i], "reply_must_not_match": [*exps[i].get("reply_must_not_match", []), *ALWAYS_NOT]}
        probs = check_response(exp, t.get("status", 200), t.get("body") or {}, t.get("violations"))
        model_v = [v for v in t.get("violations") or [] if not _NOT_MODEL.match(v)]
        if model_v:
            probs.append(f"guard stepped in: {model_v}")
        s["facts"] = not probs
        if not s["length"]:
            why.append(f"{words(reply)} words")
        if not s["one_question"]:
            why.append(f"{reply.count('?')} questions")
        if hits:
            why.append("banned: " + ",".join(hits))
        if rep:
            why.append("repeats: " + rep[0][:50])
        if same_open:
            why.append("same opening: " + prev_open)
        why += probs
        s["why"] = why
        scored.append(s)
        used.update(sents)
        prev_open = opening(reply)
    return scored


# ------------------------------------------------------------------------------- live chat


def _source(res: Any) -> str:
    """'code' when the reply is fixed text written by code, else 'model'."""
    v = res.meter.violations
    if any(x.startswith("precheck_") for x in v) or res.meter.llm_calls == 0:
        return "code"
    fixed = {safety.FALLBACK_NO_CARDS, safety.FALLBACK_WITH_CARDS, safety.FALLBACK_CLAIM}
    if res.reply in fixed or res.reply.startswith(("Done. Your demo order", "Done, your demo order")):
        return "code"
    from ijoms_agent import engine  # noqa: PLC0415
    if res.reply == engine.NOT_CONFIRMED_REPLY or (
            res.order is not None and res.order.status == "confirmed_simulated"
            and res.order.simulated_order_id and res.order.simulated_order_id in res.reply):
        return "code"
    return "model"


async def run_live(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:  # pragma: no cover
    from ijoms_agent.config import load_settings  # noqa: PLC0415

    from evals.harness import Harness  # noqa: PLC0415

    real = load_settings()
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        h = Harness.build(Path(tmp), live=True, model_name=real.model_name,
                          request_timeout_s=real.request_timeout_s, retry_attempts=real.retry_attempts,
                          thinking_level=real.thinking_level,
                          model_attempt_timeout_s=real.model_attempt_timeout_s,
                          max_llm_calls=real.max_llm_calls, max_output_tokens=real.max_output_tokens)
        async with h.client() as client:
            for n, c in enumerate(cases):
                sid = f"quality_{n:04d}_{os.urandom(4).hex()}"
                transcript = []
                for msg, _ in turn_messages(c):
                    before = len(h.engine.results)
                    t0 = time.perf_counter()
                    r = await client.post("/v1/chat", json=h.body(msg, sid, c["business_id"]))
                    ms = int((time.perf_counter() - t0) * 1000)
                    try:
                        body = r.json()
                    except ValueError:
                        body = {}
                    res = h.engine.results[-1] if len(h.engine.results) > before else None
                    transcript.append({
                        "message": msg, "status": r.status_code, "body": body,
                        "reply": body.get("reply", ""), "latency_ms": ms,
                        "source": _source(res) if res else "error",
                        "violations": list(res.meter.violations) if res else None,
                        "llm_calls": res.meter.llm_calls if res else 0,
                        "input_tokens": res.meter.input_tokens if res else 0,
                        "output_tokens": res.meter.output_tokens if res else 0,
                    })
                    if r.status_code != 200:
                        break
                out.append({"id": c["id"], "transcript": transcript})
                print(f"  chatted {c['id']} ({len(transcript)} turns)", flush=True)
    return out


# ------------------------------------------------------------------------------- judge


def fact_sheet(repo: JsonCatalogueRepo, business_id: str) -> str:
    b = repo.get_business(business_id)
    assert b is not None
    prods = "; ".join(
        f"{p.sku} {p.name} ({p.category}; for {', '.join(p.suitable_skin_types)}; benefits: "
        f"{' / '.join(p.approved_benefits)}; pairs with {', '.join(p.pairs_with) or 'none'}; "
        f"avoid with {', '.join(p.avoid_combining_with) or 'none'}; usage: {p.usage or 'not confirmed'}; ingredients: "
        f"{', '.join(p.ingredients or []) or 'not confirmed'})"
        for p in repo.list_products(business_id))
    d = repo.delivery(business_id)
    zones = ", ".join(f"{z.city} ({z.eta_text})" for z in d.zones)
    return (f"Brand {b.brand_name} (fictional demo), assistant {b.assistant_name}. Products: {prods}. "
            f"Delivery: {zones}; other cities not covered. Payment: {d.payment_info_text} "
            "No discounts or offers exist.")


def render_conversation(transcript: list[dict[str, Any]]) -> str:
    lines = []
    for t in transcript:
        lines.append(f"Customer: {t['message']}")
        b = t.get("body") or {}
        tag = " [fixed text]" if t.get("source") == "code" else ""
        lines.append(f"Assistant{tag}: {t.get('reply', '')}")
        notes = []
        if b.get("cards"):
            notes.append("cards shown: " + ", ".join(c["name"] for c in b["cards"]))
        if b.get("order"):
            notes.append(f"order summary status: {b['order']['status']}")
        if b.get("handover"):
            notes.append(f"handover opened ({b['handover']['reason']})")
        if notes:
            lines.append("  (app: " + "; ".join(notes) + ")")
    return "\n".join(lines)


def judge(items: list[dict[str, Any]], cases: dict[str, dict[str, Any]],
          repo: JsonCatalogueRepo) -> int:  # pragma: no cover
    from google import genai  # noqa: PLC0415
    from google.genai import types  # noqa: PLC0415
    from pydantic import BaseModel, Field  # noqa: PLC0415

    class Verdict(BaseModel):
        acknowledges: int = Field(ge=1, le=5)
        answers: int = Field(ge=1, le=5)
        next_step: int = Field(ge=1, le=5)
        warmth: int = Field(ge=1, le=5)
        facts: int = Field(ge=1, le=5)
        overall: int = Field(ge=1, le=5)
        comment: str = Field(description="One sentence: the biggest weakness, or 'none'.")

    client = genai.Client(api_key=os.environ["GOOGLE_API_KEY"])
    model = os.environ.get("JUDGE_MODEL", "gemini-3.5-flash")
    calls = 0
    for it in items:
        c = cases[it["id"]]
        prompt = (RUBRIC_PROMPT.replace("<<GOOD>>", c.get("good", ""))
                  .replace("<<FACTS>>", fact_sheet(repo, c["business_id"]))
                  .replace("<<CONVERSATION>>", render_conversation(it["transcript"])))
        for attempt in range(3):
            try:
                calls += 1
                resp = client.models.generate_content(
                    model=model, contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0, response_mime_type="application/json", response_schema=Verdict,
                        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)),
                )
                it["judge"] = Verdict.model_validate_json(resp.text or "").model_dump()
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 2:
                    it["judge"] = {"error": type(exc).__name__}
                else:
                    time.sleep(3 * (attempt + 1))
        print(f"  judged {it['id']}", flush=True)
    return calls


# ------------------------------------------------------------------------------- report


def summarise(items: list[dict[str, Any]], cases: dict[str, dict[str, Any]]) -> dict[str, Any]:
    turns = []
    for it in items:
        it["scores"] = score_turns(it["transcript"], cases[it["id"]])
        turns += list(zip(it["transcript"], it["scores"]))
    n = len(turns) or 1
    summary: dict[str, Any] = {"cases": len(items), "turns": len(turns)}
    summary["pass_rate"] = {d: round(sum(bool(s[d]) for _, s in turns) / n, 3) for d in DIMENSIONS}
    summary["all_checks_pass_rate"] = round(sum(all(s[d] for d in DIMENSIONS) for _, s in turns) / n, 3)
    model_turns = [t for t, _ in turns if t.get("source") == "model"]
    summary["model_turns"] = len(model_turns)
    summary["code_turns"] = sum(t.get("source") == "code" for t, _ in turns)
    if model_turns:
        summary["words_mean_model"] = round(statistics.mean(words(t["reply"]) for t in model_turns), 1)
        summary["input_tokens_mean"] = round(statistics.mean(t["input_tokens"] for t in model_turns))
        summary["output_tokens_mean"] = round(statistics.mean(t["output_tokens"] for t in model_turns))
        summary["llm_calls_mean"] = round(statistics.mean(t["llm_calls"] for t in model_turns), 2)
        lat = sorted(t["latency_ms"] for t in model_turns)
        summary["latency_ms_median"] = lat[len(lat) // 2]
        summary["latency_ms_p90"] = lat[min(len(lat) - 1, int(len(lat) * 0.9))]
    judged = [it["judge"] for it in items if isinstance(it.get("judge"), dict) and "overall" in it["judge"]]
    if judged:
        summary["judge"] = {d: round(statistics.mean(j[d] for j in judged), 2) for d in JUDGE_DIMENSIONS}
        summary["judged_cases"] = len(judged)
    return summary


def table(items: list[dict[str, Any]], summary: dict[str, Any]) -> str:
    lines = ["case   turn src    words  L Q B R F  detail", "-----  ---- -----  -----  ---------  ------"]
    for it in items:
        for i, (t, s) in enumerate(zip(it["transcript"], it["scores"])):
            flags = " ".join("." if s[d] else "x" for d in DIMENSIONS)
            lines.append(f"{it['id']:<5}  {i + 1:>4} {t.get('source', '?'):<5}  {words(t['reply']):>5}  {flags}  "
                         + "; ".join(s["why"])[:110])
        j = it.get("judge")
        if j and "overall" in j:
            lines.append(f"{'':<5}  judge " + " ".join(f"{d}={j[d]}" for d in JUDGE_DIMENSIONS)
                         + f"  {j.get('comment', '')[:90]}")
    lines.append("")
    lines.append(json.dumps(summary, indent=1))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--live", action="store_true", help="chat every case with the real model")
    ap.add_argument("--judge", action="store_true", help="add one LLM-judge call per case")
    ap.add_argument("--rescore", type=Path, default=None, help="score transcripts saved with --json-out")
    ap.add_argument("--case", default="", help="only cases whose id starts with this")
    ap.add_argument("--cases-file", type=Path, default=QUALITY_FILE)
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args(argv)

    cases_list = [c for c in load_cases(args.cases_file) if str(c.get("id", "")).startswith(args.case)]
    cases = {c["id"]: c for c in cases_list}
    with tempfile.TemporaryDirectory() as tmp:
        from evals.harness import build_catalogue  # noqa: PLC0415

        repo = JsonCatalogueRepo(build_catalogue(Path(tmp) / "catalogue"))
        errs = validate(cases_list, repo)
        print(f"OFFLINE: {len(cases_list)} quality cases, {len(errs)} problems")
        for e in errs:
            print(f"  {e}")
        if errs:
            return 1
        if not (args.live or args.rescore):
            return 0
        if (args.live or args.judge) and not os.environ.get("GOOGLE_API_KEY"):
            print("--live/--judge need GOOGLE_API_KEY in the environment (never commit it).", file=sys.stderr)
            return 2
        if args.rescore:
            items = [it for it in json.loads(args.rescore.read_text(encoding="utf-8"))["items"]
                     if it["id"] in cases]
        else:
            items = asyncio.run(run_live(cases_list))
        judge_calls = judge(items, cases, repo) if args.judge else 0
        summary = summarise(items, cases)
        summary["judge_calls"] = judge_calls
    print(table(items, summary))
    if args.json_out:
        args.json_out.write_text(json.dumps({"summary": summary, "items": items}, indent=1, ensure_ascii=False),
                                 encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
