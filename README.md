# Clip Intelligence v0.5: production hardening

Paste a public YouTube link (Telegram or website). The server transcribes it with Gemini, finds clip candidates
with a small team of AI agents, checks every timestamp and score in code, and messages you when it's done.
No transcript upload needed (upload is still the fallback). Built on v0.3.1; nothing removed.

## v0.5: production hardening (read RUNBOOK.md and SECURITY.md)
What was missing for production, found by auditing v0.4.2, and what changed:
- **Anyone could sign up and spend your AI quota.** Now: `ALLOWED_EMAILS` allowlist (also re-checked on every Telegram message),
  per-user caps (20 analyses/day, 5 active, videos up to 180 min, project/video caps), per-IP and per-user rate limits.
- **Jobs lived in memory.** Now the database is the queue, with heartbeats, a stuck-job sweeper, automatic retry with a growing
  delay for temporary AI errors, atomic claims (several workers or instances can't run a job twice), restart recovery.
- **No way to delete or export.** Now: delete reel/project (website + Telegram, with confirmation), download my data, erase my data.
- **Security/ops:** security headers + CSP, request size limit, auth-token cache, `/healthz` `/readyz` `/health` `/metrics`,
  JSON logs with request ids, operator `/status` in Telegram and `/admin/status`, Telegram rate-limit handling, per-user locking,
  schema-version tracking, pinned dependencies (from your known-good Render build), Render blueprint, CI file, runbook.

### Upgrade steps (in this order; details in RUNBOOK.md)
1. Supabase SQL editor: run `migration_v05.sql`.
2. Render environment: set `ALLOWED_EMAILS` to YOUR email (comma-separate more), `ADMIN_EMAILS` to your email, `LOG_FORMAT=json`.
   Optional: `ADMIN_TELEGRAM_IDS` (send `/whoami` to the bot), `METRICS_TOKEN` (16+ random characters).
   **Check your email is spelled right before saving, or you lock yourself out.**
3. Replace all files (keep your variables) and redeploy. Dependencies are now exactly pinned (`requirements.txt` + `constraints.txt`).
4. Open `/readyz`: expect `"ok": true`. If it says problems, `/health` lists them.
5. **Re-link Telegram once:** website -> Link Telegram -> tap the link. (Links made before v0.5 don't carry your email, so with an allowlist set the bot asks you to re-link.)
6. In Supabase (Authentication settings) also turn off "allow new users to sign up" so strangers can't even create accounts. (Setting name may differ: check the dashboard.)
7. Optional: put `ci.yml` at `.github/workflows/ci.yml` in your GitHub repo so tests run on every push.

### Is it "production grade"? (honest answer)
The code is now built and tested to production standards for a small deployment. Real production also needs things I cannot
do or verify for you: always-on hosting (free services sleep), backups you have verified, an uptime monitor/alerts, and
testing against real traffic. The scorecard in RUNBOOK.md section 9 lists each item as built, not done, or your decision.

## v0.4.2 fix (from your first real report)
Transcription worked, but the report said "timestamps not usable" and no clips. Causes found in the numbers you sent:
the AI answered some slices in mixed time styles and I guessed the style from the first segment, so 195 of 405
segments were silently thrown away (leaving a 395s hole); a clamping bug also created a zero-length segment, and the
safety check let ONE bad segment block ALL clip finding.
Fixed: each slice is now read both ways and the better fit wins; a slice that is mostly unusable is retried once with a
stricter time instruction; impossible segments are removed instead of blocking everything; AI transcripts are
sorted and de-overlapped; the report says exactly what each slice did.
Also: "no clips" now always says why (a funnel line: proposed, valid, scored, shown, plus the best score), and when
nothing clears the quality bar of 60 the closest few (45 or more) are shown, clearly marked "below the quality bar".
No database change needed.

## v0.4.1 hotfix (from your first real run)
`/aicheck` passed but a real link failed with "The AI's transcript had an unexpected format". The reply had a shape my
code didn't expect. Fixed: the reader now accepts a bare list, other key names (transcript, captions, ...), nested
objects, alternate field names (start_time, content, ...) and start-only timestamps; a wrong shape is retried once with
the exact shape requested; if it still fails the message names the shape (never the content) and the server log keeps a
redacted excerpt. The "Retry auto" button now really re-queues a waiting job. No database change needed.

## What's new in v0.4
- **Automatic transcription:** Gemini watches the public YouTube link itself in 10-minute slices (an official Google
  feature; we never download video). Times are shifted to the whole video and sanity-checked.
- **Agent team:** Scout (finds candidates) -> Judge (scores 7 weighted dimensions; the total is computed in code,
  not by the AI) -> Hook writer (optional hook + title, rejected if it invents numbers). Quotes (first/last words)
  come from the transcript, never from the AI. Fewer, better clips: below a score of 60 you get nothing.
- **Telegram:** cut cards with timecodes, one-tap "Check start / Check end" links that open the video at that moment,
  Select / Reject, copyable timestamps, a Library, an auto-process switch, and `/aicheck` to test your key.
- **Website:** clip cards on the report page, Clip library page, Copy timestamps, auto-start checkbox, live status.
- **Cost guard:** every AI call is logged (tokens, cost). Paid AI is blocked unless LLM_MONTHLY_BUDGET_USD > 0.
- **Swappable AI:** one setting per agent role (AGENT_JUDGE=anthropic:claude-sonnet-5-5 etc). Transcribe stays on Gemini.

## Upgrade steps (in this order)
1. Supabase SQL editor: run `migration_v04.sql` (safe to repeat).
2. Get a free key: aistudio.google.com/apikey (sign in, "Create API key"). No billing needed for the free tier.
3. Render > Environment: add `GEMINI_API_KEY` = that key. Leave `GEMINI_TIER=free` and `LLM_MONTHLY_BUDGET_USD=0`.
   Optional: `GEMINI_MODEL` (default gemini-3.5-flash-lite). Keep your existing variables. Redeploy.
4. Telegram: send `/aicheck`. You want a green check. If it says FAILED, the message names the cause.
5. Paste a PUBLIC YouTube link to the bot. Wait for the notification.
6. Check /health: it lists your configured AI roles.

## Honest limits (read these)
- **Public videos only.** Private and unlisted videos can't be read by Gemini. The bot says so and falls back to
  "upload a transcript" (the fallback still works and auto-resumes).
- **AI transcripts are approximate:** wording may differ slightly and timestamps can be off by seconds. Every cut is
  marked `low` confidence and unverified; cuts from your own .srt/.vtt are `medium`. Nothing is ever `high`
  because that needs checking against real media. Use the Check start / Check end links before you edit.
- **Free tier:** Google's docs say the YouTube feature is a free preview and that the free tier allows up to 8 hours of
  YouTube video per day; pricing and limits "are likely to change". Request-per-minute/day limits for your model
  aren't something I could confirm. Daily quota exhaustion shows as a clear message, never a silent failure.
- Google's docs label the `generateContent` API "legacy" (the newer one is the Interactions API). It works today; if
  Google retires it, only `llm.py` needs updating.
- Free-tier data handling: I did not verify whether Google may use free-tier prompts to improve its products. Check
  their terms before sending anything you consider sensitive. (Public videos only, so low risk.)
- Clip quality is only as good as the model. My tests prove the logic with a scripted fake AI; they cannot prove
  the real model picks good clips. Judge it on your first real videos.

## Costs (estimates; assumptions: 1 hour video, about 100 tokens/second of video for transcription)
| Setup | Per 1-hour video | Notes |
|---|---|---|
| Gemini free tier | $0 | capped by Google's free limits (8 h of YouTube video/day) |
| Gemini 3.5 Flash-Lite paid | about $0.15 to $0.20 | most of it is transcription (about 360K input tokens) |
| Claude Haiku 5.5 for scout/judge/hook only | about $0.01 for those steps | transcription stays on Gemini |
| Claude Sonnet 5.5 for the judge only | roughly $0.10 for that step | best judging quality |
Prices used: Haiku 5.5 $0.10/$0.50, Sonnet 5.5 $2/$10, Gemini 3.5 Flash-Lite $0.30/$2.50 per million tokens
(input/output), as published when I looked. Hosting stays $0 on Render free (it sleeps when idle).

## Files
main.py service.py bot.py ui.py tg.py pipeline.py jobs.py selfcheck.py db.py youtube.py transcript.py ratelimit.py
**llm.py** (providers, cost guard) **transcribe.py** (auto transcripts) **agents.py** (Scout/Judge/Hook)
index.html app.js style.css manifest.json icon.svg
schema.sql migration_v02.sql migration_v03.sql **migration_v04.sql** fix_permissions.sql
test_v02.py test_v03.py test_v031.py **test_v04.py** test_v041.py test_v042.py test_v05.py AUDIT_v0.2.md access.py obs.py constraints.txt render.yaml ci.yml RUNBOOK.md SECURITY.md migration_v05.sql

## Verified vs NOT verified
Verified by 270 automated tests (269 passed, 1 skipped: it needs FastAPI): request shapes for Gemini/Anthropic,
error classification and retries, transcription slicing and timestamp normalisation, agent validation and scoring,
the full link-to-clips flow, fallbacks, budget guard, decisions/library, authorization and isolation, Telegram
screens (button limits, escaping), config checks.
NOT verified (no network here): any real Gemini or Anthropic call, real YouTube video reading, real Telegram, real
Supabase, main.py endpoints (syntax-checked), the migration SQL (never executed), the website in a browser,
and whether the REST field names I used (fileData, videoMetadata, startOffset) behave exactly as documented.
`/aicheck` and your first real link are the real tests. If anything fails, the message includes a ref code and
the reason; send me that text.
