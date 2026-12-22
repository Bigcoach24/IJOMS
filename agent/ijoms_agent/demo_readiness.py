"""Readiness checks for the WEBSITE DEMO (a fictional brand, simulated orders, no live channels).

This is the first of two launch categories (see docs/agent/LAUNCH_REQUIREMENTS.md):
  * demo  - complete and demonstrate the website-based assistant. Needs NO Meta, WhatsApp, Paystack
            or database credentials. This module.
  * live  - deploy for a real business with real customers. ``channels_config.validate_business``.

Nothing here reads a secret value; it only reports whether the Gemini key is present.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from . import channels_config as cc
from . import importer, safety
from .catalogue import CatalogueError, JsonCatalogueRepo
from .config import load_settings

PUBLIC = Path(__file__).resolve().parents[2] / "public"
_REAL_DATA_WARNING = re.compile(r"(sample|made-?up|fake|pretend|not your real|don'?t (?:enter|use|share|type)|do not (?:enter|use|share|type))",
                                re.IGNORECASE)


def validate_demo(business_id: str, *, data_dir: Path | str | None = None,
                  environ: Mapping[str, str] | None = None) -> cc.ReadinessReport:
    root = Path(data_dir) if data_dir else load_settings().data_dir
    report = cc.ReadinessReport(business_id=business_id, mode="demo", target="demo")
    add = report.checks.append
    if environ is None:
        load_settings()  # also reads agent/.env into the process environment, as the server does
    env = os.environ if environ is None else environ

    # 1. The brand data loads and is valid (same checks the server makes at startup).
    repo = JsonCatalogueRepo(root)
    try:
        business = repo.get_business(business_id)
        if business is None:
            raise CatalogueError(f"no business {business_id!r} under {root}")
        products = repo.list_products(business_id)
        faqs = repo.faqs(business_id)
        delivery = repo.delivery(business_id)
        policies = repo.policies(business_id)
    except (CatalogueError, KeyError, ValueError) as e:
        add(cc.Check("brand data loads", False, str(e)[:300],
                     "Run: python -m ijoms_agent.importer --check --source <folder> --business-id "
                     f"{business_id} --out {root / business_id}"))
        return report
    add(cc.Check("brand data loads", True,
                 f"{len(products)} products, {len(faqs)} FAQs, {len(delivery.zones)} delivery zone(s)"))

    # 2. Clearly labelled as a demo, with simulated handover.
    labelled = business.placeholder and "demo" in business.disclaimer.lower() \
        and "demo" in business.greeting.lower()
    add(cc.Check("labelled as a demo", labelled,
                 "placeholder flag set; greeting and disclaimer say it is a demo" if labelled else
                 "the brand is not clearly marked as a fictional demo",
                 "" if labelled else "In business.json set placeholder to true and say 'demo' in both the "
                 "greeting and the disclaimer."))
    sim = any(w in business.handover_contact_label.lower() for w in ("sample", "demo", "fictional"))
    add(cc.Check("handover is simulated", sim,
                 f"contact label: {business.handover_contact_label!r}" if sim else
                 "the handover contact does not look like a sample",
                 "" if sim else "Use a label such as 'Grace, Demo Customer Care (sample)' so visitors "
                 "never think a real person was contacted."))

    # 3. Visitors are told not to type real personal details.
    warned = bool(_REAL_DATA_WARNING.search(business.disclaimer))
    add(cc.Check("visitors told not to use real details", warned,
                 "the disclaimer asks for sample details" if warned else
                 "the disclaimer does not warn visitors against real personal details",
                 "" if warned else "Add to 'disclaimer' in business.json: 'Please use sample details, not "
                 "your real name, phone number or address.'"))

    # 4. Product photos exist (demo placeholders are allowed; they must be labelled placeholders).
    missing = [p.sku for p in products if p.image and not (PUBLIC / p.image.lstrip("/")).is_file()]
    add(cc.Check("product images exist", not missing,
                 f"all {len(products)} product images found in public/" if not missing else
                 f"missing image file(s) for {', '.join(missing[:5])}",
                 "" if not missing else "Add the picture to public/products/ or re-run the importer with --images."))

    # 5. No cure / treat / guarantee / bleach / diagnosis claims in product text or FAQs.
    forbidden = importer._claim_regex(policies)
    names = [business.brand_name]
    bad: list[str] = []
    for p in products:
        for t in list(p.approved_benefits) + [p.blurb or ""]:
            plain = safety._strip_names(t, products, names)
            bad += [f"{p.sku}: {w}" for w in importer.claim_problems(plain, forbidden, medical_words=True)]
    for f in faqs:
        plain = safety._strip_names(f.answer, products, names)
        bad += [f"FAQ {f.id}: {w}" for w in
                importer.claim_problems(plain, forbidden, medical_words=False, allow_safe_mentions=True)]
    add(cc.Check("no medical or guarantee claims", not bad,
                 "product benefits, blurbs and FAQ answers are clean" if not bad else "; ".join(bad[:3]),
                 "" if not bad else "Reword as a cosmetic feel or look, then re-run the importer."))

    # 6. Delivery and returns text exist.
    add(cc.Check("delivery zones set", bool(delivery.zones), f"{len(delivery.zones)} zone(s)",
                 "" if delivery.zones else "Add at least one city to delivery.csv."))

    # 7. Nothing live is switched on, and the business is still in demo mode.
    def on(name: str) -> bool:
        return str(env.get(name, "")).strip().lower() in ("1", "true", "yes", "on")

    try:
        mode = cc.load_channels(business_id, root).mode
    except cc.ChannelsConfigError as e:
        mode = f"invalid ({e})"
    live_flags = [n for n in ("ENABLE_WHATSAPP", "ENABLE_PAYSTACK", "ENABLE_REMINDERS") if on(n)]
    ok = mode == "demo" and not live_flags
    add(cc.Check("no live integrations on", ok,
                 "business is in demo mode; WhatsApp, Paystack and reminders are off" if ok else
                 f"mode={mode}; switched on: {', '.join(live_flags) or 'none'}",
                 "" if ok else "For the website demo keep channels.json absent or mode 'demo', and leave "
                 "ENABLE_WHATSAPP / ENABLE_PAYSTACK / ENABLE_REMINDERS unset."))

    # 8. The one thing the demo does need: a Gemini key (its spending cap is set in Google's console).
    has_key = bool(str(env.get("GOOGLE_API_KEY", "")).strip())
    add(cc.Check("Gemini key present", has_key,
                 "GOOGLE_API_KEY is set" if has_key else "GOOGLE_API_KEY is empty: chat answers "
                 "'unavailable'",
                 "" if has_key else "Set the Fly secret GOOGLE_API_KEY. Use a billed Google project "
                 "with a monthly spending limit, because visitors' messages go to Google."))

    # 9. A public deployment must name the website it serves.
    if str(env.get("APP_ENV", "dev")).strip().lower() == "production":
        origins = [o.strip() for o in str(env.get("ALLOWED_ORIGINS", "")).split(",") if o.strip()]
        https = [o for o in origins if o.startswith("https://")]
        add(cc.Check("allowed website origins", bool(https),
                     f"{len(https)} https origin(s)" if https else "no https origin in ALLOWED_ORIGINS",
                     "" if https else "Set ALLOWED_ORIGINS to the website's address, e.g. https://ijomssystems.com"))

    return report
