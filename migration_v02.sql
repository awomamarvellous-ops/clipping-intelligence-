-- Clip Intelligence v0.2 migration. Additive: run AFTER schema.sql (v0.1). Safe on existing data.

-- Videos: record where metadata came from. Existing rows came from the YouTube API.
alter table videos add column if not exists channel_name text;
alter table videos add column if not exists metadata_source text not null default 'youtube_api'
  check (metadata_source in ('youtube_api','oembed','manual'));
-- videos.status is now legacy: readiness is computed per user from transcripts (they are private).

-- Transcripts become private to the user who added them.
alter table transcripts add column if not exists user_id uuid references auth.users(id) on delete cascade;
alter table transcripts add column if not exists provenance jsonb not null default '{}';
update transcripts t set user_id = (
  select p.owner_id from project_videos pv join projects p on p.id = pv.project_id
  where pv.video_id = t.video_id limit 1) where t.user_id is null;
create index if not exists transcripts_user_video on transcripts (user_id, video_id);

create table if not exists telegram_links (
  tg_user_id bigint primary key,
  user_id uuid not null references auth.users(id) on delete cascade,
  chat_id bigint not null,
  state jsonb not null default '{}',
  prefs jsonb not null default '{}',
  created_at timestamptz not null default now()
);

create table if not exists link_tokens (
  token_hash text primary key,          -- sha256 of the token; the token itself is never stored
  user_id uuid not null references auth.users(id) on delete cascade,
  expires_at timestamptz not null,
  used_at timestamptz,
  created_at timestamptz not null default now()
);

create table if not exists analysis_jobs (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  project_id uuid references projects(id) on delete set null,
  video_id uuid not null references videos(id) on delete cascade,
  kind text not null default 'transcript_audit',
  status text not null default 'received' check (status in
    ('received','validating','waiting_for_transcript','queued','analysing','completed','failed')),
  error text,
  created_at timestamptz not null default now(),
  started_at timestamptz,
  finished_at timestamptz
);
create index if not exists jobs_user on analysis_jobs (user_id, created_at desc);

create table if not exists analysis_results (
  id uuid primary key default gen_random_uuid(),
  job_id uuid not null unique references analysis_jobs(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  video_id uuid not null references videos(id) on delete cascade,
  engine text not null, engine_version text not null,
  payload jsonb not null,
  created_at timestamptz not null default now()
);

-- Filled by the intelligence engine in a later version. Structure only for now.
create table if not exists clip_recommendations (
  id uuid primary key default gen_random_uuid(),
  result_id uuid not null references analysis_results(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  video_id uuid not null references videos(id) on delete cascade,
  start_seconds numeric(10,3) not null, end_seconds numeric(10,3) not null,
  title text, hook text, rationale text, scores jsonb not null default '{}',
  timestamp_confidence text check (timestamp_confidence in ('high','medium','low')),
  timestamp_verified boolean not null default false,   -- true only after checking real source media
  created_at timestamptz not null default now(),
  check (end_seconds > start_seconds)
);

create table if not exists editorial_decisions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  clip_id uuid not null references clip_recommendations(id) on delete cascade,
  decision text not null check (decision in ('selected','rejected','maybe')),
  note text, created_at timestamptz not null default now()
);

create table if not exists compilations (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  project_id uuid references projects(id) on delete cascade,
  name text not null,
  structure text not null default 'thematic' check (structure in ('thematic','contrasting','narrative')),
  created_at timestamptz not null default now()
);

create table if not exists compilation_items (
  id uuid primary key default gen_random_uuid(),
  compilation_id uuid not null references compilations(id) on delete cascade,
  clip_id uuid not null references clip_recommendations(id) on delete cascade,
  position integer not null, note text
);

-- Deny-by-default: the browser never talks to these tables directly. Only the backend (server key) does.
alter table telegram_links enable row level security;
alter table link_tokens enable row level security;
alter table analysis_jobs enable row level security;
alter table analysis_results enable row level security;
alter table clip_recommendations enable row level security;
alter table editorial_decisions enable row level security;
alter table compilations enable row level security;
alter table compilation_items enable row level security;
alter table transcripts enable row level security;
alter table videos enable row level security;
alter table project_videos enable row level security;
alter table creators enable row level security;
alter table moments enable row level security;
