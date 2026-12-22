# Go-live checklist: from accounts to the first real customer

> Two launch categories exist: the website demo (no Meta/WhatsApp needed) and a real business with live
> customers. This checklist is the **real-business** one. See `LAUNCH_REQUIREMENTS.md`, and
> `PRIVACY_AND_CONSENT.md` for the consent and privacy wording.

One ordered list. Do the steps in order and tick each one only when "you should see" is true. Each step
links to the guide with the details:

- [DEPLOY.md](DEPLOY.md): Fly.io, Cloudflare, secrets, logs, rollback of a deploy
- [SETUP_SUPABASE.md](SETUP_SUPABASE.md): the database
- [SETUP_WHATSAPP.md](SETUP_WHATSAPP.md): Meta, the number, tokens, webhook, templates
- [SETUP_PAYSTACK.md](SETUP_PAYSTACK.md): keys, webhook, test cards, subaccounts
- [DATA_INTAKE.md](DATA_INTAKE.md): importing a vendor and the admin CLI
- [HANDOVER.md](HANDOVER.md): who owns what; [COSTS.md](COSTS.md): what it costs

The examples use the Fly app `ijoms-agent`, the domain `example.com` (API `api.example.com`) and the
business id `glow-ng` (secret suffix `GLOW_NG`). Replace them with the real ones. "On Fly" means
`fly ssh console -a ijoms-agent -C "<command>"`; admin commands that check secrets must run there,
because the secrets exist only on Fly.

Safety model (ARCHITECTURE_PHASE2_3.md section 2): every feature flag is off by default and every
business starts in `demo`. Nothing is sent to a real customer and no real money moves until a named
IJOMS person approves `live`.

---

## A. Accounts and Phase 1

- [ ] **1. Accounts owned by IJOMS, you invited.** Fly.io, Cloudflare, Google Cloud (Gemini), Supabase,
  Meta Business portfolio + developer app, Paystack. 2-factor on all. HANDOVER.md section 1.
  *See:* you can sign in to each with your own login. *If not:* ask IJOMS for the invite; never a password.
- [ ] **2. Meta Business Verification and Paystack activation started.** They take an unknown time;
  start early. SETUP_WHATSAPP.md Step 1, SETUP_PAYSTACK.md Step 1.
- [ ] **3. Phase 1 is deployed and works.** DEPLOY.md Parts 1 to 3: website chat answers through
  `https://api.example.com`. *See:* `curl.exe https://api.example.com/health` returns `{"status":"ok"}`.

## B. Database and the worker

- [ ] **4. Supabase project created, direct connection string (port 5432) in hand.**
  SETUP_SUPABASE.md Steps 1 and 2.
- [ ] **5. Migrations applied:** `python -m ijoms_agent.db migrate`. *See:* `applied: 001_..., 002_...,
  003_...` then "nothing (up to date)" on a second run. SETUP_SUPABASE.md Step 3.
- [ ] **6. Backups decided and a first `pg_dump` taken.** SETUP_SUPABASE.md Step 5.
- [ ] **7. Storage switched on:** `fly secrets set DATABASE_URL=...` then `fly secrets set STORE=postgres`.
  SETUP_SUPABASE.md Step 4. *See* in `fly logs -a ijoms-agent`: `store_ready` with
  `PostgresSessionStore` (web) and `worker_started` (worker). *If not:* `worker_refused` = a secret is
  missing; to undo, `fly secrets set STORE=memory`.
- [ ] **8. Both process groups running.** `fly.toml` defines `web` (the API) and `worker` (jobs and the
  scheduler), same image. Run `fly scale count web=1 worker=1 -a ijoms-agent`.
  *See:* `fly machines list -a ijoms-agent` shows exactly one `web` and one `worker` machine, both started.
  Keep `web` at one machine: the daily AI cap and rate limits still count per machine.
  *If the worker keeps restarting:* `fly logs` shows `worker_refused` and the reason.

## C. The business, still in demo

- [ ] **9. Vendor imported:** `admin add-business --source <folder> --business-id glow-ng`.
  DATA_INTAKE.md. *See:* `agent/data/businesses/glow-ng/channels.json` in `demo` mode.
- [ ] **10. channels.json filled in** with the Meta TEST number's `phone_number_id` and `waba_id`, tester
  numbers in `test_recipients`, the handover contact (also in `test_recipients` for test mode),
  `paystack.enabled` and `callback_url`, reminder hours. Template names may stay as planned names for now.
  SETUP_WHATSAPP.md Step 9, SETUP_PAYSTACK.md Step 4. `policies.json`: the business's approved
  `consent_text` and `privacy_text` (no `[PLACEHOLDER]`; required for live). Commit and `fly deploy`.
- [ ] **11. Secrets set**, all in one command so the machines restart once:

  ```powershell
  fly secrets set WHATSAPP_TOKEN__GLOW_NG="..." WHATSAPP_APP_SECRET="..." WHATSAPP_VERIFY_TOKEN="..." PAYSTACK_SECRET__GLOW_NG="sk_test_..." -a ijoms-agent
  ```

  SETUP_WHATSAPP.md Steps 4 and 5, SETUP_PAYSTACK.md Step 2 (`PAYSTACK_SECRET` instead, if subaccounts).
  *See:* `fly secrets list` shows the names. A business in `demo` ignores them, so nothing changes yet.
- [ ] **12. Feature flags on.** In `fly.toml [env]` add:

  ```toml
  ENABLE_WHATSAPP = "true"
  ENABLE_PAYSTACK = "true"
  ENABLE_REMINDERS = "true"
  WHATSAPP_MEDIA_BASE_URL = "https://example.com"
  ```

  Then `fly deploy`. Each flag switches on one package in BOTH web and worker. *See:* `plugin_routers`
  (web) lists the channels and payments modules; `worker_plugins` (worker) lists the three plugins.
  Businesses are still in `demo`, so still nothing is sent. *If the deploy fails:* set the flag back to
  `"false"` and deploy; read `fly logs` for the reason.

## D. Webhooks and test mode

- [ ] **13a. Meta webhook** `https://api.example.com/v1/channels/whatsapp/webhook`, verify token, field
  `messages`. SETUP_WHATSAPP.md Step 6. *See:* `whatsapp_verify_ok`.
- [ ] **13b. Paystack test webhook** `https://api.example.com/v1/payments/paystack/webhook`.
  SETUP_PAYSTACK.md Step 3.
- [ ] **13c. Readiness check for test (on Fly):**
  `fly ssh console -a ijoms-agent -C "python -m ijoms_agent.admin validate glow-ng --for test"`.
  *See:* every line `[PASS]`, `READY for test`. Template names can be the planned ones at this point
  (the check only needs names); templates must be APPROVED before you test sends outside the 24-hour window.
- [ ] **13d. Switch to test:** locally `python -m ijoms_agent.admin set-mode glow-ng test`, commit
  `channels.json`, `fly deploy`. *See:* `glow-ng: mode set to test`; after the deploy no `startup_refused`.
- [ ] **13e. Test-mode trial with the allow-listed phones** (a few days, IJOMS staff as customers).
  Each must behave as described:

  | Try | Expected |
  |---|---|
  | "hi", "what's good for oily skin?" | Replies; product cards as images or a list |
  | Order and confirm | Summary with Confirm/Change; then a Paystack link marked TEST |
  | Pay with a Paystack test card | "we've received your payment" (TEST); handover contact told; `admin payments-status` shows it under `paid` |
  | Do not pay | After `PAYMENT_LINK_TTL_H` the order is `expired` |
  | "HUMAN" | Handover text; the handover contact gets a WhatsApp alert |
  | "STOP", then "START" | Opt-out confirmed, then opt back in |
  | A photo or voice note | Polite "I can only read text" |
  | Ask from a number NOT in `test_recipients` | No reply at all (`not_allow_listed` in logs) |
  | Leave an enquiry for `followup_enquiry_after_h` hours | One follow-up, never inside quiet hours |
  | Website demo | Unchanged, still labelled demo |

  *If anything fails:* fix before live. Log lines to look for are in each setup guide.

## E. Live

- [ ] **14. Switch to live**, in one quiet maintenance window. Prerequisites, all true:
  Meta Business Verification done; the real number connected (SETUP_WHATSAPP.md Step 7); all five
  templates **approved** and their names in `channels.json`; Paystack activated and the **Live Webhook
  URL** set; the approver (an IJOMS person, full name) agreed in writing.

  Why the order below: the service refuses to start with a live Paystack key while the business is in
  `test`, and `set-mode` must see the live key, so the key is given to that one command only, and the
  Fly secret is staged and applied together with the new `channels.json`.

  1. Update `channels.json` with the real `phone_number_id`, `display_phone`, `waba_id` and template
     names (mode still `test`), commit, `fly deploy`. Re-run step 13c: `READY for test`.
  2. Take a database backup (`pg_dump`, SETUP_SUPABASE.md Step 5).
  3. Open a shell on a Fly machine: `fly ssh console -a ijoms-agent`. In it (the key owner types the key;
     `read -rs` shows nothing while typing):

     ```sh
     read -rs K        # paste the sk_live_ key, press Enter
     PAYSTACK_SECRET__GLOW_NG="$K" python -m ijoms_agent.admin validate glow-ng --for live
     ```

     *See:* every check PASS except `live approval`. *If not:* fix the failing check first; nothing changed.

     ```sh
     PAYSTACK_SECRET__GLOW_NG="$K" python -m ijoms_agent.admin set-mode glow-ng live --approved-by "Full Name"
     cat /app/data/businesses/glow-ng/channels.json
     unset K; exit
     ```

     *See:* `mode set to live, approved by Full Name at <UTC time>`. *If permission denied:* the console
     is not root on this image; stop and tell the lead (nothing was changed).
  4. Copy the three changed values (`mode`, `live_approved_by`, `live_approved_at`) from the printed file
     into your local `agent/data/businesses/glow-ng/channels.json` (or fetch the file with
     `fly ssh sftp get`). The change made inside the machine is temporary; git is the real copy.
     `git diff` must show only those three lines. Commit.
  5. Stage the live key without restarting:
     `fly secrets set --stage PAYSTACK_SECRET__GLOW_NG="sk_live_..." -a ijoms-agent`.
  6. `fly deploy`. *See:* `startup` and `store_ready` (web), `worker_started` (worker), and no
     `startup_refused` / `worker_refused`.
  7. Check on Fly: `admin validate glow-ng` (no `--for`: it checks the current mode) shows `READY for live`.

- [ ] **15. First real customer.** IJOMS staff first, from a phone NOT in `test_recipients`: chat, order
  one low-priced product, pay with a real card. *See:* no TEST labels; `payment_marked_paid` in logs;
  the money in the Paystack dashboard; `admin payments-status glow-ng` shows it. Refund it from the
  Paystack dashboard if wanted. Then IJOMS announces the number to customers. Record the date and the
  release image in HANDOVER.md.

## F. Monitoring (daily in the first weeks, then weekly)

- [ ] `fly logs -a ijoms-agent`, or the Fly dashboard's Monitoring tab. Watch for:

  | Event | Means |
  |---|---|
  | `startup_refused`, `worker_refused` | A business may not start (config or key/mode). See rollback. |
  | `job_retried`, `job_dead` | A job failed (`error` = exception type); `retried` = will try again with back-off, `dead` = gave up after `WORKER_MAX_ATTEMPTS`. |
  | `whatsapp_signature_rejected` | Wrong app secret, or someone probing the webhook. |
  | `whatsapp_send_failed`, `graph_send_failed` | Meta refused a send (token, template, window, limits). |
  | `whatsapp_send_refused` | The code held a message back (reason given: window, opt-out, allow-list ...). |
  | `handover_not_notified`, `payment_handover_not_sent` | The business's contact was NOT told; check them by hand. |
  | `payment_mismatch`, `payment_refund_or_dispute` | Someone must check the Paystack dashboard. |
  | `paystack_webhook_rejected` | Signature did not match any business's key. |
  | `daily_cap_reached`, `rate_limited` | Limits doing their job; raise only with IJOMS. |

- [ ] `admin payments-status glow-ng --since <date>` on Fly, compared with the Paystack dashboard.
- [ ] WhatsApp Manager: the number's quality rating and messaging limit, template status (Meta can pause
  or re-categorise a template).
- [ ] Supabase: database size and usage against the plan; backups as decided.
- [ ] Costs: Google, Fly, Meta, Paystack, Supabase against COSTS.md.

## G. Rollback (from least to most drastic)

1. **One business back to demo** (stops all its WhatsApp sends and payment links at once):
   `python -m ijoms_agent.admin set-mode glow-ng demo` locally, commit, `fly deploy`. `demo` needs no
   key check, so this works even with a live key set. Effects: its WhatsApp messages are ignored
   (customers get no reply), and Paystack webhooks for its orders are rejected; check the Paystack
   dashboard by hand for payments made around that time. To go back to `test` instead, first stage an
   `sk_test_` key (`fly secrets set --stage ...`), because test mode refuses a live key.
2. **A feature off for everyone:** set `ENABLE_WHATSAPP`, `ENABLE_PAYSTACK` or `ENABLE_REMINDERS` to
   `"false"` in `fly.toml`, `fly deploy`. The webhook routes disappear (Meta and Paystack will see
   errors and retry for a while; turn the webhook off in their dashboards if this lasts).
3. **Bad code:** roll back to the last good image, DEPLOY.md "Roll back a bad deploy".
4. **Database trouble:** `fly secrets set STORE=memory` returns to Phase 1 behaviour (website demo only;
   the worker idles, WhatsApp and payments stop). Restoring a backup only with the lead
   (SETUP_SUPABASE.md Step 5). Migrations are never rolled back automatically.

After any rollback: write down what happened and when in HANDOVER.md, and tell IJOMS.
