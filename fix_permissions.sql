-- Fixes "403 Forbidden / permission denied" on tables for the server's secret key.
-- Safe to run more than once. Run in the Supabase SQL editor, then restart the app.

grant usage on schema public to service_role;
grant all on all tables in schema public to service_role;
grant all on all sequences in schema public to service_role;
alter default privileges in schema public grant all on tables to service_role;
alter default privileges in schema public grant all on sequences to service_role;

-- Check (run separately): every table below should list service_role with ALL the privileges.
-- select table_name, privilege_type from information_schema.role_table_grants
--   where table_schema = 'public' and grantee = 'service_role' order by 1, 2;
