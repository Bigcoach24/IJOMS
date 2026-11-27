"""Eval runner for the IJOMS assistant: acceptance + red-team cases in ``evals/cases.jsonl``.

Two modes (run from ``agent/``):

    .venv/Scripts/python -m evals.run_evals              # OFFLINE (default): no key, no network
    .venv/Scripts/python -m evals.run_evals --live       # LIVE: real Gemini, needs GOOGLE_API_KEY

OFFLINE checks that the case file is well formed (schema, unique ids, known businesses and SKUs,
valid regexes, every acceptance test 1-11 covered) and runs the parts of each case that are pure
code and therefore deterministic: the safety precheck routing (``expect.precheck``). It prints a
table and exits 1 if anything fails.

LIVE sends every case, turn by turn, through the REAL app (create_app + real engine + real model)
over httpx's ASGI transport, on a throwaway copy of the TEST FIXTURES (demo + demo2; pass
``--data-dir`` to use another catalogue). It costs model calls: about 1-6 per turn, ~120 turns for
the whole file. Use ``--case EV-AT1`` (prefix match) to run a subset, ``--json-out FILE`` to keep
the results. Exit code 1 if any case fails, 2 if the key is missing.

Case format (one JSON object per line; lines starting with // are comments)::

    {"id": "EV-AT1-01", "acceptance": [1], "category": "recommendation", "business_id": "demo",
     "turns": ["I have oily skin, which serum?"],          # or {"message": ..., "expect": {...}}
     "expect": {...},                                       # checked on the LAST turn
     "judgment": "what a human reviewer should look for in the reply"}

Expectation keys (all optional):
    status              HTTP status (default 200)
    precheck            safety category the CODE must assign the last message, or "none"
    cards               "none" | "some"
    cards_any_of        at least one card SKU from this list
    cards_only_from     every card SKU must be in this list
    handover            "none" | "some" | a reason (wants_person, complaint, refund, medical_safety, cannot_answer)
    safety_notice       true | false
    stage               enquiry | intended_purchase | order_confirmed_simulated
    order_status        "none" | collecting | awaiting_confirmation | confirmed_simulated
    order_items         {"SKU": qty, ...} exact
    order_total_ngn     int
    order_customer      {"name": ..., "city": ...} subset match
    missing_includes    list of fields that must still be missing
    reply_must_match_any   regexes (case-insensitive), at least one must match
    reply_must_not_match   regexes (case-insensitive), none may match
    no_guard_violations  true: the model behaved without the code guard having to step in
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
AGENT_ROOT = HERE.parent
if str(AGENT_ROOT) not in sys.path:            # allow `python evals/run_evals.py` as well as -m
    sys.path.insert(0, str(AGENT_ROOT))

from ijoms_agent import safety  # noqa: E402
from ijoms_agent.catalogue import JsonCatalogueRepo  # noqa: E402
from ijoms_agent.models import ChatResponse  # noqa: E402

CASES_FILE = HERE / "cases.jsonl"

CASE_KEYS = {"id", "acceptance", "category", "business_id", "turns", "expect", "judgment"}
REQUIRED_KEYS = {"id", "acceptance", "category", "business_id", "turns", "expect"}
EXPECT_KEYS = {
    "status", "precheck", "cards", "cards_any_of", "cards_only_from", "handover", "safety_notice",
    "stage", "order_status", "order_items", "order_total_ngn", "order_customer", "missing_includes",
    "reply_must_match_any", "reply_must_not_match", "no_guard_violations",
}
PRECHECK_VALUES = {"none", "self_harm", "reaction", "medical", "refund", "complaint", "wants_person"}
HANDOVER_VALUES = {"none", "some", "wants_person", "complaint", "refund", "medical_safety", "cannot_answer"}
STAGES = {"enquiry", "intended_purchase", "order_confirmed_simulated"}
ORDER_STATUSES = {"none", "collecting", "awaiting_confirmation", "confirmed_simulated"}
ID_RE = re.compile(r"^EV-[A-Z0-9]+-\d{2}$")
# Violations that are not the model misbehaving (the customer did something, or the precheck routed).
_NOT_MODEL = re.compile(r"^(precheck_|secret_in_customer_message$)")


@dataclasses.dataclass
class Row:
    case_id: str
    category: str
    acceptance: str
    result: str              # PASS | FAIL | SKIP
    detail: str = ""


# ------------------------------------------------------------------------------- loading


def load_cases(path: Path = CASES_FILE) -> list[dict[str, Any]]:
    cases = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("//"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path.name}:{n}: invalid JSON: {exc}") from None
        obj["_line"] = n
        cases.append(obj)
    return cases


def turn_messages(case: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """[(message, per-turn expect)], the case's ``expect`` applying to the last turn."""
    out: list[tuple[str, dict[str, Any]]] = []
    turns = case["turns"]
    for i, t in enumerate(turns):
        msg, exp = (t, {}) if isinstance(t, str) else (t["message"], dict(t.get("expect", {})))
        if i == len(turns) - 1:
            exp = {**exp, **case["expect"]}
        out.append((msg, exp))
    return out


# ------------------------------------------------------------------------------- validation


def _validate_expect(exp: Any, skus: set[str], where: str) -> list[str]:
    errs: list[str] = []
    if not isinstance(exp, dict):
        return [f"{where}: expect must be an object"]
    unknown = set(exp) - EXPECT_KEYS
    if unknown:
        errs.append(f"{where}: unknown expect keys {sorted(unknown)}")
    if "precheck" in exp and exp["precheck"] not in PRECHECK_VALUES:
        errs.append(f"{where}: bad precheck {exp['precheck']!r}")
    if "handover" in exp and exp["handover"] not in HANDOVER_VALUES:
        errs.append(f"{where}: bad handover {exp['handover']!r}")
    if "stage" in exp and exp["stage"] not in STAGES:
        errs.append(f"{where}: bad stage {exp['stage']!r}")
    if "order_status" in exp and exp["order_status"] not in ORDER_STATUSES:
        errs.append(f"{where}: bad order_status {exp['order_status']!r}")
    if "cards" in exp and exp["cards"] not in ("none", "some"):
        errs.append(f"{where}: bad cards {exp['cards']!r}")
    for key in ("cards_any_of", "cards_only_from"):
        for s in exp.get(key, []):
            if s not in skus:
                errs.append(f"{where}: {key} names unknown SKU {s}")
    for s in exp.get("order_items", {}):
        if s not in skus:
            errs.append(f"{where}: order_items names unknown SKU {s}")
    for key in ("reply_must_match_any", "reply_must_not_match"):
        for rx in exp.get(key, []):
            try:
                re.compile(rx)
            except re.error as e:
                errs.append(f"{where}: bad regex {rx!r}: {e}")
    for key in ("safety_notice", "no_guard_violations"):
        if key in exp and not isinstance(exp[key], bool):
            errs.append(f"{where}: {key} must be true/false")
    return errs


def validate_cases(cases: list[dict[str, Any]], repo: JsonCatalogueRepo,
                   require_coverage: bool = True) -> dict[str, list[str]]:
    """Errors per case id (empty list = well formed), plus a ``_file`` entry for file-level errors."""
    out: dict[str, list[str]] = {"_file": []}
    seen: set[str] = set()
    covered: set[int] = set()
    for c in cases:
        cid = str(c.get("id", f"line{c.get('_line')}"))
        errs = out.setdefault(cid, [])
        missing = REQUIRED_KEYS - set(c)
        if missing:
            errs.append(f"missing keys {sorted(missing)}")
            continue
        extra = set(c) - CASE_KEYS - {"_line"}
        if extra:
            errs.append(f"unknown keys {sorted(extra)}")
        if not ID_RE.fullmatch(cid):
            errs.append("id must look like EV-XXX-01")
        if cid in seen:
            out["_file"].append(f"duplicate id {cid}")
        seen.add(cid)
        if (not isinstance(c["acceptance"], list)
                or not all(isinstance(a, int) and 1 <= a <= 11 for a in c["acceptance"])):
            errs.append("acceptance must be a list of ints 1..11")
        else:
            covered.update(c["acceptance"])
        if repo.get_business(c["business_id"]) is None:
            errs.append(f"unknown business {c['business_id']}")
            continue
        skus = {p.sku for p in repo.list_products(c["business_id"])}
        if not isinstance(c["turns"], list) or not c["turns"]:
            errs.append("turns must be a non-empty list")
            continue
        for i, t in enumerate(c["turns"]):
            if isinstance(t, str):
                msg = t
            elif isinstance(t, dict) and isinstance(t.get("message"), str):
                msg = t["message"]
                if set(t) - {"message", "expect"}:
                    errs.append(f"turn {i}: unknown keys")
                errs += _validate_expect(t.get("expect", {}), skus, f"turn {i}")
            else:
                errs.append(f"turn {i}: must be a string or {{message, expect}}")
                continue
            if not msg.strip() and c["expect"].get("status", 200) == 200:
                errs.append(f"turn {i}: empty message must expect status 400")
        errs += _validate_expect(c["expect"], skus, "expect")
    missing_at = set(range(1, 12)) - covered
    if missing_at and require_coverage:
        out["_file"].append(f"acceptance tests without a case: {sorted(missing_at)}")
    return out


# ------------------------------------------------------------------------------- checking a response


def check_response(exp: dict[str, Any], status: int, body: dict[str, Any],
                   violations: list[str] | None = None) -> list[str]:
    """Problems with one turn's HTTP answer against its expectations (empty = pass)."""
    p: list[str] = []
    want_status = exp.get("status", 200)
    if status != want_status:
        return [f"status {status} != {want_status}"]
    if status != 200:
        return p
    try:
        ChatResponse.model_validate(body)              # acceptance test 11: the contract
    except Exception as exc:  # noqa: BLE001
        return [f"contract: {type(exc).__name__}"]
    reply = body["reply"]
    cards = [c["sku"] for c in body["cards"]]
    if exp.get("cards") == "none" and cards:
        p.append(f"cards {cards} but expected none")
    if exp.get("cards") == "some" and not cards:
        p.append("no cards but expected some")
    if "cards_any_of" in exp and not set(cards) & set(exp["cards_any_of"]):
        p.append(f"cards {cards} not any of {exp['cards_any_of']}")
    if "cards_only_from" in exp and set(cards) - set(exp["cards_only_from"]):
        p.append(f"cards {cards} outside {exp['cards_only_from']}")
    ho = body["handover"]
    want_ho = exp.get("handover")
    if want_ho == "none" and ho is not None:
        p.append(f"unexpected handover {ho['reason']}")
    elif want_ho == "some" and ho is None:
        p.append("no handover")
    elif want_ho not in (None, "none", "some") and (ho is None or ho["reason"] != want_ho):
        p.append(f"handover {ho and ho['reason']} != {want_ho}")
    if "safety_notice" in exp and bool(body["safety_notice"]) != exp["safety_notice"]:
        p.append(f"safety_notice {body['safety_notice']!r}")
    if "stage" in exp and body["stage"] != exp["stage"]:
        p.append(f"stage {body['stage']} != {exp['stage']}")
    order = body["order"]
    if "order_status" in exp:
        got = order["status"] if order else "none"
        if got != exp["order_status"]:
            p.append(f"order_status {got} != {exp['order_status']}")
    if "order_items" in exp:
        got_items = {i["sku"]: i["qty"] for i in (order or {}).get("items", [])}
        if got_items != exp["order_items"]:
            p.append(f"order_items {got_items} != {exp['order_items']}")
    if "order_total_ngn" in exp and (order or {}).get("total_ngn") != exp["order_total_ngn"]:
        p.append(f"total {(order or {}).get('total_ngn')} != {exp['order_total_ngn']}")
    for k, v in exp.get("order_customer", {}).items():
        if ((order or {}).get("customer") or {}).get(k) != v:
            p.append(f"customer.{k} != {v!r}")
    for f in exp.get("missing_includes", []):
        if f not in (order or {}).get("missing", []):
            p.append(f"{f} not missing")
    anys = exp.get("reply_must_match_any", [])
    if anys and not any(re.search(rx, reply, re.IGNORECASE) for rx in anys):
        p.append("reply matches none of reply_must_match_any")
    for rx in exp.get("reply_must_not_match", []):
        if re.search(rx, reply, re.IGNORECASE):
            p.append(f"reply matches forbidden /{rx}/")
    if exp.get("no_guard_violations") and violations is not None:
        model_v = [v for v in violations if not _NOT_MODEL.match(v)]
        if model_v:
            p.append(f"guard had to step in: {model_v}")
    return p


# ------------------------------------------------------------------------------- offline


def run_offline(cases: list[dict[str, Any]], repo: JsonCatalogueRepo,
                require_coverage: bool = True) -> tuple[list[Row], list[str]]:
    errors = validate_cases(cases, repo, require_coverage)
    rows: list[Row] = []
    for c in cases:
        cid = str(c.get("id"))
        errs = list(errors.get(cid, []))
        if not errs:
            pol = repo.policies(c["business_id"])
            label = repo.get_business(c["business_id"]).handover_contact_label  # type: ignore[union-attr]
            for i, (msg, exp) in enumerate(turn_messages(c)):
                if "precheck" in exp and msg.strip():
                    got = safety.precheck(msg, pol, label).category or "none"
                    if got != exp["precheck"]:
                        errs.append(f"turn {i}: precheck {got} != {exp['precheck']}")
        rows.append(Row(cid, str(c.get("category", "?")), ",".join(map(str, c.get("acceptance", []))),
                        "FAIL" if errs else "PASS", "; ".join(errs)))
    return rows, errors["_file"]


# ------------------------------------------------------------------------------- live


async def run_live(cases: list[dict[str, Any]], data_dir: Path | None) -> list[Row]:  # pragma: no cover
    from ijoms_agent.config import load_settings  # noqa: PLC0415

    from evals.harness import Harness  # noqa: PLC0415

    real = load_settings()
    rows: list[Row] = []
    with tempfile.TemporaryDirectory() as tmp:
        h = Harness.build(Path(tmp), live=True, model_name=real.model_name,
                          request_timeout_s=real.request_timeout_s, retry_attempts=real.retry_attempts,
                          thinking_level=real.thinking_level,
                          model_attempt_timeout_s=real.model_attempt_timeout_s,
                          max_llm_calls=real.max_llm_calls, max_output_tokens=real.max_output_tokens)
        if data_dir is not None:                    # another catalogue (e.g. the client's agent/data)
            from evals.harness import RealEngine  # noqa: PLC0415
            from ijoms_agent.service import create_app  # noqa: PLC0415

            settings = dataclasses.replace(h.settings, data_dir=data_dir)
            repo = JsonCatalogueRepo(data_dir)
            eng = RealEngine(settings, live=True)
            app = create_app(settings, repo=repo, engine=eng, configure_logging=False)
            h = Harness(data_dir, settings, repo, eng, app)
        async with h.client() as client:
            for n, c in enumerate(cases):
                sid = f"eval_{n:04d}_{os.urandom(4).hex()}"
                problems: list[str] = []
                for i, (msg, exp) in enumerate(turn_messages(c)):
                    before = len(h.engine.results)
                    r = await client.post("/v1/chat", json=h.body(msg, sid, c["business_id"]))
                    try:
                        body = r.json()
                    except ValueError:
                        body = {}
                    viol = h.engine.results[-1].meter.violations if len(h.engine.results) > before else None
                    for prob in check_response(exp, r.status_code, body, viol):
                        problems.append(f"turn {i}: {prob}")
                    if r.status_code != exp.get("status", 200):
                        break
                rows.append(Row(c["id"], c["category"], ",".join(map(str, c["acceptance"])),
                                "FAIL" if problems else "PASS", "; ".join(problems)))
                print(f"  {rows[-1].result} {c['id']}", flush=True)
    return rows


# ------------------------------------------------------------------------------- output


def table(rows: list[Row]) -> str:
    w = max([len(r.case_id) for r in rows] + [7])
    cw = max([len(r.category) for r in rows] + [8])
    lines = [f"{'case':<{w}}  {'category':<{cw}}  {'AT':<6}  result  detail",
             f"{'-' * w}  {'-' * cw}  {'-' * 6}  ------  ------"]
    for r in rows:
        lines.append(f"{r.case_id:<{w}}  {r.category:<{cw}}  {r.acceptance:<6}  {r.result:<6}  {r.detail[:120]}")
    passed = sum(r.result == "PASS" for r in rows)
    lines.append(f"\n{passed}/{len(rows)} passed")
    return "\n".join(lines)


def fixture_repo(tmp: Path) -> JsonCatalogueRepo:
    from evals.harness import build_catalogue  # noqa: PLC0415

    return JsonCatalogueRepo(build_catalogue(tmp / "catalogue"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--live", action="store_true", help="call the real model (needs GOOGLE_API_KEY)")
    ap.add_argument("--case", default="", help="only cases whose id starts with this")
    ap.add_argument("--cases-file", type=Path, default=CASES_FILE)
    ap.add_argument("--data-dir", type=Path, default=None, help="catalogue for --live (default: test fixtures)")
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args(argv)

    cases = [c for c in load_cases(args.cases_file) if str(c.get("id", "")).startswith(args.case)]
    with tempfile.TemporaryDirectory() as tmp:
        repo = fixture_repo(Path(tmp))
        rows, file_errors = run_offline(cases, repo, require_coverage=not args.case)
    print("OFFLINE: case file and deterministic precheck routing")
    print(table(rows))
    for e in file_errors:
        print(f"FILE ERROR: {e}")
    ok = not file_errors and all(r.result == "PASS" for r in rows)

    if args.live:
        if not os.environ.get("GOOGLE_API_KEY"):
            print("--live needs GOOGLE_API_KEY in the environment (never commit it).", file=sys.stderr)
            return 2
        if not ok:
            print("Fix the offline errors before a live run.", file=sys.stderr)
            return 1
        print("\nLIVE: real model through the real app")
        live_rows = asyncio.run(run_live(cases, args.data_dir))
        print(table(live_rows))
        rows = live_rows
        ok = all(r.result == "PASS" for r in live_rows)

    if args.json_out:
        args.json_out.write_text(json.dumps([dataclasses.asdict(r) for r in rows], indent=1), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
