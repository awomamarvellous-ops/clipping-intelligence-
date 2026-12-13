-- Clip Intelligence v0.1 schema. Run in Supabase SQL editor.
create extension if not exists "pgcrypto";

create table projects (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users(id) on delete cascade,
  name text not null,
  topic text,
  created_at timestamptz not null default now()
);

create table creators (
  id uuid primary key default gen_random_uuid(),
  youtube_channel_id text unique not null,
  name text not null,
  created_at timestamptz not null default now()
);

-- One row per YouTube video, shared across projects so analysis is never repeated.
create table videos (
  id uuid primary key default gen_random_uuid(),
  youtube_id text unique not null,
  creator_id uuid references creators(id),
  title text,
  url text not null,
  duration_seconds integer,
  published_at timestamptz,
  -- A video is never 'analysed' unless a transcript exists.
  status text not null default 'needs_transcript'
    check (status in ('needs_transcript','transcript_ready','analysed')),
  created_at timestamptz not null default now()
);

create table project_videos (
  project_id uuid not null references projects(id) on delete cascade,
  video_id uuid not null references videos(id) on delete cascade,
  added_at timestamptz not null default now(),
  primary key (project_id, video_id)
);

create table transcripts (
  id uuid primary key default gen_random_uuid(),
  video_id uuid not null references videos(id) on delete cascade,
  source text not null check (source in ('user_file','user_text','permitted_source','whisper')),
  timing text not null check (timing in ('none','segment','word')),
  segments jsonb not null,           -- [{start, end, text}] seconds, source-relative
  created_at timestamptz not null default now()
);
create index on transcripts (video_id);

-- Filled from v0.2 onward. Always keeps original video + source timestamps.
create table moments (
  id uuid primary key default gen_random_uuid(),
  video_id uuid not null references videos(id) on delete cascade,
  start_seconds numeric(10,3) not null,
  end_seconds numeric(10,3) not null,
  status text not null default 'candidate' check (status in ('candidate','selected','rejected')),
  data jsonb not null default '{}',
  created_at timestamptz not null default now()
);

alter table projects enable row level security;
create policy "own projects" on projects for all using (owner_id = auth.uid()) with check (owner_id = auth.uid());
