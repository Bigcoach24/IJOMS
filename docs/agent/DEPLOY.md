# Deploying the IJOMS assistant

Written for a developer doing this for the first time. Read it all once before starting.

## The rules

1. **Every account belongs to IJOMS (the client).** IJOMS creates the Google, Fly.io, Cloudflare and,
   for WhatsApp and payments, the Supabase, Meta (WhatsApp) and Paystack accounts with an IJOMS email,
   adds billing, and invites you as a team member.
2. **Never share or ask for passwords.** You sign in with your own login after accepting the invite.
   If you leave the project, IJOMS removes you and nothing breaks.
3. **Secrets never go in git, chat or email.** The Gemini key (and later the database URL, WhatsApp
   tokens and Paystack keys) is typed by the key owner (or by you, once, from the provider's console)
   straight into `fly secrets set`. Never in `fly.toml`, `channels.json`, a `NEXT_PUBLIC_*` variable or
   the website.
4. **One `web` machine.** Rate limits and the daily cap live in each machine's memory (and, while
   `STORE=memory`, conversations too). Two web machines would split chats and double the cap. The
   separate `worker` process group (Part 4) also runs one machine.

## What runs where

```
Customer's browser
   |  https://<client-domain>            static website (Next.js) on Cloudflare
   |  https://api.<client-domain>/v1/... CORS-checked JSON calls
   v
Fly.io app (region lhr, London)   holds GOOGLE_API_KEY and the other secrets
   |-- process group "web"    ONE machine: the HTTP API (+ WhatsApp and Paystack webhooks when enabled)
   |-- process group "worker" ONE machine: job queue + scheduler (idles while STORE=memory)
   v
Google Gemini API (key and billing owned by IJOMS, spending cap set)

Phase 2/3 only (Part 4, all switched off by default):
  Supabase Postgres      <- STORE=postgres, DATABASE_URL (sessions, customers, orders, jobs)
  Meta WhatsApp Cloud API -> https://api.<client-domain>/v1/channels/whatsapp/webhook
  Paystack               -> https://api.<client-domain>/v1/payments/paystack/webhook
```

## What you need before starting

| Item | Who | Notes |
|---|---|---|
| Google AI (Gemini) API key in an IJOMS Google Cloud project, billing on, spending limit set | IJOMS | See COSTS.md for the caps |
| Fly.io organisation owned by IJOMS, with a payment method; you invited as a member | IJOMS | |
| Cloudflare account owned by IJOMS with the domain added; you invited as a member | IJOMS | |
| Phase 2/3 only: Supabase, Meta Business + WhatsApp, Paystack accounts | IJOMS | See SETUP_SUPABASE.md, SETUP_WHATSAPP.md, SETUP_PAYSTACK.md |
| The domain (registered to IJOMS) | IJOMS | |
| `flyctl` installed on your computer | you | https://fly.io/docs/flyctl/install/ |
| Git, Node.js and Python 3.14 | you | to build and test |

Decide the two hostnames now. This guide uses:

- website: `https://example.com` (and `https://www.example.com` if used)
- API: `https://api.example.com`

Replace them with the client's real domain everywhere below.

---

## Part 1: Backend on Fly.io

All commands run from the `agent/` folder.

### 1.1 Test first

```powershell
.venv\Scripts\activate
python -m pytest
```

Everything must pass (the live test is skipped without a key). Do not deploy a red build.

### 1.2 Sign in and find the client's organisation

```powershell
fly auth login          # opens the browser; sign in as YOURSELF
fly orgs list           # note the IJOMS organisation slug
```

### 1.3 Create the app in the client's organisation

Pick an app name that is free on Fly (for example `ijoms-agent`). Then:

```powershell
fly apps create ijoms-agent --org <ijoms-org-slug>
```

Open `fly.toml` and set `app = "ijoms-agent"` (the same name). Check, in `[env]`:

- `APP_ENV = "production"`
- `ALLOWED_ORIGINS` = the real website origin(s), comma-separated, `https://`, no trailing slash,
  no path. Example: `"https://example.com,https://www.example.com"`. If this is wrong the website shows
  "Could not reach the assistant" (the browser blocks the answer).
- `MODEL_NAME = "gemini-3.5-flash"`
- `TRUSTED_PROXY = "fly"` (see 1.6 on why the API hostname must be grey-cloud)
- `primary_region = "lhr"` and, under `[http_service]`, `min_machines_running = 1` and
  `auto_stop_machines = "off"` (always one warm machine).

### 1.4 Set the secrets

```powershell
fly secrets set GOOGLE_API_KEY=<paste the key> -a ijoms-agent
```

Tips:
- To keep the key out of your shell history, have the key owner type it, or clear history afterwards.
- On an app with no machine yet, the secret is just stored and used by the first deploy. On a running
  app, `fly secrets set` restarts the machine (open chats are lost).
- `fly secrets list -a ijoms-agent` shows names and dates only, never values.

`GOOGLE_API_KEY` is the only secret in Phase 1 (Phase 2/3 secrets: Part 4.5). Any other setting can
also be overridden this way, but non-secret values belong in `fly.toml` so they are visible in git.

### 1.5 First deploy

```powershell
fly deploy --ha=false
```

`--ha=false` creates ONE machine per process group (by default Fly creates two for high availability;
that would split conversations). `fly.toml` defines two groups from the same image: `web` (the API,
health-checked) and `worker` (`python -m ijoms_agent.worker`, no public port). Fly builds the
`Dockerfile` remotely and starts the machines in London. With `STORE=memory` the worker only idles and
logs `worker_idle`; that is expected.

Check it:

```powershell
fly status -a ijoms-agent                  # machines "started", web checks passing
fly machines list -a ijoms-agent           # website demo: exactly ONE web machine (worker=0)
curl.exe https://ijoms-agent.fly.dev/health
curl.exe https://ijoms-agent.fly.dev/v1/businesses/demo/public
```

**Every `fly deploy` brings the worker machine back.** Run `fly scale count web=1 worker=0 -a ijoms-agent` again after each deploy of the website demo, and check `fly machines list`.

For the website demo run `fly scale count web=1 worker=0 -a ijoms-agent`: the worker only idles on
`STORE=memory`, and a machine you do not need still costs money. Use `worker=1` only for a real business
(`STORE=postgres`). Never run more than one web machine while `STORE=memory`.

**Reusing an existing Fly.io account (for example the DataKeep one):** fine, but always create a NEW app
for IJOMS (`fly apps create <name>`, then put that name in `fly.toml`). Never deploy into the DataKeep app:
keeping them apart means separate secrets, logs, rollbacks and machine sizes, and the AI libraries cannot
take memory from DataKeep's payment API. App names are global on Fly, so pick a distinctive one. The
same goes for Cloudflare Pages: same account, new Pages project for the IJOMS repo.

Later deploys are just `fly deploy` (Fly keeps the machine count).

### 1.6 API hostname on the client's domain (Cloudflare DNS)

```powershell
fly certs add api.example.com -a ijoms-agent
```

The command prints the DNS records Fly needs (usually a CNAME to `ijoms-agent.fly.dev`, or A/AAAA
records, and sometimes an `_acme-challenge` record). In Cloudflare: **DNS > Records > Add record**,
enter exactly what Fly printed, and set **Proxy status to "DNS only" (grey cloud)**.

Why grey cloud: with `TRUSTED_PROXY = "fly"` the service reads the visitor's IP from Fly's
`Fly-Client-IP` header for per-IP rate limits. If Cloudflare proxied the hostname (orange cloud),
every visitor would appear as a Cloudflare IP and they would all share one rate-limit bucket. Fly
also needs the grey cloud to issue its TLS certificate.

Wait for `fly certs show api.example.com -a ijoms-agent` to report the certificate as issued, then:

```powershell
curl.exe https://api.example.com/health
```

---

## Part 2: Website on Cloudflare

**Route: static export on Cloudflare Pages.** The website has no server code (the audit form posts
to Web3Forms and the chat calls the Fly API, both from the browser), so `next build` writes plain
HTML/CSS/JS to `out/` and Cloudflare Pages serves those files. No adapter, no Worker, no extra
dependency. `next.config.ts` sets `output: "export"` and `images: { unoptimized: true }`.

Why `cacheComponents` and `partialPrefetching` are off: Next.js 16.4 refuses them together with
`output: "export"` (build error "PPR cannot be enabled in export mode"). Nothing is lost for this
site: it is one page, it never used `use cache`, and with or without the flags `next build` reports
`/` as fully static. Partial Prefetching only matters for `<Link>` navigation between routes; the
site has one route and in-page `#anchor` links. If the site ever needs server features (server
actions, `cookies()`, ISR, image optimisation, rewrites or headers from `next.config.ts`), static
export stops working and the fallback is the OpenNext adapter on Cloudflare Workers
(`@opennextjs/cloudflare` 1.20.19 supports `next >=16.4.5`, and also needs `wrangler ^4.148`).

Images: `next/image` serves the files in `public/` unchanged (no resizing service). Resize and
compress a photo before adding it (`public/img/avalon-products.jpg` is 860 KB and could be smaller).

### 2.1 Create the Pages project (Cloudflare dashboard, once)

Signed in to the IJOMS Cloudflare account as yourself:

1. **Workers & Pages > Create > Pages > Connect to Git**. Authorise the Git provider if asked and pick
   the IJOMS website repository.
2. **Set up builds and deployments**:

   | Setting | Value |
   |---|---|
   | Project name | e.g. `ijoms-site` (gives `ijoms-site.pages.dev`) |
   | Production branch | `main` |
   | Framework preset | `None` (if you pick "Next.js (Static HTML Export)", overwrite its build command and output with the two values below) |
   | Build command | `npm run build` |
   | Build output directory | `out` |
   | Root directory | `/` (leave empty: the site is at the repo root, NOT `agent/`) |

3. **Environment variables (advanced)**, add for **Production**:

   | Name | Value | Notes |
   |---|---|---|
   | `NODE_VERSION` | `24` | Tested with Node 24.16. Next 16 needs Node 20.9 or newer. |
   | `NEXT_PUBLIC_AGENT_API_URL` | `https://api.example.com` | No trailing slash. |
   | `NEXT_PUBLIC_WEB3FORMS_ACCESS_KEY` | the Web3Forms access key | Public by design (Web3Forms keys are meant for the browser). **If missing, the audit form shows "success" without sending anything.** |

   Do NOT set `NEXT_PUBLIC_AGENT_MOCK` for Production.

   For **Preview** (other branches) set `NEXT_PUBLIC_AGENT_MOCK` = `1` and `NODE_VERSION` = `24`, so
   preview URLs show the canned chat instead of a chat that CORS blocks.

4. **Save and Deploy**. Pages runs `npm clean-install` from `package-lock.json`, then the build. The
   build log must show `Route (app)` with `○ /` (static) and the deployment must report success. Open
   `https://ijoms-site.pages.dev`.

Every push to `main` now redeploys production; other branches get preview URLs.

`NEXT_PUBLIC_*` values are baked into the JavaScript **at build time**: after changing one in
**Settings > Variables and Secrets**, go to **Deployments** and **Retry deployment** on the latest one
(or push a commit). Nothing changes until the site is rebuilt.

### 2.2 Attach the client's domain

The domain is already a zone in the same Cloudflare account (see "What you need").

1. Pages project > **Custom domains > Set up a custom domain** > `example.com` > Continue >
   **Activate domain**. Cloudflare creates the DNS record itself (proxied, orange cloud) and issues
   the certificate; it shows "Active" after a few minutes.
2. Repeat for `www.example.com` if the site should also answer there.
3. Optional, so there is one canonical address: **example.com zone > Rules > Redirect Rules >
   Create rule**, "Redirect from WWW to root" template (301, preserve path and query).
4. Check `ALLOWED_ORIGINS` in `agent/fly.toml` lists exactly the origin(s) visitors use
   (`https://example.com`, plus `https://www.example.com` unless it redirects). The website records
   stay orange cloud; only `api.example.com` is grey (Part 1.6).

Do not add the domain as a plain CNAME to `ijoms-site.pages.dev` by hand: without the Custom domains
step Pages does not serve it.

### 2.3 Build and test locally (optional)

```powershell
npm ci
$env:NEXT_PUBLIC_AGENT_MOCK = "1"     # or NEXT_PUBLIC_AGENT_API_URL = "https://api.example.com"
npm run build                         # writes out/
python -m http.server 4310 --directory out
```

Open `http://localhost:4310`. With no env set the demo section shows the old scripted demo; with
mock set it shows the live chat with canned answers. Unset the variables afterwards
(`Remove-Item Env:NEXT_PUBLIC_AGENT_MOCK`).

### Facts that do not change

- If `NEXT_PUBLIC_AGENT_API_URL` is empty and mock is off, the site shows the old scripted demo
  (`SkincareDemo`) instead of the live chat. The site never breaks; it just is not live.
- Product images are served by the website from `public/products/`, not by the API.
- Preview builds (Vercel previews, or Cloudflare preview URLs) have a different origin that is not in
  `ALLOWED_ORIGINS`, so their live chat is refused by CORS. Use mock mode for previews, or add one
  fixed preview origin to `ALLOWED_ORIGINS` deliberately.
- Nothing about the website is secret. Never put the Gemini key or any server secret in a
  `NEXT_PUBLIC_*` variable: everything in them is readable in the browser.

## Part 3: Check the whole thing

1. Open `https://example.com`, go to the demo section: the header shows the assistant name and the
   "demo" badge (not the old scripted demo).
2. Ask "What is good for oily skin?": a reply with product cards and photos.
3. Ask "I am pregnant, can I use the serum?": the fixed medical text and a handover banner.
4. Start an order, give a name, phone `08031234567`, city `Lagos`, an address: the summary with
   totals; reply "yes": `SIM-...` id and the "no order was placed" notice.
5. Press Reset: a fresh chat.
6. In another terminal, `fly logs -a ijoms-agent` shows `chat_turn` lines with token counts and no
   message text.

If the chat says "Could not reach the assistant": open the browser console. A CORS error means
`ALLOWED_ORIGINS` does not exactly match the site origin (scheme, `www`, trailing slash). Fix it in
`fly.toml` and `fly deploy`.

---

## Everyday operations

### Read the logs

```powershell
fly logs -a ijoms-agent          # live stream; Ctrl+C to stop
```

Also in the Fly dashboard under the app's **Monitoring** tab. Lines are JSON. Look for:

| `event` | Meaning |
|---|---|
| `startup` | Version, model name, whether a key is present, CORS origins |
| `no_api_key` | `GOOGLE_API_KEY` missing: every chat answers `agent_unavailable` |
| `chat_turn` | One answered turn: `llm_calls`, `input_tokens`, `output_tokens`, `violations`, `latency_ms`, `daily_used` |
| `chat_failed` | Turn failed (`exc_type` only): model down, timeout, bad output |
| `rate_limited` / `daily_cap_reached` | Limits doing their job |
| `unhandled_error` | A bug: note the `request_id` and report it |
| `store_ready` | Which session store started (`InMemorySessionStore` or `PostgresSessionStore`) |
| `worker_idle` / `worker_started` / `worker_refused` | Worker: no queue (STORE=memory) / running / refused (missing DB settings or a business that may not start) |
| `job_done` / `job_retried` / `job_dead` | Worker: one job finished / will be retried / gave up |
| `startup_refused` | A business's channels.json or keys do not allow its mode; the service does not start (GO_LIVE_CHECKLIST.md, rollback) |

Phase 2/3 event names (WhatsApp, payments, reminders) are listed in GO_LIVE_CHECKLIST.md, Monitoring,
and in each setup guide.

Logs never contain what customers wrote. A customer can quote the `X-Request-ID` from a failed call to
find the matching lines.

### Change a setting

Edit `[env]` in `fly.toml` and run `fly deploy`. For a secret: `fly secrets set NAME=value`. Both
restart the machines, which resets the in-memory daily counter and, while `STORE=memory`, clears open
chats. Prefer quiet hours. To change several secrets with one restart, put them in one
`fly secrets set A=.. B=..` command, or stage them with `fly secrets set --stage ...` and then `fly deploy`.

### Change the model

1. Check the new model id on Google's Gemini models page and its price (COSTS.md method).
2. Locally: set `MODEL_NAME` in `.env`, run `python -m pytest` and the live smoke test
   (`tests/test_core_live.py`, costs a few calls), and try a few chats against the local service.
3. Set `MODEL_NAME = "<new-id>"` in `fly.toml`, `fly deploy`.
4. Watch `fly logs` for `chat_failed` and for `violations` in `chat_turn` for an hour. If worse, put
   the old id back and deploy again.

Timeouts come from live measurement (gemini-3.5-flash, `THINKING_LEVEL=low`): median turn 8.7 s, p90
13.7 s. Defaults: `MODEL_ATTEMPT_TIMEOUT_S` 30 (per attempt), `MODEL_ATTEMPTS` 2 (one retry after 2 s),
`REQUEST_TIMEOUT_S` 65 (whole turn). They must stay in this order: request >= attempts x attempt timeout
+ back-off; the website's `CHAT_TIMEOUT_MS` (70 s, `src/lib/agentApi.ts`) > request; uvicorn
`--timeout-graceful-shutdown` (75 s, Dockerfile) > request; Fly `kill_timeout` (85 s) > graceful shutdown.
A test checks this. A slower model needs all of them raised together; measure first.

`THINKING_LEVEL` (default `low`; `minimal`, `medium`, `high`, or `default` for the model's own) sets how
much Gemini 3 thinks. Thinking is billed as output and is most of a turn's time: `low` gave the same
answer quality as the model default with about 26% less latency and a third fewer output tokens.
`minimal` was faster again but the safety guard had to replace more replies. Re-measure after a model
change (`tests/test_core_live.py` plus a few chats) before changing it.

### Roll back a bad deploy

```powershell
fly releases -a ijoms-agent --image       # lists releases with their image references
fly deploy --image registry.fly.io/ijoms-agent:deployment-XXXXXXXX -a ijoms-agent
```

Use the image of the last good release. This redeploys the old code with the current `fly.toml` and
secrets. Then fix the problem in git so the next normal deploy does not bring it back.

### Restart

```powershell
fly apps restart ijoms-agent
```

Resets the daily counter (and clears chats while `STORE=memory`). Usually not needed.

---

## Swap the placeholder brand for the client's data

The demo brand lives in `agent/data/businesses/demo/`. Swapping it is a file change only: no code.

1. Get from the client (see ARCHITECTURE.md section 12): brand profile and tone, 8-10 products with
   prices, ingredients, approved benefit wording and photos, 15-20 approved FAQ answers, forbidden
   claims and reaction wording, handover rules and contact label, delivery cities and fees.
2. Replace the five files, keeping the same shape and keeping `"business_id": "demo"` in every record
   (the website asks for business `demo`; using another id also needs a one-line change to
   `BUSINESS_ID` in `src/lib/agentApi.ts`):
   - `business.json`: brand name, assistant name, tone, greeting, disclaimer, contact label, up to 4
     quick replies. Set `"placeholder": false` only for real client data.
   - `products.json`: one object per product. `approved_benefits` is the ONLY place benefit claims
     come from. Unknown values stay `null` (for example `price_ngn: null`): the assistant will say it
     cannot confirm. `pairs_with` / `avoid_combining_with` must be SKUs from this file.
   - `faqs.json`, `delivery.json` (cities and whole-naira fees), `policies.json`.
3. Product photos: put one image per SKU in the website's `public/products/` folder and set each
   product's `"image": "/products/<file>"`. Images are part of the WEBSITE, so the site must be rebuilt.
4. Validate locally: start the service (`uvicorn ijoms_agent.service:app --port 8080 --env-file .env`).
   It refuses to start on bad data and names the file and field. Then chat with it locally.
5. Run `python -m pytest`. Some tests use the sample products by name; if they fail only because the
   sample data changed, ask the lead before editing tests.
6. `fly deploy` (the data is baked into the image) and rebuild the website if images changed.

## Part 4: Phase 2/3 (database, worker, WhatsApp, Paystack)

Everything here is OFF until you switch it on, and every business stays in `demo` (website only) until
someone runs `admin set-mode`. The full ordered path, with checks and rollback, is
[GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md). The provider guides: [SETUP_SUPABASE.md](SETUP_SUPABASE.md),
[SETUP_WHATSAPP.md](SETUP_WHATSAPP.md), [SETUP_PAYSTACK.md](SETUP_PAYSTACK.md).

### 4.1 Database: STORE=postgres and migrate

1. Create the Supabase project and copy the DIRECT connection string (port 5432, never the 6543
   transaction pooler: the code uses Postgres advisory locks, which a transaction pooler breaks).
2. Apply the schema once (and again after any deploy that adds `agent/migrations/NNN_*.sql`):

   ```powershell
   fly secrets set DATABASE_URL="postgresql://...:5432/postgres" -a ijoms-agent
   fly ssh console -a ijoms-agent -C "python -m ijoms_agent.db migrate"
   ```

   It prints the versions applied, or "nothing (up to date)". Safe to repeat. (`fly.toml` has a
   commented `release_command` that would do this on every deploy; it is not enabled.)
3. `fly secrets set STORE=postgres -a ijoms-agent`. Logs: `store_ready` shows `PostgresSessionStore`,
   the worker logs `worker_started`. Chats now survive restarts.

### 4.2 The worker process group

`fly.toml [processes]`: `web` runs uvicorn, `worker` runs `python -m ijoms_agent.worker` (job queue with
retries and back-off, plus a scheduler every `WORKER_SCHEDULER_INTERVAL_S` seconds for follow-ups and
reminders). Same image, same secrets, same `[env]`. Only `web` gets HTTP traffic. Keep one of each:
`fly scale count web=1 worker=1 -a ijoms-agent`. Worker tuning (`WORKER_*`) is in `agent/README.md`.
With `STORE=memory` the worker idles; with `STORE=postgres` and no `DATABASE_URL` it refuses to start.

### 4.3 Feature flags

| Setting (`fly.toml [env]`) | Default | Switches on |
|---|---|---|
| `ENABLE_WHATSAPP` | `false` | WhatsApp webhook route (web) and inbound/outbound jobs (worker) |
| `ENABLE_PAYSTACK` | `false` | Paystack webhook route (web) and payment-link jobs (worker) |
| `ENABLE_REMINDERS` | `false` | Follow-up and reorder-reminder planning and the scheduler |

All three need `STORE=postgres` to do anything useful (the web process and the worker share the queue
through Postgres). A flag on with every business in `demo` sends nothing. Turning a flag off and
deploying is the quickest feature-wide rollback.

### 4.4 Per-business config and the safety switch

Each business has `agent/data/businesses/<id>/channels.json` (no secrets; example in
`agent/templates/channels.json`) with `mode` `demo` | `test` | `live`. Use the admin CLI
(DATA_INTAKE.md): `validate <id> --for test|live` (run on Fly, where the secrets are) and
`set-mode <id> test|live --approved-by NAME`. The service and the worker refuse to start if a business
is in `live` with a test Paystack key, in `test` with a live key, or in `live` without every check
passing. `channels.json` is baked into the image: commit every change and `fly deploy`.

### 4.5 New secrets

Set with `fly secrets set`; `<ID>` is the business id in capitals with `-` as `_`.

| Name | One per | Value |
|---|---|---|
| `DATABASE_URL` | app | Supabase direct connection string (port 5432) |
| `STORE` | app | `postgres` (not secret; kept with `DATABASE_URL`, see SETUP_SUPABASE.md) |
| `WHATSAPP_TOKEN__<ID>` | business | Meta System User token (permanent, not the 24 h token) |
| `WHATSAPP_APP_SECRET` | app (one Meta app) | Meta app secret (webhook signatures) |
| `WHATSAPP_VERIFY_TOKEN` | app | A random string you generate (webhook handshake) |
| `PAYSTACK_SECRET__<ID>` | business | `sk_test_...` in test mode, `sk_live_...` in live |
| `PAYSTACK_SECRET` | app (optional) | Shared key, only for businesses using a Paystack `subaccount` |

Non-secret Phase 2/3 settings for `fly.toml [env]`: `WHATSAPP_MEDIA_BASE_URL` (website origin, for
product photos), `WHATSAPP_GRAPH_VERSION` (default `v23.0`), `PAYSTACK_EMAIL_DOMAIN` (only used when a
business has no `callback_url`), `PAYMENT_LINK_TTL_H` (default 24), `BUSINESS_RATE_LIMIT_PER_MIN`
(default 60), and the `WORKER_*` / `DB_POOL_*` tuning in `agent/.env.example`.

## Secrets and settings checklist

| Name | Where | Secret? | Value |
|---|---|---|---|
| `GOOGLE_API_KEY` | `fly secrets set` | yes | IJOMS-owned Gemini key |
| `APP_ENV` | `fly.toml` | no | `production` |
| `ALLOWED_ORIGINS` | `fly.toml` | no | `https://example.com,https://www.example.com` |
| `TRUSTED_PROXY` | `fly.toml` | no | `fly` |
| `MODEL_NAME` | `fly.toml` | no | `gemini-3.5-flash` |
| limits (`DAILY_AI_CALL_CAP`, rate limits, timeouts) | `fly.toml` | no | see `agent/README.md` |
| `NEXT_PUBLIC_AGENT_API_URL` | Cloudflare Pages env (Production) | no (public) | `https://api.example.com` |
| `NEXT_PUBLIC_WEB3FORMS_ACCESS_KEY` | Cloudflare Pages env (Production) | no (public) | Web3Forms access key |
| `NODE_VERSION` | Cloudflare Pages env (Production and Preview) | no | `24` |
| `NEXT_PUBLIC_AGENT_MOCK` | Cloudflare Pages env (Preview only) | no | `1`; never in Production |
| `DATABASE_URL` | `fly secrets set` | yes | Phase 2/3: Supabase direct URL, port 5432 |
| `STORE` | `fly secrets set` | no | Phase 2/3: `postgres` (default `memory`) |
| `ENABLE_WHATSAPP`, `ENABLE_PAYSTACK`, `ENABLE_REMINDERS` | `fly.toml` | no | `false` until GO_LIVE_CHECKLIST.md step 12 |
| `WHATSAPP_TOKEN__<ID>`, `PAYSTACK_SECRET__<ID>` | `fly secrets set` | yes | one per business (Part 4.5) |
| `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` | `fly secrets set` | yes | shared (Part 4.5) |
| `PAYSTACK_SECRET` | `fly secrets set` | yes | optional, shared, subaccount businesses only |
| `WHATSAPP_MEDIA_BASE_URL`, `PAYSTACK_EMAIL_DOMAIN`, `PAYMENT_LINK_TTL_H` | `fly.toml` | no | Part 4.5 |
