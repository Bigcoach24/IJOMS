# Running costs

**No price in this document has been checked against a provider.** Prices change, differ by region
and currency, and some services bill in US dollars. Every number below is either a setting from this
project's code or an ESTIMATE with its assumption written next to it. Before quoting anything to the
client, open each provider's current pricing page and put the real figures into the worksheets.

All accounts are owned and paid by IJOMS.

## Summary

| Service | Phase | Account owner | How it bills | Recurring? |
|---|---|---|---|---|
| Google Gemini API | 1 | IJOMS (Google Cloud project with billing) | Per token, input and output priced separately | Usage-based |
| Fly.io (backend) | 1 | IJOMS organisation | Per machine running time and size, plus outbound data | Monthly, roughly fixed |
| Cloudflare (website, DNS) | 1 | IJOMS | Free plan expected to be enough | Free (check limits) |
| Domain name | 1 | IJOMS (registrar of their choice) | Yearly registration and renewal | Yearly |
| Supabase (database) | 2 | IJOMS | Free tier or monthly plan | Monthly when used |
| Meta WhatsApp Business Platform | 2/3 | IJOMS (Meta Business account) | Per message, by category and country | Usage-based |
| Paystack (payments) | 3 | IJOMS (verified business) | Percentage of each payment plus a flat fee, with a cap on local cards | Per transaction |

---

## 1. Google Gemini (the main variable cost)

### How the code spends tokens

These are facts from the code (`agent/ijoms_agent/`), not estimates:

- A customer message answered by the safety precheck (medical, reaction, pregnancy, self-harm,
  secrets, explicit "talk to a person") uses **0 model calls**.
- Any other message is one "turn". A turn makes **1 or more model calls**: one per model response. If
  the model calls a tool (search the catalogue, update the order) and then answers, that is 2 calls;
  more tools, more calls. The hard limit is `MAX_LLM_CALLS = 6` per turn.
- Each call sends the instructions, the catalogue facts for this business, the order draft, up to
  `HISTORY_TURNS = 12` past messages and the tool results so far. So **input tokens dominate**.
- Output per call is limited by `MAX_OUTPUT_TOKENS = 4096`. Gemini "thinking" models bill thinking
  tokens as output tokens.
- On 429/503 from Google the turn is tried up to `MODEL_ATTEMPTS = 2` times (30 s each, `THINKING_LEVEL=low`); failed attempts may
  still be billed.
- Every `chat_turn` log line records `llm_calls`, `input_tokens` and `output_tokens`. **Use these real
  numbers instead of the estimates below as soon as the service has run for a few days.**

### Worksheet: cost per conversation

```
cost per call        = input_tokens_per_call  x input_price_per_token
                     + output_tokens_per_call x output_price_per_token

cost per turn        = cost per call x model_calls_per_turn
cost per chat        = cost per turn x model_turns_per_chat
cost per month       = cost per chat x chats_per_month
```

Prices are usually quoted per 1 million tokens: price per token = (price per 1M) / 1,000,000.

| Input | ESTIMATE | Assumption |
|---|---|---|
| `input_tokens_per_call` | 3,000 to 6,000 | Instructions plus 9-product catalogue summary plus up to 12 history messages plus tool results. Measured from the size of the demo data and prompt code, not from a live run. Grows with a bigger catalogue. |
| `output_tokens_per_call` | 200 to 1,500 | A short structured reply (~80 words) plus any thinking tokens. Thinking can be most of it. |
| `model_calls_per_turn` | 2 | One tool call plus the answer. Precheck turns are 0. |
| `model_turns_per_chat` | 6 to 10 | A browse-and-order demo chat. |
| `chats_per_month` | your number | Demo traffic is hard to predict: start from the daily cap below. |
| input price per 1M tokens | **check Google's Gemini API pricing page** for `gemini-3.5-flash` | |
| output price per 1M tokens | **check the same page** (output, including thinking) | |

Worked shape (fill in the prices yourself):

```
per call   = 4,500 x P_in + 800 x P_out              (middle of the ESTIMATED ranges)
per turn   = 2 x per call
per chat   = 8 x per turn = 72,000 x P_in + 12,800 x P_out
```

### The daily cap is the cost ceiling

`DAILY_AI_CALL_CAP = 800` model calls per UTC day (setting in `fly.toml`). It counts the real model
calls each turn made, including calls spent on failed turns. One turn can overshoot by at most 6.

```
worst-case model calls per day   = 800 (+6)
worst-case input tokens per day  = 806 x 6,000 = ~4.8 million     (ESTIMATE, upper input assumption)
worst-case output tokens per day = 806 x 4,096 = ~3.3 million     (hard limit, every call maxed out)
worst-case cost per day          = 4.8M x P_in + 3.3M x P_out
worst-case cost per month        = 30 x the above
```

800 calls is roughly 50 to 65 full chats a day at the estimates above (800 / 2 calls / 6-8 turns).
Lower the cap in `fly.toml` if that is more than the demo needs.

**The in-app cap is not enough on its own**: it lives in memory and resets to 0 whenever the machine
restarts or is redeployed. Google's side must also be capped.

### Spending caps to set on Google's side (IJOMS does this)

1. Use a dedicated Google Cloud project for this key, with billing owned by IJOMS.
2. Set a **billing budget with email alerts** (for example at 50%, 90% and 100% of a monthly amount
   IJOMS chooses). Note: a budget on its own only sends alerts; it does not stop spending.
3. Set a **hard limit** if Google offers one for the Gemini API at the time (a project spend limit in
   Google AI Studio, or a requests-per-day quota on the Generative Language API in the Cloud console).
   Check what is available at setup time and record what was set in HANDOVER.md.
4. Restrict the API key to the Generative Language API only.

---

## 2. Fly.io (backend)

What is configured (`agent/fly.toml`): two process groups from one image, **one** always-on `web`
machine and **one** `worker` machine, each `shared-cpu-1x` with `512mb` memory, region `lhr` (London),
`min_machines_running = 1`, `auto_stop_machines = "off"`. The worker idles while `STORE=memory` but
still runs (and is billed) once deployed.

| Item | ESTIMATE / assumption |
|---|---|
| Machines | Two small shared-CPU machines (web + worker) running all month (about 730 hours each). **Check Fly.io's pricing page** for `shared-cpu-1x` 512 MB in `lhr`. |
| Outbound data | Small: JSON replies of a few KB per message. Check the included allowance and per-GB price. |
| Certificates | One custom hostname (`api.<domain>`). Check whether certificates are free on the plan. |
| Volumes, databases | None used. |
| Free allowance | Fly's free or trial allowances have changed over time; **check whether the IJOMS organisation gets any**. |

Cost method: `machine price per hour x 730 x 2 machines + outbound GB x price per GB`. Expect a small
fixed monthly amount. Do not run a second web machine (it adds a machine and, while `STORE=memory`,
breaks chats).

Set a **billing alert** or check the Fly dashboard's billing page monthly.

## 3. Cloudflare (website and DNS)

The site is a Next.js site on Cloudflare (static Pages or Workers via OpenNext: still to be confirmed,
see DEPLOY.md). DNS for the domain is on Cloudflare.

| Item | ESTIMATE / assumption |
|---|---|
| Static hosting and DNS | Expected to fit the **free plan** (small brochure site plus chat widget). Check build-minute, request and Workers limits on Cloudflare's current plans page, especially if the OpenNext (Workers) route is chosen. |
| API traffic | Does not pass through Cloudflare (the API hostname is DNS-only), so it costs Cloudflare nothing. |

## 4. Domain

Yearly registration and renewal, paid by IJOMS at their registrar (or Cloudflare Registrar). Price
depends on the extension (`.com`, `.com.ng`, `.ng` ...). **Check the registrar's price, and the renewal
price, which can differ from the first year.** Turn on auto-renew.

---

## Phase 2/3 services (only when switched on)

No prices below have been checked. Each line is a worksheet entry: fill in the figure from the
provider's current pricing page, with the date you checked. Setup guides: SETUP_SUPABASE.md,
SETUP_WHATSAPP.md, SETUP_PAYSTACK.md.

### 5. Supabase (database)

Needed for `STORE=postgres`: chats that survive restarts, WhatsApp, reminders and payments.

| Worksheet line | Value | Source |
|---|---|---|
| Plan chosen (free or paid), per organisation per month | ______ | **Check Supabase's current pricing.** A production client project should not rely on a free project that may pause when idle (check current pause rules). |
| Included database size and egress; price above that | ______ | Supabase pricing page |
| Compute size of the project (if billed separately) | ______ | Supabase pricing page |
| Backups / point-in-time recovery on that plan (included or add-on) | ______ | Supabase backup docs |
| IPv4 add-on, only if the direct connection cannot be reached from Fly (SETUP_SUPABASE.md Step 2) | ______ | Supabase docs; avoid if the session pooler works |

Data per business is small (text rows, no images; message texts are not stored, only metadata).

### 6. Meta WhatsApp Business Platform

Meta bills business-initiated template messages (and, depending on the pricing model in force,
conversations) by **category** and by the **customer's country** (Nigeria). Replies inside a
customer-started 24-hour window have been free or cheaper under recent models; **check Meta's current
WhatsApp pricing page and rate card for Nigeria** before quoting. If a provider (BSP) is ever used
instead of the Cloud API directly, add its fee.

| Worksheet line | Count per month (estimate) | Price each (check Meta) | Total |
|---|---|---|---|
| Customer-started chats answered inside the 24 h window (service) | ______ | ______ | ______ |
| `payment_link` templates sent outside the window (utility, to confirm) | ______ | ______ | ______ |
| `order_paid` templates sent outside the window (utility, to confirm) | ______ | ______ | ______ |
| `followup_enquiry` + `followup_unfinished_order` (marketing, to confirm) | ______ | ______ | ______ |
| `reorder_reminder` (marketing, to confirm) | ______ | ______ | ______ |
| Handover and payment notices to the business's own contact (free text, inside its window) | ______ | ______ | ______ |

How the code limits the count: follow-ups at most `max_followups` (default 1) per customer between
their messages, reorder reminders only with explicit consent, nothing during quiet hours, nothing to
opted-out customers. The categories are this project's guess until Meta approves each template (Meta
may re-categorise). Every WhatsApp turn also costs Gemini tokens as in section 1, counted against the
per-business and global daily caps.

### 7. Paystack (payments)

Paystack takes a fee from each successful payment; there is no monthly fee for the standard account
(check). Local cards, international cards, transfers and payouts are priced differently, and local
fees have had a flat part above a threshold and a cap. **Check paystack.com/pricing for Nigeria.**

| Worksheet line | Value |
|---|---|
| Percentage per local payment | ______ (check) |
| Flat fee per local payment, and the amount above which it applies | ______ (check) |
| Cap per local payment | ______ (check) |
| International card percentage and flat fee | ______ (check) |
| Who pays the fee (business absorbs it, or split with subaccounts) | ______ (agree with IJOMS / vendor) |
| Subaccount split percentage per vendor (if used) | ______ |

Method: `fee per order = min(amount x percent + flat fee (if above threshold), cap)`; monthly fees =
sum over paid orders. `admin payments-status <id> --since <date>` gives the count and total of paid
orders to plug in. Failed or expired payment links cost nothing (check). Refunds and disputes may have
their own fees (check).

---

## Caps and alerts checklist

| Where | What | Who |
|---|---|---|
| `fly.toml` | `DAILY_AI_CALL_CAP` (default 800), rate limits 20/min/IP and 12/min/session, `MAX_LLM_CALLS` 6 | developer, agreed with IJOMS |
| Google Cloud | Budget with alerts; hard quota or spend limit if offered; key restricted to the Gemini API | IJOMS |
| Fly.io | One web and one worker machine; billing alert or monthly check | IJOMS |
| `channels.json` `limits` | Per-business `daily_ai_call_cap` and `rate_limit_per_min` (Phase 2/3) | developer, agreed with IJOMS |
| Supabase | Plan limits and spend cap (if offered); usage checked monthly | IJOMS |
| Meta WhatsApp | Payment method on the WhatsApp account; template categories; monthly invoice check | IJOMS |
| Paystack | Fee settings and payouts checked against `admin payments-status` | IJOMS |
| Cloudflare | Stay on the free plan unless a limit is hit | IJOMS |
| Registrar | Auto-renew on | IJOMS |
