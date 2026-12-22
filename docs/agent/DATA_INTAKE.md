# Client data intake

How to get the client's fictional brand into `agent/data/businesses/<id>/` safely. The importer
checks everything first and writes nothing if any check fails.

## 1. What to send the client

Send the whole `agent/templates/` folder. `README.md` in it explains every column in plain English.

| File | What the client fills in |
|---|---|
| `products.csv` | One row per product (8-10). List cells use `;` between items. |
| `faqs.csv` | 15-20 approved questions and answers. |
| `delivery.csv` | One row per city: fee in whole naira and delivery time. |
| `delivery_info.json` | Not-covered text, pickup, payment and returns wording. |
| `business.json` | Brand name, assistant name, tone, greeting, disclaimer, contact label, quick replies. |
| `policies.json` | Forbidden claims, medical referral text, handover triggers, reaction script. |

Ask also for one photo per product (jpg, png, webp or svg), named after the SKU or named in the
`image` column. Tell them to save sheets as **CSV UTF-8 (comma delimited)**.

## 2. Run the import

From the repo root, with the backend venv:

```
cd agent
.venv/Scripts/python -m ijoms_agent.importer --source <client folder> --business-id demo \
    --out data/businesses/demo --images <photo folder> --check
```

`--check` validates only. When it prints `OK`, run the same command without `--check`. The demo
folder already exists, so replacing it needs `--force` (it replaces the five JSON files; nothing
else in the folder is touched). Keeping the id `demo` avoids a change to `BUSINESS_ID` in
`src/lib/agentApi.ts` (see DEPLOY.md, "Swap the placeholder brand").

Options: `--images` copies each photo to `public/products/<SKU>.<ext>` and sets `image` to
`/products/<SKU>.<ext>`; an existing different photo for that SKU needs `--force`. `--public` points
at another website `public/` folder (tests use it).

Then: run `python -m pytest` (`test_sample_data.py` re-checks the real data and the images), chat
locally, rebuild the website if photos changed, and deploy as in DEPLOY.md.

To turn an existing business back into templates (to send the client their current data):

```
.venv/Scripts/python -c "from pathlib import Path; from ijoms_agent.importer import export_business; export_business(Path('data/businesses'), 'demo', Path('export'))"
```

## 3. Reading and fixing the errors

Problems are numbered. Row numbers count the header as row 1, exactly as Excel shows them.

| Message | Fix |
|---|---|
| `price_ngn is empty` | Ask for the price. Write `unknown` only if the client truly has none (the assistant then says it cannot confirm). |
| `price_ngn: ... not a whole number` | Whole naira only: `6500`. `₦6,500` is accepted; kobo is not. |
| `bad SKU` | Capitals, digits, `-`, `_`, 2-40 characters. Fix every `pairs_with` that uses it too. |
| `duplicate SKU: already used on row N` | Each product needs its own SKU. |
| `pairs_with names SKU 'X', which is not in products.csv` | A typo, or a product that is not in the sheet. |
| `forbidden claim word 'cure'` / `'treat'` / `'guarantee'` / `'bleach'` | Reword as a cosmetic feel or look: "helps skin feel smooth". In a FAQ answer, a denial ("we cannot diagnose", "no result is guaranteed") or a referral ("ask a doctor about a diagnosed condition") is accepted; in product benefits and blurbs these words are always refused. |
| `diagnosis language` | Answers must never tell a customer what condition they have. |
| `medical word 'acne'` (benefits and blurbs only) | Products may not promise anything about conditions. |
| `missing image` | Add `<SKU>.jpg` (or png, webp, svg) to the photo folder, or name the file in the `image` column. |
| `unknown column(s)` / `missing required column(s)` | The header row was edited. Copy it from the template. |
| `columns are separated by ';'` | Excel used the wrong separator. Save as "CSV UTF-8 (comma delimited)". |
| `has N cells but the header has M columns` | A comma inside a cell broke the row; re-save from Excel, which quotes it. |
| `already exists ... Use --force` | Intended replacement: add `--force`. Otherwise pick another `--out`. |
| `the folder name must be the business id` | `--out` must end in `/<business-id>`. |

Warnings (not errors): a file not saved as UTF-8 (check the naira sign and accents), a product with
no image, or `business_id` in a JSON file differing from `--business-id` (the flag wins).

## Limits

- The claim check is word-based, like the live reply check. It cannot judge meaning: a harmless
  sentence using a forbidden word is refused, and an unsafe claim worded without those words passes.
  Read the benefits and answers yourself before going live.
- An empty `ingredients` cell means "unknown" (null), never an empty list.
- `usage`, questions, greeting and policy texts are validated for shape but not claim-checked.

## Onboarding a vendor end to end (admin CLI)

`python -m ijoms_agent.admin` (run from `agent/` with the venv) takes a vendor from filled-in templates
to live. The provider steps behind it are in the setup guides: [SETUP_SUPABASE.md](SETUP_SUPABASE.md)
(database), [SETUP_WHATSAPP.md](SETUP_WHATSAPP.md) (Meta, number, templates, `channels.json` fields),
[SETUP_PAYSTACK.md](SETUP_PAYSTACK.md) (keys, webhook, subaccounts); the whole ordered path with checks
and rollback is [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md). Every command accepts `--data-dir` (default: the `DATA_DIR` setting). Modes are the safety
switch from ARCHITECTURE_PHASE2_3.md section 2: `demo` (website only, simulated), `test` (Meta test
number, allow-listed testers, Paystack `sk_test_` key) and `live` (real customers and money).

1. **Import the catalogue and create the channel file.**
   `admin add-business --source <client folder> --business-id glow-ng [--images <photos>] [--check]`
   runs the importer above (same checks, same error list) and then writes
   `data/businesses/glow-ng/channels.json` in `demo` mode with every field empty. Re-importing with
   `--force` keeps an existing `channels.json`.
2. **Fill in `channels.json`.** Copy values from `agent/templates/channels.json` (an example in test
   mode): Meta `phone_number_id` and `waba_id`, the approved template names for all five kinds,
   tester numbers in `test_recipients`, the handover contact, Paystack callback URL and, optionally,
   `limits` (`daily_ai_call_cap`, `rate_limit_per_min`; omitted = the global defaults
   `DAILY_AI_CALL_CAP` and `BUSINESS_RATE_LIMIT_PER_MIN`, default 60). No secrets go in this file.
3. **Set the secrets** as Fly secrets (never in files). The id is written in capitals with `-` as
   `_`: `WHATSAPP_TOKEN__GLOW_NG`, `PAYSTACK_SECRET__GLOW_NG` (or the shared `PAYSTACK_SECRET` when
   `paystack.subaccount` is set), plus the shared `WHATSAPP_APP_SECRET` and `WHATSAPP_VERIFY_TOKEN`.
   Validate where those secrets are visible (for example `fly ssh console`), or the secret checks fail.
4. **Check readiness.** `admin validate glow-ng [--for test|live]` prints every check as PASS/FAIL
   with a plain-English fix; exit code 0 means ready. Checks: channels.json valid, Paystack key kind
   (`sk_test_` for test, `sk_live_` for live; skipped when Paystack is disabled), WhatsApp token, app
   secret and verify token set, `phone_number_id` set and not used by another business, secret names
   not shared with another id, all five templates named, handover contact set; for test: at least
   one `test_recipients` number; for live: `consent_text` and `privacy_text` in `policies.json` and
   the live approval. The demo data and `agent/templates/policies.json` ship placeholder wording that
   starts with `[PLACEHOLDER]`; the live check fails until the business's own approved text replaces it.
5. **Go to test.** `admin set-mode glow-ng test`. Refused if the Paystack key is a live key; other
   failing checks are printed as a warning. `set-mode` rewrites `channels.json`, which is baked into the
   image: commit the file and `fly deploy` so every machine gets it.
6. **Go live.** `admin set-mode glow-ng live --approved-by "Full Name"`. Refused unless every live
   check passes; records the approver and the UTC time in `channels.json`. Because it needs the live
   secrets (only on Fly) and its file change must end up in git, follow the exact order in
   GO_LIVE_CHECKLIST.md step 14, then commit and deploy.
   At startup a business in live with an `sk_test_` key, or in test with an `sk_live_` key, or in
   live without every check passing, is refused. Setting any other mode clears the approval.
7. **Operate.** `admin list` (id, brand, mode, readiness),
   `admin export-orders glow-ng --since 2026-11-01 [--out orders.csv]` (CSV for the vendor),
   `admin optout glow-ng 08031234567` (stop reminders and marketing) and
   `admin delete-customer glow-ng 08031234567 --yes` (removes personal data, keeps anonymised order
   totals; without `--yes` it only explains) and `admin payments-status glow-ng [--since YYYY-MM-DD]`
   (pending, paid and expired counts and naira totals). These four need the database (`STORE=postgres`
   and `DATABASE_URL`, so run them on Fly); phone numbers are printed masked and never logged.
