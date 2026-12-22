# Brand data templates

Fill in these files and send them back with one photo per product. The two example rows in each
sheet come from our fictional demo brand: replace them with your own.

Open the `.csv` files in Excel or Google Sheets. When you save, choose **CSV UTF-8 (comma
delimited)**. Keep the first row (the column names) exactly as it is. Where a cell holds a list,
separate the items with a semicolon `;` (for example `Water; Glycerin; Aloe`).

Only write things you are allowed to say about your products. The assistant repeats your words to
customers and never invents its own claims. Words such as cure, treat, heal, guarantee, bleach,
whiten, permanent, 100%, diagnose, and medical words such as acne, eczema or scar, are refused.

## products.csv (one row per product, 8-10 products)

| Column | What to write |
|---|---|
| sku | Your product code. Capital letters, digits, `-` or `_`, 2-40 characters, unique. Example `GR-CLEANSE-150`. |
| name | Product name as customers see it. Required. |
| category | One word or short phrase, for example cleanser, toner, serum, sunscreen. Required. |
| size | Pack size, for example `150 ml`. Optional. |
| price_ngn | Price in whole naira, no kobo, for example `6500`. Required. Write `unknown` only if there really is no price yet; the assistant will then say it cannot confirm the price. |
| ingredients | Full ingredient list, separated by `;`. Leave empty if you do not have it; the assistant will say it cannot confirm ingredients. |
| key_actives | The main ingredients you want to highlight, separated by `;`. |
| approved_benefits | Only claims you are allowed to make, separated by `;`. Describe how skin looks or feels, for example `Leaves skin feeling soft`. This is the ONLY place benefit claims come from. |
| suitable_skin_types | For example `all; normal; dry; oily; combination`. |
| avoid_if | Who should not use it, separated by `;`, for example `You are allergic to aloe`. |
| usage | How to use it, in one or two sentences. |
| pairs_with | SKUs of your other products that go well with this one, separated by `;`. Must be SKUs from this sheet. |
| avoid_combining_with | SKUs of your products that should NOT be used together with this one, separated by `;`. |
| reorder_interval_days | Roughly how many days one pack lasts, for example `60`. Optional. |
| image | Leave empty if you name the photo after the SKU (`GR-CLEANSE-150.jpg`). Otherwise write the photo's file name, for example `cleanser.jpg`. |
| in_stock | `yes` or `no`. Empty means yes. |
| blurb | One short line shown on the product card. No medical words. |

## faqs.csv (15-20 questions)

| Column | What to write |
|---|---|
| id | A short unique label, for example `delivery-time`. Leave empty and we will number them. |
| question | The customer's question. |
| answer | Your approved answer. Never claim to cure, treat, prevent or guarantee anything. A denial ("we cannot diagnose a skin condition") or a referral ("please see a doctor") is fine. |
| tags | Topic words separated by `;`, for example `delivery; payment`. |

## delivery.csv (one row per city)

| Column | What to write |
|---|---|
| city | City name, for example `Port Harcourt`. Each city once. |
| fee_ngn | Delivery fee in whole naira, for example `2500`. Write `0` for free delivery. |
| eta_text | How long delivery takes, in words, for example `Same day or next day`. |

## delivery_info.json

Short texts: what to say when a city is not covered, pickup, how payment works, and the returns
policy. Change only the text between the quotes.

## business.json

Brand name, the assistant's name, tone of voice, languages, a short description, the greeting, the
disclaimer shown under the chat, the name of the team a customer is passed to
(`handover_contact_label`), and up to 4 suggested first messages (`quick_replies`). Leave
`"currency": "NGN"`. Keep `"placeholder": true` while the brand is fictional or a sample.

## policies.json (safety and handover rules)

| Field | What to write |
|---|---|
| forbidden_claims | Words and phrases the assistant must never use about your products. Add your own to the list; the built-in ones always apply. |
| medical_referral_text | What the assistant says when someone asks a medical question. |
| handover_triggers | When a person from your team should take over, for example a complaint or a refund. |
| reaction_script | What the assistant says when a customer reports a skin reaction. |
| consent_text | Optional for the website demo. The question asking customers if they want restock reminders on WhatsApp. Needed before going live: replace the `[PLACEHOLDER]` wording with your own. |
| privacy_text | Optional for the website demo. How you use the customer's number and how to stop messages. Needed before going live: replace the `[PLACEHOLDER]` wording with your own. |

## Photos

One photo per product: jpg, png, webp or svg. Name each one after the SKU (`GR-CLEANSE-150.jpg`) or
put its file name in the `image` column.
