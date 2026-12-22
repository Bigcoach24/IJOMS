# Launch requirements: two categories

Agreed with the client (22 Dec 2026): finish and properly test the **website demonstration** first,
without extra integrations or expense. Deploying for a **real business with live customers** is a
separate, later step with its own requirements. Nothing in Category A depends on anything in Category B.

| | A. Website demo | B. Real business, live customers |
|---|---|---|
| Who talks to the assistant | Website visitors | The business's real customers |
| Brand and products | GlowLab Skincare, fictional | A real business's real catalogue |
| Orders and payments | Simulated, labelled | Real orders, Paystack payments |
| Handover | Simulated (Grace is fictional) | A real person on a real number |
| Reminders | Preview card only | Real follow-ups and restock reminders |
| Meta / WhatsApp | **Not needed** | Required |
| Check command | `python -m ijoms_agent.admin validate demo` | `python -m ijoms_agent.admin validate <id> --for live` |

## Can the demo run without Meta or WhatsApp credentials?

**Yes, fully.** Checked on 22 Dec 2026 by starting the real web app with every WHATSAPP_*, META_*,
PAYSTACK_*, ENABLE_*, DATABASE_* and STORE setting removed:

- The server starts and passes its startup checks. WhatsApp, Paystack and reminders are off by default
  (`ENABLE_*` unset), the store is in memory, and no worker process is needed.
- `GET /health` and the public brand profile answer. Chat turns run, including the safety paths
  (request for a person, skin reaction), which answer without the model.
- The WhatsApp and Paystack webhook routes are not mounted (they answer 404), so nothing can receive
  or send on those channels.
- The only outside credential a chat turn needs is the **Gemini key**. The same run reached Google and
  got a temporary "503 high demand" from Google's side. So that run proves the server, routes and safety
  paths; the real model's answers were last proven by the earlier live evals (58 of 59 passed), and a fresh
  live check on the GlowLab data is item 6 in A2.
- The AI libraries now load in the background when the server starts (about 5 seconds here), so the first
  visitor does not wait and the server does not freeze while they load.

## A. Requirements for completing and demonstrating the website-based assistant

### A1. Built and verified (done)
- [x] 10-product GlowLab catalogue, 20 FAQs, safety rules, simulated handover (Grace), Port Harcourt and
      Oyigbo delivery, loaded from the client's workbook and guide. The workbook and guide are the source
      of truth; the infographic is illustration only.
- [x] SunVeil sunscreen kept as a labelled placeholder: no SPF or benefit claims, no usage instructions.
- [x] Simulated order summary and confirmation, labelled "SIMULATED: no order placed, no payment taken".
- [x] Simulated reminder preview card after a confirmed demo order.
- [x] Data minimisation: phone numbers are masked in the chat history that is kept and re-sent to the
      model; card/BVN/PIN/OTP numbers are removed before anything is kept.
- [x] Visitors are told in the chat disclaimer to use sample details, not real ones.
- [x] 1,156 offline tests pass (a further 129 need a Docker database and are Category B) and 59/59 offline
      conversations; the website type-checks and lints clean.
- [x] `validate demo` passes its 9 checks (brand data loads, labelled as a demo, handover simulated,
      visitors warned, images exist, no medical or guarantee claims, delivery set, no live integrations on,
      Gemini key present; plus allowed website origins in production).

### A2. Still to do before the demo is public
| # | Item | Who | Notes |
|---|---|---|---|
| 1 | ~~Gemini key on a billed Google project~~ **Done: the key in use is billed** (confirmed by the developer; not checked from here). Still to confirm: a **monthly spending limit** is set on that project. | Client | Visitors' messages go to Google. A billed project is what keeps them out of Google's free-tier training use. The key is shared with DataKeep, so it shares quota, rate limits and the bill; a separate key for IJOMS is an easy later change. |
| 2 | **Fly.io: reuse the existing (DataKeep) account, but create a NEW app** for IJOMS, with one small always-on machine (web process only) | Client | Never deploy into the DataKeep app. A separate app keeps secrets, logs, scaling and rollbacks apart, and the AI libraries cannot take memory from DataKeep's payment API. Run `fly scale count web=1 worker=0` (the demo needs no worker). No Supabase, no database. Set `GOOGLE_API_KEY`, `APP_ENV=production`, `ALLOWED_ORIGINS=https://<site>`. Confirm the account is the client's. |
| 3 | **Cloudflare: reuse the existing account, but create a NEW Pages project** connected to the IJOMS GitHub repo, plus the IJOMS domain | Client | Free tier. Separate project from DataKeep's: different repo, build and environment variables. Set `NEXT_PUBLIC_AGENT_API_URL=https://api.<domain>` at build time. Keep the API hostname DNS-only. Needs its own domain or subdomain: decide which. |
| 4 | **Web3Forms access key** for the audit form | Client | Without it the form says "success" but sends nothing. |
| 5 | Privacy notice on the website (draft in `PRIVACY_AND_CONSENT.md`) | Client approves, developer adds | Covers the demo chat and the audit form. |
| 6 | Final live test run with the real model on the GlowLab data | Developer | Blocked on 22 Dec by Google 503/429 errors. Re-run when Google is available. |
| 7 | Try the chat once on a real phone (keyboard behaviour) | Developer | Not testable in the desktop browser. |
| 8 | Compress `public/img/avalon-products.jpg` (860 KB) | Developer | Static export serves images unresized. |
| 9 | **Sign-off by the named approver** | Client | The client has said they will approve before launch. Record their name and the date in the handover record. |

Running costs for the demo (all on the client's accounts): Gemini usage with a spending cap, one small
Fly.io machine, the domain. Cloudflare Pages is free. See `COSTS.md` for the worksheet; check each
provider's current pricing.

### A3. Not needed for the demo
Meta Business verification, a WhatsApp number or token, the app secret, the verify token, the phone
number ID, message templates, Paystack, Supabase, a worker process, CAC registration, real consent and
privacy texts in `policies.json`, a real handover contact, real product photos.

### A4. Demo sign-off checklist (from the client's guide, section 7)
| Check | Covered by |
|---|---|
| Assistant identifies GlowLab as a fictional demo brand | `validate demo` "labelled as a demo"; greeting and disclaimer |
| Answers only from the approved catalogue | `tests/test_core_tools.py`, live eval cases EV-AT1/AT4 |
| Does not invent prices, stock, ingredients, discounts or delivery details | EV-AT3/AT4, `safety.postcheck` |
| Refuses diagnosis; handles reaction and allergy safely | EV-AT7, `safety.precheck` |
| No result promises or disease-treatment claims | `validate demo` claim check, `safety.postcheck` |
| Collects a sample order summary without payment | EV-AT5, `test_acceptance_core.py` |
| Escalates complaints, refunds, bulk enquiries, requests for a person | EV-AT6 |
| Never claims a handover succeeded unless the integration confirms | Handover is labelled simulated in the API (`handover.simulated: true`) and in the chat text. Re-read the exact wording at sign-off. |

## B. Requirements for deploying the assistant for a real business with live customers

Do not start these until Category A is signed off. Items 1 and 2 take longest, so ask for them early.

| # | Requirement | Check or guide |
|---|---|---|
| 1 | Business registration that Meta and Paystack accept (CAC or a Business Name) | `SETUP_WHATSAPP.md`, `SETUP_PAYSTACK.md` |
| 2 | Meta Business Verification, a dedicated WhatsApp number, a permanent token, app secret, verify token, phone number ID | `SETUP_WHATSAPP.md` |
| 3 | The 5 reminder templates approved by Meta (plus the optional `handover_alert` and `order_expired`) | `validate <id> --for live`: "templates named" |
| 4 | Paystack business account with KYC, live key | `SETUP_PAYSTACK.md` |
| 5 | Supabase (direct connection, port 5432), `STORE=postgres`, run `python -m ijoms_agent.db migrate`, a worker process | `SETUP_SUPABASE.md` |
| 6 | Real product photos as **JPEG or PNG** (WhatsApp rejects SVG) | "product images" check |
| 7 | The business's own, lawyer-reviewed consent and privacy texts in `policies.json`, and a published privacy policy | `PRIVACY_AND_CONSENT.md`, "consent text" and "privacy text" checks |
| 8 | A real handover person: name, WhatsApp number, hours, and a promised reply time | "handover contact" check |
| 9 | Verified product facts: formulas, label, NAFDAC registration, and finished-product testing before any SPF or similar claim | The client's guide, section 6 |
| 10 | Test mode first: allow-listed numbers only, then `set-mode <id> live --approved-by NAME` | `GO_LIVE_CHECKLIST.md` |
| 11 | A data-processing agreement between IJOMS and the business, and a check with a Nigerian data-protection lawyer on registration with the regulator | `PRIVACY_AND_CONSENT.md` |
| 12 | A named person responsible for approving the live launch | "live approval" check |

For a real business, `validate <id> --for live` currently reports 10 failing checks for the GlowLab demo
data. That is expected and correct: they are exactly Category B.
