# Clip Intelligence: operations runbook

## 1. How it works (one paragraph)
One Python server (FastAPI) serves the website and API, runs the Telegram bot (polling or webhook) and runs a background
worker. Supabase holds all data and logins. Gemini (optionally Claude) does transcription and clip finding.
The database is the job queue, so a restart or sleep never loses work.

## 2. Environment variables
See `.env.example` (every variable is documented there). Required: SUPABASE_URL, SUPABASE_ANON_KEY, SUPABASE_SECRET_KEY.
Strongly recommended: ALLOWED_EMAILS, ADMIN_EMAILS, LOG_FORMAT=json, GEMINI_API_KEY, LLM_MONTHLY_BUDGET_USD=0.

## 3. Deploying and upgrading
1. Read the version's README. 2. Supabase SQL editor: run any new `migration_vNN.sql` (all are repeatable).
3. Deploy. 4. Check `/readyz` returns ok, and `/health` shows `"database": "ok"`.
5. Send `/aicheck` in Telegram. 6. Paste one public video as a smoke test.
**Order matters:** migrate first, then deploy. A new version refuses to report healthy if the schema is behind.
**Rollback:** redeploy the previous version (Render keeps previous deploys). Migrations are additive, so older code keeps working.

## 4. Monitoring
| Check | URL | Meaning |
|---|---|---|
| Liveness | `/healthz` | process is up (no database call) |
| Readiness | `/readyz` | database reachable AND worker thread alive. 503 = not ready |
| Detail | `/health` | version, database problems, worker, AI roles, open registration flag |
| Metrics | `/metrics` | Prometheus text, needs `Authorization: Bearer METRICS_TOKEN` |
| Operator | `/admin/status`, Telegram `/status` | jobs by status, oldest queued job, 24h failures, AI spend |
Point an uptime monitor at `/readyz`. Set `LOG_FORMAT=json`; every request has an `X-Request-ID` and every user-facing error
shows a `ref xxxxxx` that is searchable in the logs. Secrets are redacted from logs by a filter.

## 5. Incident playbooks
- **Bot silent:** `/readyz`. Worker dead -> restart. Logs say "Another instance is polling": two copies are running;
  stop the old one. Free hosting sleeping -> open the website once, or use webhook mode / an always-on plan.
- **Jobs stuck "Queued":** `/admin/status` -> oldest_queued_seconds. The worker re-checks the database every 15s and recovers
  jobs with no heartbeat for STUCK_JOB_MINUTES (default 20) automatically, retrying up to MAX_JOB_ATTEMPTS.
- **"AI quota used up":** free-tier daily cap. Wait, or enable billing and raise LLM_MONTHLY_BUDGET_USD deliberately.
- **Database "permission denied" / 403:** run `fix_permissions.sql`. **"Invalid API key":** wrong SUPABASE_SECRET_KEY.
- **A key or bot token leaked:** rotate immediately (Supabase API keys / @BotFather `/revoke` / Google AI Studio), update the
  environment variable, redeploy. Then search logs for the old value.
- **Abuse / unexpected spend:** set ALLOWED_EMAILS, lower MAX_JOBS_PER_USER_PER_DAY, keep LLM_MONTHLY_BUDGET_USD=0, turn off sign-ups in Supabase.

## 6. Backups and recovery (read this)
The app never stores video, only transcripts, analysis and your decisions. I could not verify Supabase's current backup policy
for the plan you use. Do not assume backups exist. Minimum safe practice: (a) check your Supabase plan's backup settings;
(b) take a periodic `pg_dump` of the project (Supabase gives the connection string); (c) users can download their own data
at any time (website: Your data -> Download, `GET /me/export`). To restore, re-run the migrations on a fresh project and restore the dump.

## 7. Data handling
Stored per user: projects, videos (shared public metadata), transcripts (private per user), analysis, clips, decisions, link to Telegram.
Transcripts are derived from third-party content: treat them as private working material, not for redistribution.
Delete a reel or project (cascades to your analysis), erase everything (`DELETE /me?confirm=DELETE`, website: Your data -> Erase).
AI usage rows are kept for the cost log but anonymised on erase. Prompts containing transcript text are sent to the AI provider
you configured; check their data terms for the tier you use (not verified for the Gemini free tier).

## 8. Capacity and limits
Designed for one server process and a handful of users. Defaults: 20 analyses/user/day, 5 active, videos up to 180 minutes,
300 requests/min per IP, 120/min per user. Rate limits and the login cache are in memory (per process). More instances need a shared limiter.
AI transcription of a 1-hour video is roughly 360K tokens; the free tier counts at most 8 hours of YouTube per day.

## 9. Production readiness scorecard (honest)
| Area | Status |
|---|---|
| Access control (allowlist, per-user quotas, admin) | Built and tested. You must set ALLOWED_EMAILS |
| Job reliability (DB queue, heartbeat, sweeper, retry/backoff) | Built and tested with simulated crashes |
| Security headers, body/rate limits, redaction | Built and tested |
| Observability (JSON logs, request ids, health, metrics) | Built and tested |
| Data lifecycle (delete, export, erase) | Built and tested |
| Reproducible builds, CI, blueprint | Provided. CI runs only once you add it to GitHub |
| Real-infrastructure verification | NOT done: never run against real Supabase/Telegram/Gemini by me |
| Load/soak testing, penetration test | NOT done |
| Backups, alerting accounts, uptime monitor | YOUR decision/setup (section 6, section 4) |
| High availability (no sleeping, no single process) | Needs paid always-on hosting: your decision |
