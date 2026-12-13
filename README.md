# Clip Intelligence v0.2: Telegram-first

One flat folder, one server. The Telegram bot (main interface) and the website (dashboard)
share one backend, one database and one set of authorization rules.

## Files
- main.py: web server (API, website files, Telegram webhook, background worker, bot startup)
- service.py: all business rules and ALL authorization checks (website and bot both use it)
- bot.py: Telegram logic (commands, buttons, uploads, linking, notifications)
- ui.py: the cinematic screens and inline keyboards (restyle everything here)
- tg.py: Telegram Bot API client (plain HTTPS)
- pipeline.py: transcript audit + timestamp validation; jobs.py: background worker
- youtube.py, transcript.py, db.py, ratelimit.py
- index.html, app.js, style.css, manifest.json, icon.svg: website (installable PWA)
- schema.sql (v0.1) then migration_v02.sql (v0.2, additive)
- test_v02.py: 62 tests

## Setup from an Android phone (all free)
1. Create the bot: in Telegram open @BotFather, send /newbot, pick a name and a username.
   Copy the token and the username.
2. Supabase (supabase.com, free): New project. SQL editor: run schema.sql, then migration_v02.sql.
   Authentication: enable email sign-in. Copy the project URL, the anon key and the secret key
   (new sb_secret_... key, or the legacy service_role key).
3. GitHub: upload this folder to a new PRIVATE repo (github.com in your phone browser, "Upload files").
4. Open the repo, Code, Codespaces, Create codespace. In its terminal:
   pip install -r requirements.txt
   cp .env.example .env     (then fill it in with the editor; never commit .env)
   python -m unittest test_v02
   uvicorn main:app --host 0.0.0.0 --port 8000
5. Codespaces Ports tab: set port 8000 to Public, copy the URL into PUBLIC_URL in .env, restart.
6. Website: open that URL, create an account, tap "Link Telegram", tap the button. Done.
   (Or send /link CODE to the bot.)
TELEGRAM_MODE=polling needs no public URL for the bot itself. YOUTUBE_API_KEY can stay empty.

## Zero-payment mode (no YouTube key)
Order: YouTube Data API (only if a key is set) -> YouTube oEmbed (public, key-free: title and channel,
no duration) -> manual. Anything not confirmed by YouTube is stored as `manual`, shown as
"unverified", and never filled in by guessing. Type `link | My title` to name a video yourself.
There is NO compliant free source of transcripts for arbitrary videos, so transcripts are always
uploaded or pasted by you (.srt / .vtt keep their timings; .txt is stored untimed).

## What works (tested with automated tests, see below)
- Account linking: expiring (10 min), single-use, hashed tokens; deep link or /link CODE;
  5 attempts per 10 min; the message holding the code is deleted
- Cinematic Telegram UI: edit-in-place screens, inline keyboards everywhere, pagination,
  status strips for Received, Validating, Waiting for transcript, Queued, Analysing, Completed, Failed
- Projects, many links per message, paste a link anywhere, duplicate-proof video storage
- Transcript upload/paste with validation; timings preserved; untimed stays untimed
- Background jobs, auto-start when a missing transcript arrives, notifications, history, settings
- Website: same data, Analyse button, job status, unverified badges, Link Telegram
- Rate limits (bot, link attempts, API), per-user data isolation, groups ignored

## NOT implemented (honest list)
- Moment detection, hooks, titles, scoring, multi-video compilations: NOT built. v0.2 analysis is a
  "transcript audit" (timing consistency, coverage, issues). It never produces clips and says so.
- Word-level timestamps, audio/video verification, boundary preview, manual boundary adjustment.
  Only segment-level validation/snapping exists (pipeline.validate_clip_bounds), not wired to the UI yet.
- Tables for clips, editorial decisions and compilations exist (migration) but nothing writes to them.
- Research Memory, exports (CSV/SRT/CapCut briefs), offline PWA.

## NOT verified in my environment (no network, no pip)
- Nothing was run against real Telegram or real Supabase.
- main.py (FastAPI) was only syntax-checked. The webhook-secret test was skipped. Run `python -m unittest test_v02`
  in Codespaces after installing: it will then run that test.
- SupabaseDB (the adapter) and supabase-py with new sb_secret_ keys are unverified. I found no
  confirmation either way. If you get "Invalid API key", use the legacy service_role key or upgrade supabase.
- YouTube oEmbed live responses and its terms of use. Check them before relying on it.
- The website in a browser (app.js passes a syntax check only).
- I used a thin httpx Telegram client instead of python-telegram-bot, because I could not install or
  run that library here. The Bot API is plain HTTPS; swapping later only touches tg.py.

## Changes from v0.1
- Empty or unreadable transcripts are now rejected with a clear message (v0.1 accepted some).
- Transcripts are private per user. videos.status is legacy; readiness is computed per user.
- Website uses `channel_name`; videos table gained `metadata_source`.

## Architecture
Telegram or website -> service.py (authorization) -> db.py (Supabase) ; analysis requests -> job queue
-> worker thread -> pipeline.py -> result stored -> bot notifies. Webhooks answer Telegram instantly and
process in the background. The Supabase secret key and bot token stay on the server; the browser only
gets the public anon key. All new tables have row-level security on with no public policies.

## Costs and free-tier limits (verify current numbers before relying on them)
All of this runs at $0: Telegram Bot API (free), Supabase free tier, GitHub Codespaces free allowance,
oEmbed. Expect: Codespaces stops when idle (the bot goes offline), Supabase free projects pause after
inactivity, free web hosts sleep (use polling on an always-on host or webhook mode; jobs are
re-queued on restart). YouTube API key: optional, free quota, search is costly (not used yet).
No paid AI is used because no AI analysis exists yet. When it does, I'll show costs first.
