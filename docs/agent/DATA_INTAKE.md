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
| `forbidden claim word 'cure'` / `'treat'` / `'guarantee'` / `'bleach'` | Reword as a cosmetic feel or look: "helps skin feel smooth". Negations are refused too ("we cannot cure"): write "please see a doctor or pharmacist". |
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
