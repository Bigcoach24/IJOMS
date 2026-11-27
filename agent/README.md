# IJOMS skincare assistant: agent service

The backend for the AI sales assistant on the IJOMS Systems website. A small Python (FastAPI) service
that holds the Google Gemini key, talks to the model, enforces the safety and order rules in code, and
answers the website over a JSON API.

Phase 1 is a demo for ONE fictional brand ("Glow Demo Naturals", marked `placeholder: true`). Orders,
handovers and the support contact are SIMULATED: nothing is sold, no payment is taken, no person is
contacted.

More documents:

| Document | For |
|---|---|
| [docs/agent/API.md](../docs/agent/API.md) | Website developer: every endpoint, examples, errors |
| [docs/agent/DEPLOY.md](../docs/agent/DEPLOY.md) | Deploying to the client's Fly.io and Cloudflare accounts |
| [docs/agent/COSTS.md](../docs/agent/COSTS.md) | What each service costs and which caps to set |
| [docs/agent/HANDOVER.md](../docs/agent/HANDOVER.md) | Ownership checklist and day-one steps |
| [docs/agent/ARCHITECTURE.md](../docs/agent/ARCHITECTURE.md) | The design contract |

## How a chat turn works

```
POST /v1/chat
  -> validate body (400 / 413)
  -> per-IP and per-session rate limits (429 + Retry-After)
  -> business exists? (404)
  -> daily AI-call cap reached? (503 daily_cap_reached)
  -> lock this session, load its memory
  -> engine.run_turn():
       safety precheck (medical, reaction, pregnancy, self-harm, secrets, "talk to a person" ...)
         -> fixed answer + handover, NO model call
       otherwise: Gemini via Google ADK, with read-only catalogue tools and two order tools
       guard(): picked products must come from a tool this turn, cards and totals are built by
                code from the catalogue, reply is post-checked for prices, phone numbers, links,
                medical claims and unapproved benefits, and replaced if it breaks a rule
  -> save session, count the real model calls against the daily cap
  -> JSON response
```

Conversation memory lives in the process (`InMemorySessionStore`, 2 hour sliding TTL). That is why the
service runs on exactly ONE machine in Phase 1 and why a restart or deploy clears all open chats.

## Folder layout

```
agent/
  ijoms_agent/
    config.py          every setting (read from environment variables)
    models.py          pydantic models: catalogue records, session state, API contract
    catalogue.py       JsonCatalogueRepo: reads data/businesses/<business_id>/*.json, validates at startup
    store.py           InMemorySessionStore (+ SupabaseSessionStore stub for later)
    ratelimit.py       sliding-window rate limits and the daily AI-call cap (in memory)
    service.py         FastAPI app: routes, CORS, error envelope, request ids, redacted logs
    logging_setup.py   JSON logs on stdout, never message text or personal data
    engine.py          run_turn(): precheck -> model -> guard -> state update
    agent.py           the ADK agent and its structured output schema
    prompts.py         instructions and per-turn context
    tools.py           search_products, get_product, get_faq, get_delivery, update_order,
                       confirm_simulated_order
    safety.py          deterministic pre- and post-checks, fixed notice texts
    testing/fake_llm.py   scripted fake model for offline tests
  data/businesses/demo/   business.json, products.json, faqs.json, delivery.json, policies.json
  migrations/001_multi_business.sql   Supabase schema, written but NOT applied (Phase 2)
  tests/               offline tests (no network, no key); test_core_live.py is skipped without a key
  Dockerfile, fly.toml, .env.example, requirements.txt
```

## Run it locally

Requires Python 3.14. Commands are for Windows PowerShell from the `agent` folder; on macOS/Linux use
`source .venv/bin/activate` and forward slashes.

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# Tests: offline, no key needed
python -m pytest

# Settings: copy the example and fill in what you need (never commit .env)
copy .env.example .env
```

The app does not load `.env` by itself. Pass it to uvicorn:

```powershell
uvicorn ijoms_agent.service:app --port 8080 --env-file .env
```

- `http://localhost:8080/health` should return `{"status":"ok"}`.
- `http://localhost:8080/docs` shows interactive API docs (only when `APP_ENV` is not `production`).
- Without `GOOGLE_API_KEY` the service starts, the public profile works, and `POST /v1/chat` answers
  `503 agent_unavailable` (a warning `no_api_key` is logged at startup).
- If the catalogue data is invalid the service refuses to start and names the bad file and field.

To point the website at it, put `NEXT_PUBLIC_AGENT_API_URL=http://localhost:8080` in the site's
`.env.local` and restart `next dev`. `http://localhost:3000` is allowed by CORS automatically outside
production. To work on the UI with no backend at all, use `NEXT_PUBLIC_AGENT_MOCK=1` (or `?mock=1` on
the page URL in `next dev`).

The live smoke test calls the real model and costs a few calls. It only runs when a key is set:

```powershell
$env:GOOGLE_API_KEY="..."; python -m pytest tests/test_core_live.py -q
```

## Settings

All settings are environment variables, read once at startup by `ijoms_agent/config.py`. On Fly.io,
non-secret values live in `fly.toml` under `[env]`; secrets are set with `fly secrets set`.

| Variable | Default | Meaning |
|---|---|---|
| `GOOGLE_API_KEY` | empty | **Secret.** Gemini API key owned by IJOMS. Empty = chat answers `agent_unavailable`. |
| `MODEL_NAME` | `gemini-3.5-flash` | Gemini model id. See DEPLOY.md "Change the model". |
| `APP_ENV` | `dev` | `production` turns off `/docs` and stops adding `http://localhost:3000` to CORS. The Docker image sets `production`. |
| `ALLOWED_ORIGINS` | empty | Comma-separated website origins allowed to call the API, e.g. `https://example.com,https://www.example.com`. No trailing slash, no path. |
| `TRUSTED_PROXY` | `none` | Where the real client IP comes from, for per-IP rate limits: `none` (the TCP peer), `fly` (the `Fly-Client-IP` header set by Fly's proxy), `cloudflare` (the `CF-Connecting-IP` header). This project uses `fly`, with the API hostname set to DNS-only (grey cloud) in Cloudflare. |
| `DATA_DIR` | `agent/data/businesses` | Folder with one sub-folder per business. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `MAX_LLM_CALLS` | `6` | Most model calls one customer turn may use (tool calls count). |
| `MAX_MESSAGE_CHARS` | `800` | Longest customer message; longer gets `413 message_too_long`. |
| `HISTORY_TURNS` | `12` | Past messages sent to the model as memory. |
| `MAX_OUTPUT_TOKENS` | `4096` | Output token limit per model call. |
| `THINKING_LEVEL` | `low` | How much the Gemini 3 model thinks before answering: `minimal`, `low`, `medium`, `high`, or `default` (send nothing: the model's own level). Thinking is billed as output and is most of a turn's time. `low` kept answer quality with about a third fewer output tokens and a quarter less latency than `default`; `minimal` was fastest but tripped the safety guard more. Unknown values fall back to `low`. |
| `MODEL_ATTEMPT_TIMEOUT_S` | `30` | Time limit for one model attempt (about 2 x the measured p90 turn time of 14 s). A slower attempt is cut and retried. |
| `REQUEST_TIMEOUT_S` | `65` | Time limit for the whole chat turn: 2 attempts of 30 s plus the 2 s pause. Then `503 agent_unavailable`. The website waits 70 s (`CHAT_TIMEOUT_MS`); the server drains for 75 s on shutdown and Fly kills after 85 s. |
| `MODEL_ATTEMPTS` | `2` | Model attempts per turn, counting the first: a timeout, 429 or 503 is retried once after 2 s. The old name `RETRY_ATTEMPTS` is still read if `MODEL_ATTEMPTS` is unset. |
| `RATE_LIMIT_IP_PER_MIN` | `20` | Chat messages per minute per IP. Profile and reset get their own looser bucket (3x, at least 30). |
| `RATE_LIMIT_SESSION_PER_MIN` | `12` | Chat messages per minute per chat session. |
| `DAILY_AI_CALL_CAP` | `800` | Model calls per UTC day for the whole service. Counts the real model calls each turn made (a turn often uses 2), including calls spent on a failed turn. Then `503 daily_cap_reached` until UTC midnight. Resets on restart. |
| `SESSION_TTL_S` | `7200` | A chat is forgotten after this many seconds without a message. |
| `MAX_SESSIONS` | `5000` | Most chats kept in memory; the least recently used is dropped first. |
| `ENABLE_DOCS` | `true` outside production | `/docs` and `/openapi.json`. Always off in production. |

Note on `TRUSTED_PROXY`: the default `none` is safe anywhere (it trusts no header); `fly.toml` sets
`fly` for production. An unknown value falls back to `none`. Do not use `cloudflare` unless the API hostname is
proxied (orange cloud) by Cloudflare, and do not use `fly` with an orange-cloud hostname: every visitor
would then share Cloudflare's IPs and one rate-limit bucket.

## Logs

One JSON object per line on stdout. Useful events: `startup`, `no_api_key`, `http_request`,
`chat_turn` (stage, cards, order status, handover reason, model calls, tool names, rule violations,
input and output tokens, latency, `daily_used`), `rate_limited`, `daily_cap_reached`, `chat_failed`
(exception type only), `unhandled_error`, `shutdown`. Logs never contain message text, replies, names,
phone numbers, addresses or IP addresses; the session id is logged as a 12-character hash.

## Adding or changing a business

A business is a folder `data/businesses/<business_id>/` with five JSON files. Swapping the demo brand
for the client's is a data change only: see DEPLOY.md, "Swap the placeholder brand".
