# Handover: ownership and day one

For IJOMS and for the developer who takes over the assistant. The goal: IJOMS owns every account,
key, domain and bill; developers are invited members who can be removed without breaking anything.

## 1. Ownership checklist

Tick each line only when it is true. "Owner" means the account is created with an IJOMS email, IJOMS
holds the password and 2-factor device, and the bill goes to IJOMS.

| # | Item | Owner | Developer access | Done |
|---|---|---|---|---|
| 1 | Code repository (GitHub or similar) | IJOMS organisation | Invited collaborator | [ ] |
| 2 | Domain name at the registrar, auto-renew on | IJOMS | None needed | [ ] |
| 3 | Cloudflare account (DNS and website) | IJOMS | Invited member | [ ] |
| 4 | Fly.io organisation and the `ijoms-agent` app | IJOMS | Invited member | [ ] |
| 5 | Google Cloud project with billing, Gemini API key, budget alerts and spend limit | IJOMS | Invited only if needed; the key itself goes straight into Fly secrets | [ ] |
| 6 | Supabase organisation and project (database for Phase 2/3; plan and backups recorded below) | IJOMS | Invited organisation member | [ ] |
| 7 | Meta Business portfolio (Business Verification done), the Meta developer app, the WhatsApp Business Account and each WhatsApp phone number | IJOMS | Added to the portfolio with limited access and to the app as developer; the System User token goes straight into Fly secrets | [ ] |
| 8 | Paystack business account (activated for live payments), and any vendor subaccounts | IJOMS (or the vendor, for a vendor's own account) | Invited team member; secret keys go straight into Fly secrets | [ ] |
| 9 | 2-factor authentication on every IJOMS account above | IJOMS | | [ ] |
| 10 | A written list of what spending limits were set (Google, Fly, Supabase) and where | IJOMS | | [ ] |

Rules that stay true forever:

- No one shares passwords. Access is given by invitation and taken away by removing the member.
- The Gemini key lives only in Google Cloud and in `fly secrets`. Never in git, chat, email, the
  website or `fly.toml`. If it ever leaks: create a new key in Google Cloud, `fly secrets set
  GOOGLE_API_KEY=<new>`, then delete the old key.
- The same applies to the Phase 2/3 secrets (`DATABASE_URL`, `WHATSAPP_TOKEN__<ID>`,
  `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`, `PAYSTACK_SECRET__<ID>`): they live only at the
  provider and in `fly secrets`. If one leaks: create a new one at the provider (reset the database
  password, generate a new System User token, regenerate the Paystack key), `fly secrets set` it, then
  revoke the old one.
- When a developer leaves: remove them from GitHub, Cloudflare, Fly.io, Google Cloud, Supabase, the
  Meta business portfolio and app, and Paystack the same day, and rotate every secret they ever had in
  hand.

## 2. What exists today (Phase 1)

| Part | State |
|---|---|
| Agent service (`agent/`) | Built and tested offline. Deploy files ready (`Dockerfile`, `fly.toml`). Runs on ONE Fly machine in London. |
| Website chat (`src/components/chat/`, `src/lib/agentApi.ts`) | Built. Shows live chat when `NEXT_PUBLIC_AGENT_API_URL` is set, mock chat when `NEXT_PUBLIC_AGENT_MOCK=1`, otherwise the old scripted demo. |
| Brand data | PLACEHOLDER brand "Glow Demo Naturals" (`placeholder: true`). To be replaced with the client's data. |
| Orders, payments, handover contact | SIMULATED. Nothing is sold, paid or sent to a person. |
| Supabase / Postgres storage | Built (`STORE=postgres`, `PostgresSessionStore`, migrations 001 to 003, `python -m ijoms_agent.db migrate`). OFF by default (`STORE=memory`). Setup: SETUP_SUPABASE.md. |
| WhatsApp, follow-ups and reminders, Paystack, multi-vendor admin CLI | Built and tested offline, behind `ENABLE_WHATSAPP`, `ENABLE_REMINDERS`, `ENABLE_PAYSTACK` (all off) and per-business `demo`/`test`/`live` modes. Setup: SETUP_WHATSAPP.md, SETUP_PAYSTACK.md, GO_LIVE_CHECKLIST.md. |
| Instagram, vendor dashboard | Not built. |
| Website hosting on Cloudflare | Static export on Cloudflare Pages, see DEPLOY.md Part 2. |

Known limits of Phase 1 to tell the client:

- A deploy or restart forgets all open chats and resets the in-app daily counter.
- The daily cap (800 model calls by default) can stop the demo on a busy day; customers then see a
  friendly "talk to a person" message.
- The handover banner shows a sample contact label; no one is actually notified.

## 3. Day one: the human's steps

In order. Each step says who.

1. **IJOMS** creates or confirms the accounts in the checklist (rows 1-5), turns on 2-factor, and
   invites the developer.
2. **IJOMS** creates the Gemini API key in its Google Cloud project, sets a budget with alerts and the
   strongest spend limit available, and restricts the key to the Gemini API. See COSTS.md.
3. **Developer** clones the repo, runs the agent tests (`agent/README.md`, "Run it locally"); all pass.
4. **Developer** reads `docs/agent/DEPLOY.md` end to end, then agrees with IJOMS on the website and API
   hostnames (e.g. `example.com` and `api.example.com`) and on `DAILY_AI_CALL_CAP`.
5. **Developer** creates the Fly app in the IJOMS organisation, sets `app`, `ALLOWED_ORIGINS`,
   `TRUSTED_PROXY = "fly"` and `MODEL_NAME` in `fly.toml` (DEPLOY.md 1.3).
6. **Key owner** runs `fly secrets set GOOGLE_API_KEY=...` (or the developer, pasting it once from the
   Google console; never via chat or email).
7. **Developer** runs `fly deploy --ha=false`, checks `fly machines list` shows ONE machine and
   `/health` answers.
8. **Developer** adds the API hostname: `fly certs add`, DNS record in Cloudflare as **DNS only (grey
   cloud)**, waits for the certificate.
9. **Lead/developer** confirms the website hosting route (open item in DEPLOY.md Part 2), then deploys
   the site to Cloudflare with `NEXT_PUBLIC_AGENT_API_URL=https://api.<domain>` and attaches the domain.
10. **Developer** runs the end-to-end checks in DEPLOY.md Part 3 and watches `fly logs` while doing so.
11. **IJOMS** tries the demo on a phone, on mobile data, from Nigeria.
12. **Developer** records in this file: app name, hostnames, the date of the first deploy, the release
    image that is known good, and the spending limits that were set.

### Going further: WhatsApp and payments

Follow [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md) from the top. It needs, from **IJOMS**: the
Supabase project (and plan), Meta Business Verification documents, a dedicated phone number that is not
on the WhatsApp app, approved message templates, Paystack activation documents, the business's own
consent and privacy wording, and the full name of the person who approves going live.

## 4. Waiting on the client

From ARCHITECTURE.md section 12. None of these blocks a deploy of the placeholder demo.

- Brand profile and tone, assistant name, greeting and disclaimer
- 8-10 products: name, size, price, ingredients, approved benefit wording, skin types, usage, photos
- 15-20 approved FAQ answers
- Forbidden claims and the exact wording for skin reactions and medical referral
- Handover rules and the contact label to show
- Delivery cities and fees
- The accounts and domain above

Swapping these in is a data change: DEPLOY.md, "Swap the placeholder brand".

## 5. Deployment record (fill in)

| Item | Value |
|---|---|
| Fly app name | |
| Fly organisation | |
| API hostname | |
| Website hostname(s) | |
| `ALLOWED_ORIGINS` | |
| `MODEL_NAME` | `gemini-3.5-flash` |
| `DAILY_AI_CALL_CAP` | |
| Google spend limit / budget set (amount, where) | |
| First production deploy (date, release image) | |
| Last known good release image | |
| Supabase project (name, region, plan) | |
| Supabase backups (what the plan includes; where own `pg_dump` copies are kept) | |
| Meta app name and WABA ID | |
| WhatsApp number(s) per business (display number only) | |
| Approved template names and language code | |
| Paystack account(s), subaccount codes if used | |
| Per business: mode, date set to test, date set to live, approved by | |
