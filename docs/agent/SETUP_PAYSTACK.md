# Setting up Paystack (payment links)

For a developer doing this for the first time, on the CLIENT's accounts. Read it all once first.

Part of the go-live path: [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md). Needs the database
([SETUP_SUPABASE.md](SETUP_SUPABASE.md)) and, for customers to receive the link, WhatsApp
([SETUP_WHATSAPP.md](SETUP_WHATSAPP.md)). Design: ARCHITECTURE_PHASE2_3.md section 8.

**Paystack's dashboard, compliance rules and fees change.** Where this guide says "check Paystack's
current docs", use paystack.com/docs and the dashboard's own help. Nothing here about fees or approval
times has been checked.

## How payment works in this code (read once)

1. A customer confirms an order on WhatsApp (business in `test` or `live`). The order total is computed
   by code from the catalogue and stored; the model never sets an amount.
2. The worker calls Paystack `transaction/initialize` with the stored total in kobo, `reference` = our
   order id, metadata `{business_id, order_id}`, the business's `callback_url` and, if set, its
   `subaccount`. Paystack answers with a checkout link.
3. The link goes to the customer: free text inside the 24-hour window, the `payment_link` template outside.
4. The customer pays on Paystack's page. Paystack calls our webhook. The code checks the
   `x-paystack-signature` (HMAC SHA512 with the business's secret key) BEFORE reading the body, handles
   `charge.success` only, then asks Paystack again (`transaction/verify/<reference>`): status success,
   currency NGN, amount equal to the stored total, same reference. Only then is the order marked paid
   (once, however many times Paystack retries). The customer and the business's handover contact are told.
5. Anything that does not match is NOT marked paid: it is logged (`payment_mismatch`) and the handover
   contact is asked to check the Paystack dashboard. Refund and dispute events are passed to the
   handover contact only; the code never refunds.
6. An order still unpaid after `PAYMENT_LINK_TTL_H` hours (default 24) becomes `expired`.

The browser redirect to `callback_url` after payment is only a "thank you" page for the customer. It
does NOT confirm payment; only the signed webhook plus the verify call does.

## Whose account

- **IJOMS (or, for a vendor, the vendor) owns the Paystack business account**, signs up with its own
  email, completes the compliance (KYC) forms, and turns on 2-factor authentication.
- The owner invites you as a **team member** with the least role that lets you see API keys and set
  webhooks (check Paystack's current role list; a developer-type role if offered). Never share passwords.
- Secret keys go from the Paystack dashboard straight into `fly secrets set`. Never in git, chat, email,
  `fly.toml` or `channels.json`. The **public** key (`pk_...`) is not used by this backend.

---

## Step 1: Business account and KYC (owner)

1. **Do:** the owner creates the business account on paystack.com and fills in the business profile.
2. **Do:** the owner submits the compliance details Paystack asks for to activate live payments. For a
   Nigerian registered business this typically includes the CAC registration details, the directors'
   identity details, and a settlement bank account in the business name; **check Paystack's current
   activation requirements**, they depend on the business type.
   **You should see:** the account marked as activated / able to accept live payments.
   **If it fails:** Paystack's compliance team says what is missing; the owner answers them directly.
3. Test mode works before activation: you can do Steps 2 to 6 with test keys while waiting. Do not
   promise the client a live date until Paystack has approved.

## Step 2: Test and live keys

In the dashboard: **Settings > API Keys & Webhooks** (check the current menu name). There are two sets:

| Key | Starts with | Used when the business is in |
|---|---|---|
| Test secret key | `sk_test_` | `test` mode |
| Live secret key | `sk_live_` | `live` mode |

The code enforces the pairing: test mode refuses an `sk_live_` key, live mode refuses an `sk_test_` key,
and the service refuses to start with the wrong one (`startup_refused`).

Set the key for the business (id `glow-ng` becomes `GLOW_NG`):

```powershell
fly secrets set PAYSTACK_SECRET__GLOW_NG="sk_test_..." -a ijoms-agent
```

The key owner types it, or you paste it once from the dashboard. If a key is ever exposed: regenerate it
in the dashboard, set the new one, and check the dashboard for unexpected activity.

## Step 3: The webhook URL

1. **Do:** on the same settings page, set the **Test Webhook URL** (and later the **Live Webhook URL**) to

   ```
   https://api.<domain>/v1/payments/paystack/webhook
   ```

   The same URL serves every business: the code finds the business whose own key produced the signature.
2. The API must be deployed with `ENABLE_PAYSTACK=true` and `STORE=postgres`, otherwise this route
   does not exist (404) or answers 503.
3. **You should see**, after a test payment (Step 6), `payment_marked_paid` in `fly logs`.
   **If it fails:**

   | Log line | Meaning / fix |
   |---|---|
   | `paystack_webhook_rejected` | No business's key matches the signature: the Fly secret is a different key from the account that sent it, the key kind does not match the mode, or the business is in `demo` or `paystack.enabled` is false. |
   | `paystack_webhook_unknown_reference` | The payment was not created by this system (e.g. a manual payment in the dashboard). Ignored. |
   | `paystack_webhook_unavailable` / 503 | The database was unreachable; Paystack retries. |
   | `paystack_verify_unavailable` | Paystack's verify call failed; it retries. |
   | `payment_mismatch` | Amount, currency or reference did not match. NOT paid. Look in the dashboard. |

   Paystack also shows webhook delivery attempts in the dashboard (check where); use that to see if
   Paystack reached the URL at all.

## Step 4: channels.json `paystack` section

```json
"paystack": { "enabled": true, "subaccount": null, "callback_url": "https://<domain>/" }
```

| Field | Meaning |
|---|---|
| `enabled` | `true` to take payments. `false`: no links; `validate` skips the key check. |
| `subaccount` | Optional Paystack subaccount code (`ACCT_...`), see Step 5. `null` for a business with its own Paystack account. |
| `callback_url` | Where Paystack sends the customer's browser after paying. Must start with `https://`. |

**callback_url.** Use a page on a domain IJOMS (or the vendor) controls. The website is a one-page site
with no "payment received" page yet, so `https://<domain>/` is fine until one is added (ask the lead if
the client wants a dedicated thank-you page). Payment is confirmed by the webhook, not by this page.

**PAYSTACK_EMAIL_DOMAIN.** Paystack requires an email for every transaction. The code does not ask the
customer for one; it uses a placeholder `order-<order id>@<domain>`. The domain is, in this order: the
host of `paystack.callback_url`; if there is no `callback_url`, the `PAYSTACK_EMAIL_DOMAIN` setting
(`fly.toml [env]`, not secret). With neither, link creation fails (`no_email_domain`). Use only a domain
IJOMS controls: Paystack may send receipts to that address. If IJOMS wants those receipts, ask them to
set up a catch-all mailbox for that domain; otherwise they are simply undelivered.

## Step 5: Subaccounts for multi-vendor (optional)

Two ways to take payments for several vendors:

1. **Each vendor has its own Paystack account (simplest).** Each business gets its own
   `PAYSTACK_SECRET__<ID>`, `subaccount: null`. Money goes straight to the vendor. Each vendor sets the
   same webhook URL (Step 3) in their own dashboard.
2. **One IJOMS account, a subaccount per vendor.** In the IJOMS Paystack dashboard create a
   **subaccount** for the vendor (their settlement bank account and the split; check Paystack's current
   subaccount docs) and copy its code (`ACCT_...`) into that business's `paystack.subaccount`. Then set
   the shared key once instead of a per-business one:

   ```powershell
   fly secrets set PAYSTACK_SECRET="sk_test_..." -a ijoms-agent
   ```

   The code uses the shared `PAYSTACK_SECRET` only for a business that has a `subaccount` AND no own
   `PAYSTACK_SECRET__<ID>`. Because there is only one shared key, **all subaccount businesses must be in
   the same mode** (all `test` with an `sk_test_` key, or all `live` with an `sk_live_` key).

The split percentage and who pays Paystack's fee are set in Paystack, not in this code. Agree them in
writing with IJOMS and the vendor.

## Step 6: Test with Paystack test cards

1. Business in `test` mode, test key set, `ENABLE_PAYSTACK=true` (see the checklist), validate passes:
   `fly ssh console -a ijoms-agent -C "python -m ijoms_agent.admin validate glow-ng --for test"`.
2. From an allow-listed WhatsApp number, order a product and confirm.
   **You should see:** a message with a Paystack link that says it is a TEST payment; `fly logs` shows
   `payment_jobs_queued`, `payment_link_created`, `payment_link_sent`.
3. Open the link and pay with one of **Paystack's published test cards** (find them in Paystack's docs
   under "Test payments"; do not use a real card).
   **You should see:** "Thank you, we've received your payment..." on WhatsApp (marked TEST), the handover
   contact gets "Order ... is paid (TEST)", and `fly logs` shows `payment_marked_paid` and
   `payment_paid_notified`.
4. Check the totals: `fly ssh console -a ijoms-agent -C "python -m ijoms_agent.admin payments-status glow-ng"`
   shows the order under `paid`, and the amount equals the order summary the customer saw.
5. Also try: a declined test card (order stays `pending_payment`), and leaving a link unpaid (after
   `PAYMENT_LINK_TTL_H` it shows as `expired`; set a small value only on a test deployment if you want
   to see it sooner).

## Step 7: Going live

1. Paystack has activated the account for live payments (Step 1).
2. Set the **Live Webhook URL** to the same address (Step 3).
3. Do NOT simply `fly secrets set` the live key while the business is still in `test`: the secret
   change restarts the machines and they refuse to start (live key in test mode). The live key, the
   live check, `set-mode live` and the deploy are done together, in the order given in
   [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md), step 14 (it uses `fly secrets set --stage`).
4. First real payment: a member of IJOMS staff buys one low-priced product with a real card. Check
   `payments-status`, the dashboard, and the WhatsApp messages. Refund it from the Paystack dashboard
   if wanted (refunds are always done by people in the dashboard).
5. Weekly: compare `admin payments-status glow-ng --since <date>` with the Paystack dashboard.
