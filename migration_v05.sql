-- Clip Intelligence v0.5 migration (production hardening). Idempotent. Run AFTER migration_v04.sql.

-- 1. Job reliability: attempts, heartbeat (is the worker alive?) and retry delay
alter table analysis_jobs add column if not exists attempts integer not null default 0;
alter table analysis_jobs add column if not exists heartbeat_at timestamptz;
alter table analysis_jobs add column if not exists run_after timestamptz;
create index if not exists jobs_runnable on analysis_jobs (status, created_at);

-- 2. Access control: remember which web account (email) a Telegram chat was linked from
alter table link_tokens add column if not exists email text;
alter table telegram_links add column if not exists email text;

-- 3. Schema version tracking: the app checks this at startup and in /health
create table if not exists schema_migrations (
  version text primary key,
  applied_at timestamptz not null default now()
);
insert into schema_migrations (version) values ('0.5') on conflict (version) do nothing;
alter table schema_migrations enable row level security;

-- 4. Retention helper (run manually or on a schedule): deletes spent and expired link codes older than a day
-- delete from link_tokens where created_at < now() - interval '1 day';

-- 5. Permissions: backend (service_role) full access; public roles none
grant usage on schema public to service_role;
grant all on all tables in schema public to service_role;
grant all on all sequences in schema public to service_role;
revoke all on all tables in schema public from anon, authenticated;
