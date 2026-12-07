-- SiteShield Supabase schema — AS APPLIED to project lnbndxawnxcvgootbgbm
-- on 2026-12-07 (Supabase SQL Editor).
--
-- Mario's project already contained his earlier schema, which is kept
-- untouched:
--   projects    (id uuid, user_id uuid, project_name, project_code,
--                address, client_name, created_at)
--   daily_logs  (id uuid, project_id uuid, user_id uuid, log_date,
--                weather_summary, headcount, raw_transcript,
--                original_language, formatted_english_summary, created_at)
--   profiles    (id uuid, full_name, job_title, company_name,
--                preferred_language, ambient_listener_enabled, created_at)
--   snags       (id uuid, project_id uuid, plot_or_location,
--                trade_assigned, description, severity, media_url,
--                status, created_at)
--   variations  (id uuid, project_id uuid, title, description,
--                delay_hours, cost_impact_flag, estimated_cost, status,
--                created_at)
--
-- The statements below are exactly what was run to add the ingest tables
-- alongside them. Note site_records.project_id is uuid to match the
-- existing projects.id (an earlier text version failed with SQLSTATE
-- 42804 and was corrected before applying).

create extension if not exists "pgcrypto";

-- ---------------------------------------------------------------------------
-- site_records: one row per ingested site note / voice note
-- ---------------------------------------------------------------------------
create table if not exists public.site_records (
    id               uuid primary key default gen_random_uuid(),
    user_id          text not null,
    project_id       uuid not null references public.projects(id) on delete cascade,
    title            text,
    raw_text         text not null,
    source           text,
    category         text not null check (category in
                        ('safety','defect','quality','progress','environmental','general')),
    confidence       double precision not null default 0,
    matched_keywords jsonb not null default '[]'::jsonb,
    status           text not null default 'new' check (status in
                        ('new','reviewed','actioned','closed')),
    language         text,
    transcript       text,
    translation      text,
    created_at       timestamptz not null default now(),
    updated_at       timestamptz not null default now()
);

create index if not exists idx_site_records_project  on public.site_records(project_id);
create index if not exists idx_site_records_category on public.site_records(category);
create index if not exists idx_site_records_status   on public.site_records(status);
create index if not exists idx_site_records_created  on public.site_records(created_at desc);
create index if not exists idx_site_records_user     on public.site_records(user_id);

-- ---------------------------------------------------------------------------
-- attachments: photos / files / audio linked to a record
-- ---------------------------------------------------------------------------
create table if not exists public.attachments (
    id           uuid primary key default gen_random_uuid(),
    record_id    uuid not null references public.site_records(id) on delete cascade,
    filename     text not null,
    content_type text,
    size_bytes   bigint,
    storage_path text not null,
    created_at   timestamptz not null default now()
);

create index if not exists idx_attachments_record on public.attachments(record_id);

-- ---------------------------------------------------------------------------
-- updated_at trigger
-- ---------------------------------------------------------------------------
create or replace function public.set_updated_at()
returns trigger
language plpgsql
as $$
begin
    new.updated_at = now();
    return new;
end;
$$;

drop trigger if exists trg_site_records_updated_at on public.site_records;
create trigger trg_site_records_updated_at
    before update on public.site_records
    for each row execute function public.set_updated_at();

-- ---------------------------------------------------------------------------
-- Row Level Security
--
-- The FastAPI backend connects with the service_role key, which bypasses
-- RLS. That is the intended production path: the Flutter app NEVER talks
-- to Supabase directly; it talks to the FastAPI API, which enforces the
-- X-API-Key check. RLS is still enabled below as defence-in-depth so that
-- if the anon key is ever used client-side, tables are not world-readable.
-- No anon/authenticated policies are created on purpose: with RLS enabled
-- and no policies, anon and authenticated roles can read/write nothing.
-- ---------------------------------------------------------------------------
alter table public.site_records enable row level security;
alter table public.attachments  enable row level security;

-- ---------------------------------------------------------------------------
-- Storage bucket for attachments (private).
-- ---------------------------------------------------------------------------
insert into storage.buckets (id, name, public)
values ('site-attachments', 'site-attachments', false)
on conflict (id) do nothing;

-- ---------------------------------------------------------------------------
-- v1.1 additions (2026-12-07): snag workflow, variations, search support.
-- Safe to run on the live project: indexes only, no column changes.
-- The variations table already exists in Mario's schema; the backend now
-- exposes it via /variations. Snag workflow statuses used by the API:
-- open, in_progress, ready_for_inspection, closed, rejected.
-- ---------------------------------------------------------------------------
create index if not exists idx_snags_project_status on public.snags (project_id, status);
create index if not exists idx_variations_project_status on public.variations (project_id, status);
create index if not exists idx_site_records_project_created on public.site_records (project_id, created_at desc);
-- Optional: faster ?q= free-text search (requires the pg_trgm extension).
-- create extension if not exists pg_trgm;
-- create index if not exists idx_site_records_text_trgm on public.site_records using gin (raw_text gin_trgm_ops);
