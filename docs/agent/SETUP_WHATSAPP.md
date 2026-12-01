# Setting up WhatsApp (Meta WhatsApp Business Platform, Cloud API)

For a developer doing this for the first time, on the CLIENT's accounts. Read it all once first.

Part of the go-live path: [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md). Needs the database first:
[SETUP_SUPABASE.md](SETUP_SUPABASE.md). Related: [SETUP_PAYSTACK.md](SETUP_PAYSTACK.md),
[DATA_INTAKE.md](DATA_INTAKE.md) (the admin CLI), ARCHITECTURE_PHASE2_3.md sections 5 to 7.

**Meta changes its screens, menu names, limits and rules often.** Where this guide says "check Meta's
current docs", do that: the WhatsApp Cloud API "Get started" guide on developers.facebook.com and the
WhatsApp Business Platform policy pages are the source of truth. Nothing here about approval times or
prices has been checked.

## Whose account

- **IJOMS owns** the Meta Business portfolio (Business Manager), the Meta developer app, the WhatsApp
  Business Account (WABA) and the phone number. IJOMS creates them with an IJOMS person's Facebook
  login, with 2-factor authentication on.
- IJOMS adds you to the business portfolio as a person with only the access you need, and to the
  developer app as a developer. Never ask for or share an IJOMS password.
- Tokens and the app secret go from Meta's screens straight into `fly secrets set`. Never in git, chat,
  email, `fly.toml` or `channels.json`.

## What the code expects (so you know what you are collecting)

| Value | Where it goes | Secret? |
|---|---|---|
| Phone number ID | `channels.json` `whatsapp.phone_number_id` | no |
| WhatsApp Business Account ID | `channels.json` `whatsapp.waba_id` | no |
| The number in international form | `channels.json` `whatsapp.display_phone` (e.g. `+2348031234567`) | no |
| Permanent System User token | Fly secret `WHATSAPP_TOKEN__<ID>` (one per business) | **yes** |
| App secret | Fly secret `WHATSAPP_APP_SECRET` (one, shared: one Meta app) | **yes** |
| Verify token (you make it up) | Fly secret `WHATSAPP_VERIFY_TOKEN` (one, shared) | **yes** |
| Approved template names | `channels.json` `whatsapp.templates.*` | no |

`<ID>` is the business id in capitals with `-` written as `_`: business `glow-ng` uses
`WHATSAPP_TOKEN__GLOW_NG`.

---

## Step 1: Meta Business portfolio and Business Verification (IJOMS)

1. **Do:** IJOMS creates (or confirms it has) a Meta Business portfolio at business.facebook.com in
   the business's legal name. **You should see:** the portfolio in Business Settings.
2. **Do:** IJOMS starts **Business Verification** in the Security Centre (or wherever Meta currently
   puts it). Meta usually asks for documents that show the legal name and address, for example the
   CAC registration certificate, a utility bill or bank statement in the business name, plus a phone
   number, email or domain it can verify. **Check Meta's current list of accepted documents for
   Nigeria**; the names must match exactly.
   **You should see:** status "Verified" when Meta finishes. How long that takes is not known in
   advance; do not promise a date to the client.
   **If it fails:** Meta says why (usually a name or address mismatch). Fix the documents and resubmit.
3. Verification is needed for the real number, higher sending limits and live use. You can do Steps 2
   to 5 with the **test number** while verification is pending.

## Step 2: The developer app with WhatsApp (IJOMS or you, once invited)

1. **Do:** on developers.facebook.com create an app of the **Business** type, connected to the IJOMS
   business portfolio, and add the **WhatsApp** product. (Meta's app-creation wizard changes; follow
   its current "use case" for WhatsApp if the names differ.)
   **You should see:** a WhatsApp "API Setup" (or "Getting started") page that shows a **test phone
   number**, its **Phone number ID** and the **WhatsApp Business Account ID**.
2. **Do:** IJOMS adds you to the app as a developer (App roles). Never share the IJOMS login.

## Step 3: Test number and allow-listed recipients FIRST

Meta gives every new app a test number. It can only message phone numbers you have added to its
allowed list (a small number of recipients; check Meta's current limit). This is exactly what the
code's **test mode** expects.

1. **Do:** on the API Setup page, add each tester's WhatsApp number to the allowed list ("To" field,
   "Manage phone number list"). Each tester gets a code on WhatsApp and you enter it.
   **You should see:** the number listed as a recipient.
2. **Do:** copy the **test Phone number ID** and **WABA ID** for `channels.json` (Step 8).
3. **Do:** put the same tester numbers, in `+234...` form, in `channels.json` `whatsapp.test_recipients`.
   The code refuses to send in test mode to anyone not in that list (`not_allow_listed`), and Meta
   refuses numbers not on its own list. Both lists must contain the number.
4. The **temporary access token** shown on that page expires after about 24 hours. Use it only to try a
   quick call from your own machine if you want. **Never put it in Fly secrets**: everything stops when
   it expires. The real token is Step 4.

## Step 4: A permanent System User token

1. **Do:** IJOMS (an admin of the business portfolio) opens **Business Settings > Users > System
   users** and adds a system user, e.g. `ijoms-agent-api`, role Admin (or the least role Meta allows
   for messaging; check Meta's current docs).
2. **Do:** assign assets to it: the **app** (full control) and the **WhatsApp account** (WABA, full
   control or at least messaging).
3. **Do:** **Generate new token** for that system user and that app. Choose the permissions
   `whatsapp_business_messaging` and `whatsapp_business_management`, and an expiry of **Never** (if
   Meta offers a choice). Check Meta's docs if the permission names differ.
   **You should see:** a long token, shown once.
4. **Do:** whoever generated it types it straight into Fly:

   ```powershell
   fly secrets set WHATSAPP_TOKEN__GLOW_NG="<token>" -a ijoms-agent
   ```

   Then close the page. Do not paste it anywhere else.
   **If it fails later** (`whatsapp_send_failed` with an auth error in `fly logs`): the token was
   revoked or the system user lost the asset. Generate a new one and set it again.
5. If several vendors' numbers sit under the same IJOMS portfolio and app, the same token may work for
   all of them, but the code still reads one secret name per business: set `WHATSAPP_TOKEN__<ID>` for
   each business.

## Step 5: App secret and verify token

1. **App secret.** In the app: **App settings > Basic > App secret > Show**. Meta signs every webhook
   with it; the code checks `X-Hub-Signature-256` with it before reading anything.

   ```powershell
   fly secrets set WHATSAPP_APP_SECRET="<app secret>" -a ijoms-agent
   ```

   One Meta app serves every business, so this secret is shared (no `__<ID>`).
2. **Verify token.** A random string YOU make; Meta sends it back once when you register the webhook.

   ```powershell
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   fly secrets set WHATSAPP_VERIFY_TOKEN="<the string>" -a ijoms-agent
   ```

   Keep the string only long enough to paste it into Meta in Step 6.

## Step 6: The webhook

**Before this step** the API must be deployed with `ENABLE_WHATSAPP=true` and `STORE=postgres`
(otherwise the route does not exist and Meta's check gets a 404), and the two secrets from Step 5 must be
set. See [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md) steps on flags.

1. **Do:** in the app, WhatsApp **Configuration** (or "Webhooks"): Callback URL
   `https://api.<domain>/v1/channels/whatsapp/webhook`, Verify token = the string from Step 5.2,
   **Verify and save**.
   **You should see:** Meta accepts it; `fly logs` shows `whatsapp_verify_ok`.
   **If it fails:** `whatsapp_verify_refused` = the verify token differs from the Fly secret (or the
   secret is missing). No log line at all = Meta cannot reach the URL: check `curl.exe
   https://api.<domain>/health`, the DNS record, and that `ENABLE_WHATSAPP` is `true`.
2. **Do:** under the webhook fields, **subscribe to `messages`**. This one field carries both incoming
   messages and delivery statuses. Nothing else is needed.
3. Make sure the app is subscribed to the WABA. For the test account this usually happens by itself;
   for a WABA added later Meta may need an explicit subscription (`subscribed_apps`). **Check Meta's
   current docs** if messages from the real number never arrive.
4. **Test:** from an allow-listed phone, send "hi" to the test number.
   **You should see** in `fly logs`: `whatsapp_webhook` (web), then a `job_done` for an
   `inbound_message` job and `whatsapp_reply` / `whatsapp_sent` (worker), and a reply on the phone.
   **If it fails:**

   | Log line | Meaning / fix |
   |---|---|
   | `whatsapp_signature_rejected` | `WHATSAPP_APP_SECRET` is wrong or missing. |
   | `whatsapp_webhook` with everything counted as ignored | The `phone_number_id` in the event is not in any `channels.json`, or that business is in `demo`. |
   | `whatsapp_send_refused` `not_allow_listed` | Number not in `test_recipients`. |
   | `whatsapp_send_refused` `no_token` | `WHATSAPP_TOKEN__<ID>` missing. |
   | `whatsapp_send_failed` | Meta refused (token, permissions, number not on Meta's allowed list). |
   | no job lines at all | The worker is not running or is idle: `fly status`, look for `worker_idle` (STORE is memory). |

## Step 7: A dedicated phone number (for live)

1. **Choose** a number IJOMS owns that is **not registered on the WhatsApp or WhatsApp Business app**.
   A number active in the app cannot be added to the Cloud API until it is removed there (deleting the
   account in the app); that loses the app's chat history. A fresh SIM is simplest. It must be able to
   receive an SMS or a voice call for verification.
2. **Do:** IJOMS adds the number to the WABA in WhatsApp Manager, sets the **display name** (Meta reviews
   it against the business name; check Meta's display-name rules) and verifies it with the code.
   Meta may also ask you to register the number with a two-step PIN; follow the current flow.
   **You should see:** the number "Connected" with its own **Phone number ID**.
3. **Do:** in that business's `channels.json`, replace the test `phone_number_id` and `display_phone`
   with the real ones (and `waba_id` if it differs). Each business needs its own number; `admin
   validate` fails if two businesses share a `phone_number_id`.
4. Sending limits on a new number start low and grow with quality; check Meta's current "messaging
   limits" page. Keep follow-ups gentle so customers do not block or report the number.

## Step 8: Message templates

Outside the 24-hour window after a customer's last message, WhatsApp only allows **approved templates**.
The code sends free text inside the window and the template outside it. Create the templates in
**WhatsApp Manager > Message templates** for the WABA, wait for "Approved", and put each approved
**template name** in `channels.json`.

How the code sends a template (`channels/messenger.py`): the name from `whatsapp.templates.<key>`, the
ONE language code in `whatsapp.language_code` (default `en`), and **body variables only**, `{{1}}`,
`{{2}}` ... in the order below. So:

- Submit every template in the **same language code** that `language_code` holds (`en` is not the same
  as `en_US` or `en_GB`; they must match exactly).
- Put variables in the **body** only: no header variables, no dynamic URL buttons (the code sends no
  parameters for them, and Meta would reject the send). Static quick-reply buttons are not needed.
- Use exactly the number of variables listed. Meta does not allow a body to start or end with a
  variable; the wording below respects that. Meta asks for sample values when you submit.
- Name them with a version suffix (`followup_enquiry_v1`), as in `agent/templates/channels.json`; if
  Meta rejects or you change the wording, submit `_v2` and update `channels.json`.

**Category:** Meta classifies templates as utility, marketing or authentication, and may re-classify on
review. The suggestions below are a judgement, **confirm with Meta's current category guidelines**.
Marketing templates usually cost more and have stricter delivery rules (see [COSTS.md](COSTS.md)).

### Templates the code uses (all five are required by `admin validate`)

| Key (`whatsapp.templates.`) | Parameters, in order (from the code) | Suggested category | When it is sent |
|---|---|---|---|
| `followup_enquiry` | 1 first name ("there" if unknown), 2 product name ("our products" if none) | Marketing (re-engagement; confirm) | N hours after an enquiry with no order, only with consent or a recent inbound |
| `followup_unfinished_order` | 1 first name | Marketing (abandoned order; confirm) | N hours after an order was started but not confirmed |
| `reorder_reminder` | 1 first name, 2 product name, 3 time since purchase (e.g. "about 8 weeks") | Marketing (invites a new purchase; confirm) | `reorder_interval_days` after payment, only with reminder consent |
| `payment_link` | 1 order id, 2 total (e.g. "₦12,500"), 3 payment URL | Utility (about an order the customer placed) | After order confirmation, when outside the window |
| `order_paid` | 1 order id, 2 total | Utility (payment receipt) | After Paystack confirms payment, when outside the window |

Sources: `reminders/messages.py` and `reminders/sender.py` (`_content`), `payments/messages.py`
(`link_template_params`, `paid_template_params`). Opted-out customers never get the first three; the two
payment templates still go (they are about an order the customer asked for).

Suggested wording (adapt to the brand voice in VOICE_GUIDE.md; keep the meaning and the variable order;
"Glow" stands for the brand name, which is fixed text in each business's own template):

- **followup_enquiry**
  `Hi {{1}}, it's Glow. You were looking at {{2}} earlier. If any questions came up, or you'd like help choosing, just reply here. No rush at all. Reply STOP any time to stop these messages.`
  Samples: `Ada`, `Soft Cloud Moisturiser`.
- **followup_unfinished_order**
  `Hi {{1}}, it's Glow. You started an order with us earlier. If you'd still like it, reply here and we'll help you finish it, or answer any questions first. Reply STOP any time to stop these messages.`
  Sample: `Ada`.
- **reorder_reminder**
  `Hi {{1}}, it's Glow. It's been {{3}} since your {{2}}, so you may be running low soon. Would you like to reorder? Just reply here whenever you're ready. Reply STOP any time to stop these messages.`
  Samples: `Ada`, `Soft Cloud Moisturiser`, `about 8 weeks`. (Meta numbers variables by position, so
  check the editor accepts `{{3}}` before `{{2}}`; if not, reword so they appear in order, e.g.
  `Hi {{1}}, it's Glow. Your {{2}} was {{3}} ago, so you may be running low soon. ...`.)
- **payment_link**
  `Here's your secure Paystack link to pay {{2}} for order {{1}}: {{3}} It stays open for 24 hours. Reply here if you have any questions.`
  Samples: `ORD-AB12CD`, `₦12,500`, `https://checkout.paystack.com/abc123`. If Meta refuses a URL in the
  body, tell the lead: a URL button needs a code change.
- **order_paid**
  `Thank you, we've received your payment of {{2}} for order {{1}}. Your order is now with the team.`
  Samples: `ORD-AB12CD`, `₦12,500`.

Keep "24 hours" in `payment_link` equal to `PAYMENT_LINK_TTL_H` (default 24).

Language: English (`en`) to match the default `language_code`. Pidgin wording is not a separate
WhatsApp language; keep templates in plain English.

### Two optional templates: `handover_alert`, `order_expired`

Both keys are optional in `channels.json` (`whatsapp.templates.handover_alert`,
`whatsapp.templates.order_expired`).

| Key | Parameters, in order (from the code) | Category (confirm) | When it is sent |
|---|---|---|---|
| `handover_alert` | 1 the notice, on one line (e.g. "Handover request (wants_person) from WhatsApp customer Ada +234... Customer asked to talk to a person.") | Utility | To the business's handover contact (`handover.whatsapp_notify_e164`) when that number has NOT written to the business number in the last 24 hours. Also used for payment notices to the contact. |
| `order_expired` | 1 order id | Utility | When an unpaid order's payment link closes and the customer is outside the window |

- **handover_alert**: `IJOMS alert: {{1}} Please open WhatsApp to follow up.` Sample: `Handover request (wants_person) from WhatsApp customer Ada +2348031234567. Customer asked to talk to a person.`
  Inside the window the contact gets the notice as free text. Without this template, a contact outside
  the window gets nothing (logged `whatsapp_send_refused`, reason `outside_window`).
  **Required for live** when `handover.whatsapp_notify_e164` is set (`admin validate --for live`).
- **order_expired**: `The payment link for order {{1}} has now closed, so we've cancelled that order. No money was taken. Whenever you're ready, just send a message and we can set it up again.`
  Without it, an expired order's note is sent only inside the window (`skipped_outside_window`).

## Step 9: channels.json, per business

File: `agent/data/businesses/<id>/channels.json` (written by `admin add-business` in demo mode; example
in `agent/templates/channels.json`). No secrets in it. Unknown keys are refused.

| Field | Meaning |
|---|---|
| `mode` | `demo` (website only), `test` (Meta test number, allow-listed testers, Paystack test key), `live`. Change it with `admin set-mode`, not by hand. |
| `whatsapp.phone_number_id` | From API Setup / WhatsApp Manager. Routes incoming webhooks to this business; must be unique. |
| `whatsapp.waba_id` | The WhatsApp Business Account ID (kept for reference). |
| `whatsapp.display_phone` | The number in `+234...` form. |
| `whatsapp.test_recipients` | Tester numbers in `+234...` form. In test mode the code sends only to these (including the handover contact). |
| `whatsapp.templates.*` | The five required approved template NAMES, plus the optional `handover_alert` and `order_expired` (Step 8). |
| `whatsapp.language_code` | The language code the templates were approved in (default `en`). |
| `paystack.*` | See [SETUP_PAYSTACK.md](SETUP_PAYSTACK.md). |
| `reminders.followup_enquiry_after_h` / `followup_order_after_h` | Hours before a follow-up (defaults 24 and 6). |
| `reminders.max_followups` | Follow-ups per customer between their messages (default 1, max 5). |
| `reminders.quiet_hours` | `["21:00", "08:00"]`: nothing is sent in between; it is moved to the morning. |
| `reminders.timezone` | Default `Africa/Lagos`. |
| `handover.whatsapp_notify_e164` | The staff number told about handovers and payments. In test mode it must also be in `test_recipients`. |
| `handover.email` | Optional; counts as a handover contact for `validate`, but the code does not send email. |
| `limits.daily_ai_call_cap`, `limits.rate_limit_per_min` | Optional per-business limits. |
| `live_approved_by`, `live_approved_at` | Written by `admin set-mode ... live --approved-by`; never by hand. |

Other settings (in `fly.toml [env]`, not secret): `WHATSAPP_GRAPH_VERSION` (default `v23.0`; Meta
retires old Graph API versions, check their version schedule yearly), `WHATSAPP_MEDIA_BASE_URL` (the
website origin, e.g. `https://<domain>`, so product photos `/products/...` can be sent as images; JPEG
and PNG only).

## Step 10: From test to live

Full ordered list: [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md). The WhatsApp part:

1. **Validate where the secrets are.** Secrets exist only on Fly, so run the check there:

   ```powershell
   fly ssh console -a ijoms-agent -C "python -m ijoms_agent.admin validate glow-ng --for test"
   ```

   **You should see:** every line `[PASS]` and `READY for test`. Each `[FAIL]` line has a `fix:` line.
2. **Switch to test**, try everything with the allow-listed phones (chat, product cards, an order, a
   payment with a Paystack test card, STOP and START, HUMAN).
3. **Before live:** Business Verification done, real number connected (Step 7), all five templates
   approved, `consent_text` and `privacy_text` in `policies.json` replaced with the business's approved
   wording (no `[PLACEHOLDER]`), Paystack activated for live payments.
4. **Switch to live** with the name of the IJOMS person who approves real customers and money:
   `admin set-mode glow-ng live --approved-by "Full Name"`, in the exact order of
   [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md) step 14.

**Why the order matters.** `set-mode` checks the secrets AND rewrites `channels.json`.
- The secrets exist only on Fly, so the live check has to run inside a Fly machine.
- The data folder is part of the image and each machine has its own copy: a file changed inside one
  machine is lost on the next deploy and never reaches the other machines. The change must be copied
  into git, committed and deployed.
- The live Paystack key cannot simply be set on Fly first: the service refuses to start with a live
  key while the business is still in `test`. Step 14 gives the key to the one `set-mode` command and
  stages the Fly secret so it arrives together with the new `channels.json`.

For `test` mode you may run `set-mode` locally instead (it only refuses a live Paystack key, and other
failing checks are only a warning), then commit and `fly deploy`.

**Back to test or demo** (rollback): `set-mode glow-ng demo` locally, commit, deploy (GO_LIVE_CHECKLIST.md,
Rollback). It clears the live approval, so going live again needs a fresh approval. Going back to `test`
also needs an `sk_test_` key staged first, because test mode refuses a live key.
