-- 001_multi_business.sql
-- IJOMS AI sales assistant: multi-business schema for Supabase (Postgres).
-- Applied, in order with the later migrations, by `python -m ijoms_agent.db migrate` (needs
-- DATABASE_URL; tracked in schema_migrations). Idempotent: safe to run more than once.
--
-- Isolation model: every table carries business_id. Row Level Security (RLS) is ENABLED on every
-- table and NO policy is created for the anon or authenticated roles, so the public API keys can read
-- or write nothing. Only the backend, using the service_role key (which bypasses RLS), touches data,
-- and it always filters by business_id. When a vendor dashboard is added later, add policies that
-- compare business_id to a claim in the user's JWT; never add a policy that lets one business see
-- another's rows.

create extension if not exists pgcrypto;

-- ---------------------------------------------------------------- businesses
create table if not exists businesses (
  business_id            text primary key check (business_id ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
  brand_name             text not null,
  assistant_name         text not null,
  tone                   text not null default '',
  languages              text[] not null default '{}',
  description            text not null default '',
  greeting               text not null default '',
  disclaimer             text not null default '',
  handover_contact_label text not null default '',
  currency               text not null default 'NGN' check (currency = 'NGN'),
  quick_replies          text[] not null default '{}',
  policies               jsonb not null default '{}'::jsonb,  -- forbidden_claims, medical_referral_text, ...
  placeholder            boolean not null default false,
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now()
);

-- ---------------------------------------------------------------- products
create table if not exists products (
  business_id            text not null references businesses(business_id) on delete cascade,
  sku                    text not null check (sku ~ '^[A-Z0-9][A-Z0-9_-]{1,39}$'),
  name                   text not null,
  category               text not null,
  size                   text,
  price_ngn              integer check (price_ngn is null or price_ngn >= 0),  -- whole naira; null = unknown
  ingredients            text[],
  key_actives            text[] not null default '{}',
  approved_benefits      text[] not null default '{}',   -- the ONLY source of benefit claims
  suitable_skin_types    text[] not null default '{}',
  avoid_if               text[] not null default '{}',
  usage                  text,
  pairs_with             text[] not null default '{}',   -- SKUs of the same business
  avoid_combining_with   text[] not null default '{}',
  reorder_interval_days  integer check (reorder_interval_days is null or reorder_interval_days > 0),
  image                  text,
  in_stock               boolean not null default true,
  blurb                  text,
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now(),
  primary key (business_id, sku)
);

-- ---------------------------------------------------------------- faqs
create table if not exists faqs (
  business_id  text not null references businesses(business_id) on delete cascade,
  id           text not null,
  question     text not null,
  answer       text not null,
  tags         text[] not null default '{}',
  primary key (business_id, id)
);

-- ---------------------------------------------------------------- delivery_zones
create table if not exists delivery_zones (
  business_id  text not null references businesses(business_id) on delete cascade,
  city         text not null,
  fee_ngn      integer not null check (fee_ngn >= 0),
  eta_text     text not null default '',
  primary key (business_id, city)
);

-- ---------------------------------------------------------------- conversations
-- One row per chat session. session_id is the browser-generated id; unique per business.
create table if not exists conversations (
  business_id    text not null references businesses(business_id) on delete cascade,
  session_id     text not null check (session_id ~ '^[A-Za-z0-9_-]{16,64}$'),
  state          jsonb not null default '{}'::jsonb,   -- serialised SessionState (profile, order draft)
  handover_open  boolean not null default false,
  turn_count     integer not null default 0,
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now(),
  primary key (business_id, session_id)
);

-- ---------------------------------------------------------------- messages
-- Stored for the vendor's later review. Contains customer text: retention policy to be agreed.
create table if not exists messages (
  id           bigint generated always as identity primary key,
  business_id  text not null,
  session_id   text not null,
  role         text not null check (role in ('user', 'assistant')),
  text         text not null,
  created_at   timestamptz not null default now(),
  foreign key (business_id, session_id) references conversations(business_id, session_id) on delete cascade
);
create index if not exists messages_conv_idx on messages (business_id, session_id, created_at);

-- ---------------------------------------------------------------- simulated_orders
-- Phase 1 orders are SIMULATED: nothing is sent to a vendor and no payment exists.
create table if not exists simulated_orders (
  business_id         text not null,
  simulated_order_id  text not null,                 -- 'SIM-' + 6 chars
  session_id          text not null,
  status              text not null check (status in ('collecting', 'awaiting_confirmation', 'confirmed_simulated')),
  items               jsonb not null default '[]'::jsonb,
  subtotal_ngn        integer not null default 0 check (subtotal_ngn >= 0),
  delivery_fee_ngn    integer check (delivery_fee_ngn is null or delivery_fee_ngn >= 0),
  total_ngn           integer not null default 0 check (total_ngn >= 0),
  customer            jsonb not null default '{}'::jsonb,  -- name, phone, city, address (personal data)
  simulated           boolean not null default true check (simulated),
  created_at          timestamptz not null default now(),
  primary key (business_id, simulated_order_id),
  foreign key (business_id, session_id) references conversations(business_id, session_id) on delete cascade
);

-- ---------------------------------------------------------------- handovers
create table if not exists handovers (
  id           bigint generated always as identity primary key,
  business_id  text not null,
  session_id   text not null,
  reason       text not null check (reason in ('wants_person', 'complaint', 'refund', 'medical_safety', 'cannot_answer')),
  summary      text not null,
  status       text not null default 'open' check (status in ('open', 'resolved')),
  simulated    boolean not null default true,
  created_at   timestamptz not null default now(),
  foreign key (business_id, session_id) references conversations(business_id, session_id) on delete cascade
);
create index if not exists handovers_open_idx on handovers (business_id, status, created_at);

-- ---------------------------------------------------------------- reminders
-- Phase 2 (reorder reminders and follow-ups). The table exists so data can be added later; Phase 1
-- writes nothing here and runs no reminder logic.
create table if not exists reminders (
  id           bigint generated always as identity primary key,
  business_id  text not null references businesses(business_id) on delete cascade,
  session_id   text,
  sku          text,
  kind         text not null default 'reorder' check (kind in ('reorder', 'follow_up')),
  due_at       timestamptz,
  status       text not null default 'pending' check (status in ('pending', 'sent', 'cancelled')),
  created_at   timestamptz not null default now()
);

-- ---------------------------------------------------------------- Row Level Security
-- Enabled with no policies: default deny for anon/authenticated. service_role bypasses RLS.
alter table businesses       enable row level security;
alter table products         enable row level security;
alter table faqs             enable row level security;
alter table delivery_zones   enable row level security;
alter table conversations    enable row level security;
alter table messages         enable row level security;
alter table simulated_orders enable row level security;
alter table handovers        enable row level security;
alter table reminders        enable row level security;
