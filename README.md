# Clip Intelligence v0.3.1: repair and hardening release

v0.3 is an upgrade of v0.2 (baseline kept untouched). No v0.2 module was removed. Read AUDIT_v0.2.md first.

## v0.3.1 (found from your first real Render log)
- SECURITY: v0.3 logged the Telegram bot token in plain text (httpx INFO lines print full URLs). Fixed three ways:
  httpx logging silenced, a filter redacts tokens/keys in every log line and traceback, and values pasted into
  Render are cleaned of stray spaces/quotes. If you ever pasted those logs anywhere, revoke the token (@BotFather, /revoke).
- Your 403s: the secret key worked on the 8 new tables but was refused on the 6 original ones. v0.3 wrongly
  called that "missing tables". Now it says "permission denied" and points to fix_permissions.sql.
- /health re-checks the database every 30s, so fixing it shows up without a restart.
  It now lists `database_problems`.
- Run fix_permissions.sql in Supabase. It is also now step 0 of migration_v03.sql.

## What changed in v0.3
Fixed: post-linking Telegram failures (likely cause: unusable dashboard button), vague errors (now plain
language plus a reference code), timestamp parsing, unsafe startup, duplicate jobs, outdated website labels.
New: website Video analysis + report pages, "Analyse all ready", live job status, sign-out and clear sign-in
flow, `selfcheck.py`, database permissions migration, 110 tests (was 62).
Still NOT built: finding clips (moment detection), hooks, scoring, compilations, exports. Marked "soon".

## Upgrading from v0.2 (do in this order)
1. Supabase SQL editor: run migration_v02.sql again (safe to repeat; repairs missing tables/columns),
   then migration_v03.sql. Then run the two verify queries at the bottom of migration_v03.sql.
2. Replace your files with this folder (keep your .env). Add nothing new to .env.
3. `python selfcheck.py`: it must say "Database: OK".
4. `python -m unittest test_v02 test_v03 test_v031` then `uvicorn main:app --host 0.0.0.0 --port 8000`.
5. In Telegram send /start. If linking previously failed, send /link again from the website's new code.

## Files
main.py (server) · service.py (all rules + authorization) · bot.py · ui.py (cinematic screens) · tg.py ·
pipeline.py · jobs.py · selfcheck.py · db.py · youtube.py · transcript.py · ratelimit.py ·
index.html app.js style.css manifest.json icon.svg · schema.sql migration_v02.sql migration_v03.sql ·
test_v02.py test_v03.py test_v031.py · fix_permissions.sql · AUDIT_v0.2.md

## First-time setup (Android friendly)
Same as v0.2: @BotFather /newbot -> Supabase project (run schema.sql, migration_v02.sql, migration_v03.sql;
enable email sign-in) -> private GitHub repo -> Codespace -> copy .env.example to .env, fill it in ->
`python selfcheck.py` -> `uvicorn main:app --host 0.0.0.0 --port 8000`. Make port 8000 public and put that
https URL in PUBLIC_URL. SUPABASE_SECRET_KEY must be the secret / service_role key, never the anon key.
YOUTUBE_API_KEY stays optional (key-free mode uses oEmbed, then unverified manual titles).
Python 3.10 or newer.

## Verified vs not verified
Verified by automated tests in this environment (110 run, 109 passed, 1 skipped): all logic in service, bot,
ui, tg payloads, pipeline, selfcheck, parsing, authorization and isolation, regression of every audit item.
NOT verified (no network, no pip here): real Telegram delivery, real Supabase queries (SupabaseDB adapter),
main.py and its endpoints (syntax-checked only; the webhook-secret test is the 1 skip), sb_secret_ key
acceptance by supabase-py, oEmbed live behaviour, the website in a real browser, and migration SQL execution
(read carefully, never executed).

## Costs
Still $0: Telegram, Supabase free tier, Codespaces free allowance. No paid service added. Free-tier limits
(Codespaces idle stop, Supabase pause after inactivity) can take the bot offline; verify current terms.
