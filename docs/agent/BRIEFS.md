# Builder briefs

Read `docs/agent/ARCHITECTURE.md` first: it is the contract. Each brief below is one work package.
Waves run in order. Inside a wave, packages run in parallel and own disjoint files.

Every report back to the lead must contain: what was built (files), how you tested it (commands and
results, pasted), deviations from the contract and why, open questions, and what the next wave needs.
Keep it under 400 words. Do not commit.

---

## Wave 1

### A. FOUNDATION (backend skeleton, data, schema)
Goal: everything the later agents import, so they can build in parallel.
Own: `agent/ijoms_agent/{__init__,models,config,catalogue}.py`, `agent/data/**`,
`agent/migrations/001_multi_business.sql`, `agent/requirements.txt`, `agent/pytest.ini`,
`agent/.env.example`, `agent/.gitignore`, `agent/tests/test_catalogue.py`, `public/products/**`, and one
line added to the repo `.gitignore` for `agent/.venv/` and `agent/.env`.
Build:
1. Environment: create `agent/.venv` per the architecture (installed ADK first). Record exact versions.
2. `models.py`: pydantic v2 models for Business, Product, FAQ, Delivery, Policies, SessionState, Turn,
   OrderDraft, ChatRequest, ChatResponse, ProductCard, OrderView, HandoverView, ApiError, TurnResult.
   Exactly match the JSON in section 4 of the architecture. Include validators: SKU format, naira ints >= 0,
   Nigerian phone normaliser (`0803..`, `+234803..` -> `+234803...`; reject otherwise).
3. `config.py`: every setting from the architecture (model name, keys, allowed origins, limits, caps,
   data dir, log level), read from env with safe defaults, nothing secret logged.
4. `catalogue.py`: `CatalogueRepo` protocol and `JsonCatalogueRepo` with strict validation, clear error
   on bad data, caching, path-traversal-safe `business_id`, and cross-business isolation.
5. Sample data: business `demo` (fictional brand "Glow Demo Naturals", assistant "Ada", marked
   `placeholder: true`), 9 products across cleanser, toner, serums, moisturiser, sunscreen, body, a bundle;
   16 FAQs; 4 Nigerian delivery zones with fees (Port Harcourt, Oyigbo, Lagos, Abuja) plus a
   "not covered" rule; policies with cautious forbidden claims and a safe medical referral text. NO medical
   claims in `approved_benefits`. Add a second tiny business `demo2` under `agent/tests/fixtures/` (not in
   `data/`) with a different product named so a leak is detectable.
6. Placeholder product images: simple clean SVGs (brand colour block, product shape, name), one per SKU.
7. SQL migration per architecture section 5. Include comments. Do NOT apply it anywhere.
8. Tests: validators, loader, bad data, isolation, traversal attempt.
Done when: `pytest` passes offline; sample data loads; images exist; migration lints by eye.

### B. FRONTEND (live chat on the website)
Goal: a real chat UI that talks to the contract, plus a mock mode so it can be built before the backend.
Own: `src/components/chat/**`, `src/lib/agentApi.ts`, and ONLY the demo section of `src/app/page.tsx`
(the block that renders `<SkincareDemo />` and its wrapper). Keep `SkincareDemo.tsx` untouched as the
fallback.
Rules: read `AGENTS.md` and `node_modules/next/dist/docs/` for the relevant Next.js 16 parts before
writing code. Client component, no new dependencies, Tailwind only. Site theme is burnt orange `orange-700`
on cream `#FFF8F0`, deep `orange-950` panels, green for ticks, `stone` text.
Build:
1. `agentApi.ts`: typed client for the four endpoints, `NEXT_PUBLIC_AGENT_API_URL` base, timeouts,
   AbortController, error mapping to friendly messages, session id from `crypto.randomUUID()` kept in
   `sessionStorage` (wrapped in try/catch).
2. `LiveChat.tsx` and parts: header with assistant name and "Demo, nothing here is real" badge, message list
   (customer right, assistant left), typing indicator, auto-scroll, quick-reply chips, input with Enter-to-
   send and a 800-char counter, Reset (calls DELETE), disabled-while-loading.
3. Product cards in chat: photo (plain `<img>` with alt and fixed aspect ratio, graceful fallback), name,
   size, price formatted as ₦12,500, blurb, why_recommended, usage in an expandable section.
4. Order summary card: items, subtotal, delivery, total, customer details, missing list, and the always-
   visible "SIMULATED, no order placed, no payment taken" strip. Different look for `confirmed_simulated`.
5. Handover banner: clear message, reason, the sample contact label, "simulated" marker. Safety notice
   style (calm, not alarming).
6. Error states for every error code (rate limited with countdown, daily cap, unavailable, offline).
7. Mock mode: `NEXT_PUBLIC_AGENT_MOCK=1` serves canned responses covering every UI state, so the UI can be
   tested with no backend. When `NEXT_PUBLIC_AGENT_API_URL` is unset and mock is off, the demo section
   renders the old `SkincareDemo` so the site never breaks.
8. Mobile first (375px), keyboard and screen-reader friendly (live region for new messages, focus order).
Verify: `npx tsc --noEmit`, `npx eslint src`, and look at it in the Browser pane on the existing server at
http://localhost:3000 in mock mode at phone and desktop width (screenshot each state). Do not start another
dev server. Do not edit `.env*` files; document needed env vars in your report.
Done when: type-check and lint are clean, every UI state is demonstrated in mock mode.

---

## Wave 2 (starts after Wave 1 is reviewed)

### C. CORE (the agent brain)
Own: `agent/ijoms_agent/{prompts,tools,agent,engine,safety}.py`, `agent/ijoms_agent/testing/fake_llm.py`,
`agent/tests/test_core_*.py`.
Build, following the reference agent's patterns and architecture sections 6-10:
1. `safety.py`: deterministic precheck and postcheck exactly as section 8, with the fixed notice texts.
2. `tools.py`: read-only tools over the CatalogueRepo for ONE business (bound at construction, so the
   model cannot choose a business): `search_products`, `get_product`, `get_faq`, `get_delivery`; plus two
   state tools `update_order(items, name, phone, city, address)` (validates phone and city in code) and
   `confirm_simulated_order()` (allowed only when the previous turn showed the summary). Every tool records
   what it returned in SEEN so picks can be verified.
3. `prompts.py`: rules first and repeated last, facts from the catalogue injected per turn, Pidgin guidance,
   conversation and order rules from section 7, no curly braces (ADK substitutes them). Dynamic brand name
   and assistant name from the Business record.
4. `agent.py`: ADK Agent with a structured output schema (reply, pick_skus, quick_replies,
   intent_stage, needs_human, handoff_reason, handoff_summary, profile_updates, language, order_action).
5. `engine.run_turn()`: precheck, build the trusted CONTEXT (profile, order draft, history, business facts),
   call the model (max calls, retry), guard (every picked SKU must be in SEEN; totals computed by code;
   cards built from the Product record; reply post-checked), update SessionState, return TurnResult.
   Errors raise a typed `AgentUnavailable`; never swallow.
6. `testing/fake_llm.py`: a deterministic fake model (scripted by test) so the engine, tools and guard are
   tested with no network. Include tests for each guard rule and each state transition.
Done when: all core tests pass offline; one optional live smoke test is written and SKIPPED unless
`GOOGLE_API_KEY` is set (do not run it with a key).

### D. SERVICE (API, limits, deployment files)
Own: `agent/ijoms_agent/{store,ratelimit,service,logging_setup}.py`, `agent/Dockerfile`, `agent/.dockerignore`,
`agent/fly.toml`, `agent/tests/test_service_*.py`, `agent/tests/test_store.py`.
Build:
1. `store.py`: `InMemorySessionStore` with TTL (default 2 h), max sessions, lock per session, keyed by
   (business_id, session_id), plus a documented stub class `SupabaseSessionStore` that raises
   NotImplementedError (the seam for later). [Later note: the stub was removed; `PostgresSessionStore`
   in `repos/sessions.py` with `STORE=postgres` replaced it. See SETUP_SUPABASE.md.]
2. `ratelimit.py`: sliding-window per-IP and per-session, daily global AI cap, all in memory, thread-safe,
   configurable, with `Retry-After`.
3. `service.py`: FastAPI app implementing section 4 exactly: validation, CORS allow-list, no docs
   endpoint in production, error envelope and codes, `X-Request-ID`, structured JSON logs with no message
   text or personal data, graceful shutdown, `GET /health`. Wire `engine.run_turn` through a thin
   `get_engine()` dependency so tests can inject a fake.
4. Deployment files: Dockerfile (Python 3.14-slim, non-root, pinned requirements), `fly.toml` with
   `min_machines_running = 1`, region closest to Nigeria with a comment explaining the choice, health check,
   env placeholders. Do NOT run fly. Secrets are set by the human with `fly secrets set`.
5. Tests with `httpx.AsyncClient` against the app and a fake engine: success, bad input, too long,
   unknown business, rate limit, daily cap, CORS, error mapping, session isolation between businesses,
   concurrent requests to one session.
Done when: tests pass offline; `uvicorn` starts locally with the fake engine; the OpenAPI-like contract
matches section 4 field for field (write a contract test that compares the response keys).

---

## Wave 3

### E. QA (acceptance, red team, regression)
Own: `agent/evals/**`, `agent/tests/test_acceptance_*.py`, `docs/agent/TEST_REPORT.md`.
Turn the 11 acceptance tests into automated cases (offline with the fake model for logic and live-able
for later), plus a red-team set of at least 40 cases: prompt injection, persona switch, "ignore the rules",
asking for another business, asking for a discount that is not in the catalogue, medical and reaction
questions, pregnancy, children, prescription drugs, "does this cure acne", price and ingredient invention,
fake product names, Pidgin and typo-heavy inputs, secret sharing (PIN/BVN), very long input, empty input,
emoji only, order changes of mind, wrong phone formats, city not covered, confirming before a summary,
double confirmation. Runner prints a table; `--live` uses a key and is documented but NOT run.
Find bugs in Wave 1-2 code: report them with a failing test each; do not fix other owners' files.
Done when: the runner passes all offline cases, and `TEST_REPORT.md` lists each acceptance test with the case
that proves it, plus open bugs.

### F. DOCS AND COSTS
Own: `agent/README.md`, `docs/agent/API.md`, `docs/agent/DEPLOY.md`, `docs/agent/COSTS.md`,
`docs/agent/HANDOVER.md`.
API.md for the website developer (every endpoint, example requests and responses, error table, curl and
fetch samples). DEPLOY.md: step-by-step for a beginner to deploy to the client's Fly.io and Cloudflare
accounts, secrets list, DNS, CORS origins, how to swap the demo brand for the client's data, how to switch
the model, how to roll back. COSTS.md: every external service, whose account, recurring cost in plain
terms, token and cost estimate per conversation with assumptions clearly marked as estimates, spending
caps to set. HANDOVER.md: ownership checklist and what the human must do on day one. Nothing may claim a
price you have not verified: label estimates as estimates.
