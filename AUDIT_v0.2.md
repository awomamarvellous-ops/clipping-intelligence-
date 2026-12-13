# Audit of v0.2 (done at the start of v0.3)

Method: read every file in the v0.2 baseline, grepped for risky patterns, then wrote a regression test for
each defect. I did NOT see your live errors, so "likely cause" means found by code review, not reproduced
against your Supabase or Telegram. If something still fails, run `python selfcheck.py` and send me the
output plus the "(ref xxxxxx)" code the app now shows with every error.

| # | Area | Defect found in v0.2 | Severity | Fix in v0.3 | Test |
|---|------|----------------------|----------|-------------|------|
| 1 | Telegram | "Open dashboard" button was built from PUBLIC_URL unchecked. Telegram rejects localhost/non-https URL buttons, which makes the whole Home screen fail to send, right after linking. Most likely cause of the post-link error. | High | URL validated (`ui.safe_url`); client retries without URL buttons if Telegram still refuses | UrlButtons, TelegramClient |
| 2 | Telegram | Messages without buttons sent an empty keyboard. Edits couldn't tell "clear buttons" from "leave alone". | Med | Send omits it; edits explicitly clear | TelegramClient |
| 3 | Telegram | One unparseable HTML message = no reply at all. | Med | Falls back to plain text | TelegramClient |
| 4 | Telegram | Generic error gave no clue. Missing tables or a wrong key looked like "something went wrong". | High | Plain-language setup/key messages + a ref code that is also in the logs | ErrorsReachTheUserUsefully |
| 5 | Database | Postgres returns timestamps Python <3.11 can't parse (e.g. 5-digit fractions, `+00`). Link-code expiry would crash on those. | High | `db.parse_ts` handles them; garbage is rejected, not crashed | TimestampParsing |
| 6 | Database | No startup check: a missing migration or the anon key in the secret slot (RLS then blocks every write) surfaced as vague failures, e.g. "can't create project". | High | `selfcheck.py` + startup check + `/health` shows `database: ok/incomplete` | Config |
| 7 | Startup | Missing .env gave a cryptic crash inside the Supabase library. | Med | Clear list of what is missing | Config |
| 8 | Website | Dashboard showed a raw error instead of "sign in" when logged out; sign-up with email confirmation silently did nothing; no sign-out; failed requests showed bare status codes. | Med | Rewritten flows with clear messages, header sign-in/out | node syntax check |
| 9 | Website | Outdated labels: "Arrives in v0.2/v0.4/v0.6" and unfinished sections looked live. Video analysis existed in Telegram but not in the website. | Med | Unbuilt sections marked "soon"; new Video analysis page + report page + Analyse all + live status refresh | HonestLabels |
| 10 | Copy | Welcome text said the bot "finds the moments worth clipping". Not true yet. | Med | Honest copy everywhere | HonestLabels |
| 11 | Database | Two quick taps could create two active jobs for one video. | Med | Unique partial index + race-safe code | Reliability |
| 12 | Performance | Listing a project downloaded every full transcript just to check readiness; Home did one query per project. | Low | Column-limited and batched queries | Reliability |
| 13 | Security | Unlimited link codes per user. | Low | Max 5 live codes | Reliability |
| 14 | Permissions | `anon`/`authenticated` roles kept default table grants although the browser never queries tables. | Med | migration_v03.sql revokes them (RLS stays on as a second layer) | MigrationFiles (text only) |

## Permissions model (as of v0.3)
Browser: Supabase Auth only. Backend: secret key, all data access, every query scoped by the signed-in user
in service.py. Tables: RLS on, no policies for public roles, no grants to anon/authenticated.
Verify after running migration_v03.sql with the two queries at the bottom of that file.

## Known open items (not fixed in v0.3)
- Concurrent button taps by the same Telegram user can race on the saved chat state (last write wins).
- Rate limits and the job queue are in memory: one server process only; a restart re-queues jobs but resets limits.
- No automatic cleanup of expired link tokens (they are capped, not deleted).
- Nothing here has run against real Telegram, Supabase or FastAPI (see README).
