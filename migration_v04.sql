-- Clip Intelligence v0.4 migration. Idempotent. Run AFTER migration_v02.sql and migration_v03.sql.

-- 1. New job status: transcribing (the AI is watching/transcribing the video)
do $$ declare r record; begin
  for r in select conname from pg_constraint
           where conrelid = 'public.analysis_jobs'::regclass and contype = 'c' and pg_get_constraintdef(oid) ilike '%status%' loop
    execute format('alter table analysis_jobs drop constraint %I', r.conname);
  end loop;
end $$;
alter table analysis_jobs add constraint analysis_jobs_status_check check (status in
  ('received','validating','waiting_for_transcript','queued','transcribing','analysing','completed','failed'));

drop index if exists one_active_job_per_video;
create unique index one_active_job_per_video on analysis_jobs (user_id, video_id)
  where status in ('received','validating','waiting_for_transcript','queued','transcribing','analysing');

-- 2. Transcripts can now come from the AI
do $$ declare r record; begin
  for r in select conname from pg_constraint
           where conrelid = 'public.transcripts'::regclass and contype = 'c' and pg_get_constraintdef(oid) ilike '%source%' loop
    execute format('alter table transcripts drop constraint %I', r.conname);
  end loop;
end $$;
alter table transcripts add constraint transcripts_source_check check (source in
  ('user_file','user_text','permitted_source','whisper','auto_llm'));

-- 3. Clip details (weaknesses, first/last words, excerpt) and decision lookups
alter table clip_recommendations add column if not exists details jsonb not null default '{}';
create index if not exists clips_user_video on clip_recommendations (user_id, video_id);
create index if not exists decisions_clip on editorial_decisions (clip_id, created_at desc);

-- 4. AI usage log: tokens and cost per call, used for the monthly budget cap
create table if not exists llm_usage (
  id uuid primary key default gen_random_uuid(),
  user_id uuid references auth.users(id) on delete set null,
  job_id uuid references analysis_jobs(id) on delete set null,
  role text not null, provider text not null, model text not null,
  tokens_in integer not null default 0, tokens_out integer not null default 0,
  cost_usd numeric(12,6) not null default 0,
  created_at timestamptz not null default now()
);
create index if not exists llm_usage_created on llm_usage (created_at);
alter table llm_usage enable row level security;

-- 5. Permissions: backend (service_role) full access; public roles none
grant usage on schema public to service_role;
grant all on all tables in schema public to service_role;
grant all on all sequences in schema public to service_role;
revoke all on all tables in schema public from anon, authenticated;
