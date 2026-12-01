# IJOMS assistant: Phase 2 and 3 architecture

Owner: architecture lead. Extends `ARCHITECTURE.md` (Phase 1); every Phase 1 rule still applies unless this
file changes it explicitly. Builders: if something here is wrong or impossible, STOP and report.

Status: built ahead of payment at the developer's choice (client pays from earnings). Everything ships
DISABLED by default and works in TEST/SANDBOX mode until the client's Meta and Paystack accounts are
approved. No real customer is messaged and no real money moves until a human switches a business to live.

## 1. Scope

PHASE 2 (real customers on WhatsApp):
- WhatsApp Business Platform (Cloud API) channel: receive and answer customer messages with the same engine.
- Real follow-ups (enquiry with no order, unfinished order) and reorder reminders, with consent.
- Persistent storage (Supabase Postgres): conversations survive restarts; more than one Fly machine possible.
- Simulated reminders also shown in the website demo (the website stays a demo).

PHASE 3 (payments and more vendors):
- Paystack payment links for confirmed orders, with signed webhook confirmation.
- Multi-vendor: several live businesses, each with its own catalogue, WhatsApp number, Paystack settings,
  templates, reminder rules and handover contact; strict isolation; onboarding by command.

OUT: vendor dashboard UI, Instagram DMs, stock sync, delivery tracking, Flutterwave (seam only),
subscription billing for vendors.

## 2. Business modes (the safety switch)

Each business has `mode`: `demo` | `test` | `live`.
- `demo`: today's behaviour. Website only. Everything simulated and labelled.
- `test`: real channels in sandbox. WhatsApp uses Meta's test number and only allow-listed recipient numbers
  (`test_recipients`); Paystack uses test keys (`sk_test_`). Orders are real records marked `test`.
- `live`: real customers, real payments. Allowed only when the config validator passes: live Paystack key,
  approved templates for every reminder kind, handover contact, privacy/consent text, `live_approved_by`
  and `live_approved_at` set by a human via the CLI. The service refuses to start a business in `live`
  with a `sk_test_` key, and refuses `test` with a `sk_live_` key.
The website "demo" business stays `demo` forever.

## 3. Shape

```
WhatsApp user -> Meta Cloud API -> POST /v1/channels/whatsapp/webhook (signature check, dedupe, 200 fast)
                                        -> queue (Postgres job table) -> worker -> engine.run_turn -> Graph API send
Website       -> POST /v1/chat (unchanged contract, demo businesses)
Scheduler     -> due follow-ups/reminders (Postgres) -> consent + window + quiet-hours checks -> template send
Paystack      -> POST /v1/payments/paystack/webhook (HMAC SHA512 check) -> order paid -> confirm to customer
```
One Fly app, two process groups: `web` (uvicorn) and `worker` (job runner + scheduler loop), same image.
Postgres (Supabase) is the single source of truth for sessions, customers, consent, orders, jobs.
In tests: a real Postgres in Docker (`postgres:17`), plus the in-memory implementations for fast unit tests.

## 4. Storage

New `agent/migrations/002_channels_payments.sql` (idempotent, RLS on, every row has `business_id`):
- `customers (business_id, customer_id, channel, channel_user_id[wa_id], phone_e164, name, created_at,
  last_inbound_at, consent_marketing bool, consent_reminders bool, consent_updated_at, opted_out_at)`
  unique (business_id, channel, channel_user_id).
- `sessions (business_id, session_id, customer_id null, channel, state jsonb, updated_at, expires_at)`.
- `orders (business_id, order_id, customer_id, session_id, status [pending_payment|paid|cancelled|
  expired|simulated], items jsonb, subtotal_ngn, delivery_fee_ngn, total_ngn, delivery jsonb, mode,
  paystack_reference unique, paid_at, created_at)`.
- `jobs (id, business_id, kind [inbound_message|send_followup|send_reminder|payment_confirmation],
  payload jsonb, run_at, attempts, max_attempts, locked_until, status, last_error, dedupe_key unique)`.
  Worker claims with `SELECT ... FOR UPDATE SKIP LOCKED`.
- `followups/reminders`: planned rows (business_id, customer_id, kind, sku null, due_at, status, sent_at,
  template_name, cancelled_reason).
- `channel_events (business_id, provider, provider_event_id unique, received_at)` for webhook dedupe.
- `message_log (business_id, customer_id, direction, kind, provider_message_id, status, created_at)`:
  metadata only, never message text.
Python: `agent/ijoms_agent/db.py` (asyncpg pool, `DATABASE_URL`), `repos/*.py` with Protocols and two
implementations each (Postgres, InMemory). `PostgresSessionStore` replaces the stub. `STORE=memory|postgres`.

## 5. Business config (per vendor)

`agent/data/businesses/<id>/channels.json` (optional; absent = demo) validated by pydantic:
```json
{ "mode": "test",
  "whatsapp": { "phone_number_id": "...", "waba_id": "...", "display_phone": "+234...",
                "test_recipients": ["+234..."],
                "templates": { "followup_enquiry": "name", "followup_unfinished_order": "name",
                               "reorder_reminder": "name", "payment_link": "name", "order_paid": "name" },
                "language_code": "en" },
  "paystack": { "enabled": true, "subaccount": null, "callback_url": "https://..." },
  "reminders": { "followup_enquiry_after_h": 24, "followup_order_after_h": 6, "max_followups": 1,
                 "quiet_hours": ["21:00","08:00"], "timezone": "Africa/Lagos" },
  "handover": { "whatsapp_notify_e164": "+234...", "email": null },
  "live_approved_by": null, "live_approved_at": null }
```
Secrets are NEVER in these files. They come from env/Fly secrets, namespaced per business:
`WHATSAPP_TOKEN__<BUSINESS_ID>`, `WHATSAPP_APP_SECRET` (one Meta app), `WHATSAPP_VERIFY_TOKEN`,
`PAYSTACK_SECRET__<BUSINESS_ID>` (or shared `PAYSTACK_SECRET` with per-business subaccounts).

## 6. WhatsApp channel (Phase 2)

- `GET /v1/channels/whatsapp/webhook`: hub.mode/verify_token/challenge handshake.
- `POST /v1/channels/whatsapp/webhook`: verify `X-Hub-Signature-256` (HMAC SHA256 of the raw body with the
  app secret, constant-time) BEFORE parsing; unknown `phone_number_id` -> 200 and ignore (log count only);
  dedupe on message id; status callbacks update `message_log`; inbound messages become jobs; return 200
  within 2 s always (Meta retries otherwise).
- Inbound types: text, button/list replies (map to text), image/audio/other -> polite "I can only read text
  for now" plus offer handover. Location -> ask for written address.
- Commands handled by code before the engine: STOP / UNSUBSCRIBE / "stop reminders" -> opt out (confirm);
  START -> opt back in; HUMAN / AGENT -> handover. Pidgin variants included.
- Outbound mapping from TurnResult: reply -> text; product cards -> image message with caption (name, size,
  price, why) or an interactive list when > 3; quick replies -> up to 3 reply buttons; order summary ->
  text block + Confirm/Change buttons; handover -> text + notify the business's handover contact.
- 24-hour window: free-form only within 24 h of the customer's last inbound; outside it ONLY approved
  templates. Enforced in code, never by the model.
- Test mode: send only to `test_recipients`; anything else is logged and dropped.
- Graph API client: `httpx`, version pinned in config (`WHATSAPP_GRAPH_VERSION`), retries with backoff on
  429/5xx, idempotent via job dedupe keys. Never log tokens or message bodies.
- In WhatsApp, orders are REAL records (`pending_payment` until paid, or `simulated` in demo). The engine's
  confirmation step creates an order row; text and labels say "order received", not "simulated", when
  mode is test/live, and add "TEST" in test mode.

## 7. Follow-ups and reorder reminders (Phase 2)

- Planned on events: enquiry with cards shown and no order within N h -> `followup_enquiry`; order
  collecting/awaiting confirmation abandoned N h -> `followup_unfinished_order`; order paid ->
  `reorder_reminder` at `paid_at + product.reorder_interval_days` for each consumable item.
- Before sending, re-check in code: consent (reminders or marketing as appropriate), not opted out, no newer
  inbound or order that makes it moot, max follow-ups, quiet hours (Africa/Lagos), mode allows it,
  template configured. Cancel instead of send when a check fails, with a reason.
- Wording: invitation, never pressure; never claims the product has run out ("you may be running low").
- Consent capture: explicit opt-in question after a paid order ("Would you like a reminder when it may be
  time to restock? Reply YES"), stored with timestamp. STOP always works.
- Website demo: after a simulated confirmed order, show a simulated reminder preview card
  ("In about 30 days we'd send: ...") clearly labelled.

## 8. Paystack (Phase 3)

- On order confirmation in test/live: `POST https://api.paystack.co/transaction/initialize` (amount in kobo,
  email required by Paystack: use a per-order placeholder `order-<id>@<business-domain>` unless the
  customer gives one; reference = our order_id; metadata business_id, order_id); send the
  `authorization_url` to the customer (button or link), status `pending_payment`, expiry 24 h then cancel
  with a friendly message.
- `POST /v1/payments/paystack/webhook`: verify `x-paystack-signature` (HMAC SHA512 of raw body with the
  business's secret key) BEFORE parsing; handle `charge.success` only; verify again with
  `GET /transaction/verify/<reference>` (amount, currency NGN, reference, status) before marking paid;
  idempotent on reference; then notify customer (order_paid template if outside window) and business.
- Never trust amounts from the client or the model: the order total is computed by code from the catalogue
  at confirmation and stored; the paid amount must equal it.
- Refunds/disputes: handover only (no API calls).
- Flutterwave: an interface `PaymentProvider` with Paystack as the only implementation.

## 9. Multi-vendor (Phase 3)

- Isolation: every query filtered by business_id; repos take business_id as a required argument; tests
  prove a customer, session, order, job, reminder or webhook of business A is never visible to B.
  WhatsApp routing by phone_number_id, Paystack by reference prefix + metadata + signature with that
  business's key.
- Onboarding CLI (`python -m ijoms_agent.admin`): `add-business` (runs the existing importer, writes
  channels.json skeleton in demo mode), `validate <id>` (all checks, including live-readiness list),
  `set-mode <id> test|live --approved-by NAME` (live requires every check to pass), `list`,
  `export-orders <id> --since` (CSV for the vendor), `optout <id> <phone>`.
- Per-business daily AI cap and rate limits (config), so one busy vendor can't starve others.

## 10. Safety, privacy, compliance

- All Phase 1 safety rules unchanged on every channel. Secrets stripping applies to WhatsApp text too.
- Logs: ids, counts, outcomes only. No message text, names, phones, addresses, tokens.
- NDPA 2023 basics: consent records, opt-out honoured within one message, data export and deletion by
  customer request via CLI (`delete-customer <id> <phone>` removes PII, keeps anonymised order totals).
- Rate limits on webhooks by provider IP is not required (signatures are); body size limits are.
- Fail closed: missing secret or bad signature -> 401/403 and nothing processed (but 200 to Meta for
  unknown numbers to avoid retries).

## 11. Acceptance (Phase 2/3)

1. Webhook verify handshake works; bad signature is rejected; duplicates processed once.
2. A WhatsApp text gets an engine reply via the Graph client (mocked HTTP) with cards as image/list messages.
3. Test mode never sends to a non-allow-listed number; demo businesses never receive WhatsApp.
4. Outside 24 h only templates are sent; inside, free text.
5. STOP opts out immediately; reminders and follow-ups are cancelled; START re-subscribes.
6. Follow-up and reorder reminders are planned, re-checked and sent or cancelled correctly incl. quiet hours.
7. Confirmed order in test mode creates a Paystack link (mocked HTTP); webhook with valid signature and
   matching verify marks paid exactly once; wrong amount/signature/reference never marks paid.
8. Business A's data never appears for B across every table, webhook and job.
9. Live mode refuses to start with test keys or missing approvals/templates.
10. Restart: sessions, orders and pending jobs survive (Postgres), and a job is never run twice.
11. Website demo unchanged (all Phase 1 tests still pass) plus the simulated reminder preview.
