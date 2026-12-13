-- SiteShield Pro Sprint 3: public RAMS audit leads + partner API keys
-- (2026-12-13). Apply in the Supabase SQL editor (or psql) once; the
-- backend degrades gracefully until then (lead_saved=false on the
-- public audit, partner keys rejected 401, X-API-Key unaffected).
--
-- rams_leads: one row per POST /api/v1/public/audit-rams call, for
-- founder follow-up. partner_api_keys: X-SiteShield-Key credentials
-- for POST /api/v1/process-log and /api/v1/audit-rams — only the
-- SHA-256 hex hash of each key is stored, never the key itself.
--
-- Provision a partner key (generate a long random key, hand it to the
-- partner once, store only its hash):
--   insert into partner_api_keys (key_hash, partner_name, rate_limit_per_day)
--   values (encode(digest('<the-partner-key>', 'sha256'), 'hex'),
--           'Partner Name', 100);
-- Revoke by setting active = false (or deleting the row).
create extension if not exists pgcrypto;

create table if not exists rams_leads (
  id uuid primary key default gen_random_uuid(),
  email text not null,
  company text,
  activity_title text,
  score int,
  gaps_count int,
  created_at timestamptz default now()
);

create table if not exists partner_api_keys (
  id uuid primary key default gen_random_uuid(),
  key_hash text unique not null,
  partner_name text,
  rate_limit_per_day int default 100,
  requests_today int default 0,
  last_reset date default current_date,
  active bool default true,
  created_at timestamptz default now()
);

-- RLS on, no public policies: anon/authenticated roles get nothing.
-- The backend connects with the secret (service_role) key, which
-- bypasses RLS, so lead inserts and partner-key checks still work.
alter table rams_leads enable row level security;
alter table partner_api_keys enable row level security;
