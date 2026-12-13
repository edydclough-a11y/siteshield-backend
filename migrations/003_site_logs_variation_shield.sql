-- SiteShield Pro: site_logs + variation shield (Mario directive 2026-12-13)
-- Adapted to existing live schema: projects table already exists, so contract
-- fields are added if missing instead of recreating the table.
create extension if not exists "uuid-ossp";

alter table projects add column if not exists client_name text;
alter table projects add column if not exists contract_type text
  check (contract_type in ('JCT_SBC','JCT_DB','NEC4_ECC','BESPOKE')) default 'JCT_DB';

create table if not exists site_logs (
  id uuid primary key default uuid_generate_v4(),
  project_id uuid references projects(id) on delete cascade not null,
  raw_transcript text not null,
  cleaned_english_entry text not null,
  weather_delay_hours numeric(4,2) default 0,
  labour_count integer default 0,
  is_variation_trigger boolean default false,
  contract_clause_ref text, -- e.g. "NEC4 Clause 60.1(1) - Instruction changing Scope"
  estimated_cost_impact numeric(10,2) default 0,
  commercial_notice_draft text,
  status text check (status in ('DRAFT','VERIFIED','ISSUED')) default 'DRAFT',
  created_at timestamptz default now()
);

alter table site_logs enable row level security;

-- Backend uses secret key (bypasses RLS); policy below is for direct
-- authenticated access once per-user auth lands. Guarded for re-runs.
do $$ begin
  create policy "Users manage own site logs" on site_logs
    for all using (project_id in (select id from projects where user_id = auth.uid()));
exception when duplicate_object then null; end $$;
