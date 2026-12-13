-- Clip Intelligence v0.3 migration: permissions audit + integrity. Idempotent. Run AFTER migration_v02.sql.
-- (migration_v02.sql is also safe to run again if a table or column is missing.)

-- 0. The server's key (service_role) must keep full access. Explicit, in case defaults differ per project.
grant usage on schema public to service_role;
grant all on all tables in schema public to service_role;
grant all on all sequences in schema public to service_role;
alter default privileges in schema public grant all on tables to service_role;
alter default privileges in schema public grant all on sequences to service_role;

-- 1. The browser never queries these tables (it only uses Supabase for sign-in); the backend uses the
--    secret key. So the public roles get NO table access at all: defence in depth on top of RLS.
revoke all on all tables in schema public from anon, authenticated;
revoke all on all sequences in schema public from anon, authenticated;
alter default privileges in schema public revoke all on tables from anon, authenticated;

-- 2. RLS on everywhere, including tables from v0.1 (safe to repeat).
do $$ declare t text; begin
  for t in select tablename from pg_tables where schemaname = 'public' loop
    execute format('alter table public.%I enable row level security', t);
  end loop;
end $$;

-- 3. At most one active analysis job per user and video, enforced by the database (prevents double-tap races).
update analysis_jobs set status = 'failed', error = 'superseded duplicate', finished_at = now()
where id in (select id from (
  select id, row_number() over (partition by user_id, video_id order by created_at desc) rn
  from analysis_jobs where status in ('received','validating','waiting_for_transcript','queued','analysing')) x
  where rn > 1);
create unique index if not exists one_active_job_per_video on analysis_jobs (user_id, video_id)
  where status in ('received','validating','waiting_for_transcript','queued','analysing');

create index if not exists link_tokens_user on link_tokens (user_id, expires_at);
create index if not exists telegram_links_user on telegram_links (user_id);

-- 4. VERIFY (run these separately, read the output):
--   a) every table should show rowsecurity = true:
--        select tablename, rowsecurity from pg_tables where schemaname = 'public' order by 1;
--   b) this should return ZERO rows (no table access for public roles):
--        select table_name, grantee, privilege_type from information_schema.role_table_grants
--        where table_schema = 'public' and grantee in ('anon','authenticated');
