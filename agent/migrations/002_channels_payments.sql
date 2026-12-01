-- 002_channels_payments.sql
-- IJOMS assistant Phase 2/3: customers + consent, persistent sessions, real orders, the job queue,
-- planned follow-ups/reminders, webhook dedupe and a metadata-only message log.
-- Architecture: docs/agent/ARCHITECTURE_PHASE2_3.md section 4.
-- Idempotent: safe to run more than once. Applied in order after 001 by `python -m ijoms_agent.db migrate`
-- (tracked in schema_migrations).
--
-- Isolation: every table has business_id and every query from the backend filters on it. RLS is ENABLED
-- with NO policies (default deny for anon/authenticated); only the backend's own role touches data.
-- No foreign key to businesses(business_id): businesses are still loaded from JSON files, not this
-- table. business_id is format-checked instead (the same rule as 001).
-- No foreign keys to customers either: a customer erased on request (NDPA) keeps anonymised orders.
-- Never store message text here: message_log is metadata only.

-- ---------------------------------------------------------------- customers
create table if not exists customers (
  business_id         text not null check (business_id ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
  customer_id         text not null,
  channel             text not null check (channel in ('whatsapp', 'web')),
  channel_user_id     text not null,              -- WhatsApp wa_id (personal data)
  phone_e164          text,                        -- personal data
  name                text,                        -- personal data
  created_at          timestamptz not null default now(),
  last_inbound_at     timestamptz,
  consent_marketing   boolean not null default false,
  consent_reminders   boolean not null default false,
  consent_updated_at  timestamptz,
  opted_out_at        timestamptz,
  primary key (business_id, customer_id),
  unique (business_id, channel, channel_user_id)
);

-- ---------------------------------------------------------------- sessions
-- Replaces the in-memory session store when STORE=postgres. state = serialised SessionState.
create table if not exists sessions (
  business_id  text not null check (business_id ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
  session_id   text not null check (session_id ~ '^[A-Za-z0-9_-]{16,64}$'),
  customer_id  text,
  channel      text not null default 'web' check (channel in ('whatsapp', 'web')),
  state        jsonb not null default '{}'::jsonb,
  updated_at   timestamptz not null default now(),
  expires_at   timestamptz not null,
  primary key (business_id, session_id)
);
create index if not exists sessions_expiry_idx on sessions (expires_at);

-- ---------------------------------------------------------------- orders
create table if not exists orders (
  business_id         text not null check (business_id ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
  order_id            text not null,
  customer_id         text,
  session_id          text,
  status              text not null check (status in ('pending_payment', 'paid', 'cancelled', 'expired', 'simulated')),
  items               jsonb not null default '[]'::jsonb,
  subtotal_ngn        integer not null check (subtotal_ngn >= 0),
  delivery_fee_ngn    integer check (delivery_fee_ngn is null or delivery_fee_ngn >= 0),
  total_ngn           integer not null check (total_ngn >= 0),
  delivery            jsonb not null default '{}'::jsonb,   -- name, phone, city, address (personal data)
  mode                text not null check (mode in ('demo', 'test', 'live')),
  paystack_reference  text unique,
  paid_at             timestamptz,
  created_at          timestamptz not null default now(),
  primary key (business_id, order_id)
);
create index if not exists orders_customer_idx on orders (business_id, customer_id, created_at);
create index if not exists orders_created_idx on orders (business_id, created_at);

-- ---------------------------------------------------------------- jobs
-- The work queue. Workers claim with SELECT ... FOR UPDATE SKIP LOCKED and hold a lease (locked_until).
-- claim_token changes on every claim, so a worker whose lease expired cannot complete or fail the job
-- after another worker re-claimed it.
create table if not exists jobs (
  id            bigint generated always as identity primary key,
  business_id   text not null check (business_id ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
  kind          text not null check (kind in ('inbound_message', 'send_followup', 'send_reminder', 'payment_confirmation')),
  payload       jsonb not null default '{}'::jsonb,
  run_at        timestamptz not null default now(),
  attempts      integer not null default 0 check (attempts >= 0),
  max_attempts  integer not null default 5 check (max_attempts >= 1),
  locked_until  timestamptz,
  locked_by     text,
  claim_token   text,
  status        text not null default 'queued' check (status in ('queued', 'running', 'done', 'dead')),
  last_error    text,                                  -- exception type / short reason, never payload text
  dedupe_key    text,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  unique (business_id, dedupe_key)                     -- NULL keys never conflict
);
-- Claim query: queued jobs that are due, oldest first.
create index if not exists jobs_claim_idx on jobs (run_at, id) where status = 'queued';
-- Lease recovery: running jobs whose worker died.
create index if not exists jobs_lease_idx on jobs (locked_until) where status = 'running';
create index if not exists jobs_business_idx on jobs (business_id, status, run_at);

-- ---------------------------------------------------------------- planned_reminders
-- Planned follow-ups and reorder reminders (001's `reminders` table is the unused Phase 1 seam and is
-- left alone). Re-checked by code before sending; cancelled with a reason when a check fails.
create table if not exists planned_reminders (
  id                bigint generated always as identity primary key,
  business_id       text not null check (business_id ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
  customer_id       text not null,
  kind              text not null check (kind in ('followup_enquiry', 'followup_unfinished_order', 'reorder_reminder')),
  sku               text,
  order_id          text,
  due_at            timestamptz not null,
  status            text not null default 'planned' check (status in ('planned', 'sent', 'cancelled')),
  sent_at           timestamptz,
  template_name     text,
  cancelled_reason  text,
  dedupe_key        text,
  created_at        timestamptz not null default now(),
  unique (business_id, dedupe_key)
);
create index if not exists planned_reminders_due_idx on planned_reminders (due_at, id) where status = 'planned';
create index if not exists planned_reminders_customer_idx on planned_reminders (business_id, customer_id, status);

-- ---------------------------------------------------------------- channel_events
-- Webhook dedupe: one row per provider event id per business. Insert-or-skip decides "first time seen".
create table if not exists channel_events (
  business_id        text not null check (business_id ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
  provider           text not null check (provider in ('whatsapp', 'paystack')),
  provider_event_id  text not null,
  received_at        timestamptz not null default now(),
  primary key (business_id, provider, provider_event_id)
);
create index if not exists channel_events_received_idx on channel_events (received_at);

-- ---------------------------------------------------------------- message_log
-- METADATA ONLY: there is deliberately no text column. Never add one.
create table if not exists message_log (
  id                   bigint generated always as identity primary key,
  business_id          text not null check (business_id ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
  customer_id          text,
  direction            text not null check (direction in ('in', 'out')),
  kind                 text not null,              -- text | template | image | interactive | status ...
  provider_message_id  text,
  status               text not null,              -- received | queued | sent | delivered | read | failed | dropped
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now()
);
create unique index if not exists message_log_provider_idx
  on message_log (business_id, provider_message_id) where provider_message_id is not null;
create index if not exists message_log_customer_idx on message_log (business_id, customer_id, created_at);

-- ---------------------------------------------------------------- Row Level Security
alter table customers          enable row level security;
alter table sessions           enable row level security;
alter table orders             enable row level security;
alter table jobs               enable row level security;
alter table planned_reminders  enable row level security;
alter table channel_events     enable row level security;
alter table message_log        enable row level security;
