# Security

## Controls
- **Authentication:** Supabase login; every API call verifies the token (cached 60s). Telegram access requires an explicit, expiring (10 min),
  single-use, hashed link code created from a signed-in web session. Telegram usernames are never used for access.
- **Authorization:** every data access goes through `service.py`, scoped to the signed-in user; other users' ids return "not found".
  Tables have row-level security on and no grants to public roles: only the server key can read data.
- **Allowlist:** `ALLOWED_EMAILS` limits who can use the app. It is also re-checked on every Telegram update.
- **Abuse limits:** per-IP and per-user rate limits, per-user daily/active analysis caps, video length cap, link-code caps,
  request size cap, monthly AI budget (default $0 for paid AI).
- **Web:** Content-Security-Policy (no inline scripts), X-Frame-Options DENY, nosniff, no-referrer, HSTS, no-store caching.
  All dynamic text is HTML-escaped (website and Telegram). Uploaded files: type, size and encoding checked.
- **Secrets:** server-side only. Logs and error messages pass through a redaction filter (bot tokens, Supabase keys, JWTs, Google/Anthropic keys).
  The Google key travels in a header, never in a URL. `.env` is never committed (CI scans for secret-looking strings).
- **AI safety:** model output is untrusted. Timestamps, scores and quotes are validated and computed in code; hooks cannot introduce numbers
  the clip does not contain; transcript text cannot change scoring rules (tested).
- **Telegram webhook:** secret-token header compared in constant time; private chats only (groups ignored).

## Not covered (be aware)
No penetration test. In-memory rate limits reset on restart and are per process. A revoked login token stays valid for up to 60 seconds.
Telegram messages are not end-to-end encrypted. Transcripts are sent to your AI provider.

## Reporting a vulnerability
Tell the owner privately (not in a public chat or issue). Rotate any key you suspect is exposed first.
