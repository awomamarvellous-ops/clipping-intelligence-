"""Configuration and database self-check, plus human-readable error mapping.
Run `python selfcheck.py` any time something misbehaves: it names the exact problem."""
import base64
import json
import os
import secrets

TABLES = ["projects", "creators", "videos", "project_videos", "transcripts", "moments", "telegram_links",
          "link_tokens", "analysis_jobs", "analysis_results", "clip_recommendations", "editorial_decisions",
          "compilations", "compilation_items"]
# columns that migration_v02.sql added; a missing one makes inserts fail
REQUIRED_COLUMNS = {"videos": "channel_name,metadata_source", "transcripts": "user_id,provenance"}


def key_role(key: str) -> str:
    """Identify what kind of Supabase key this is, without any network call."""
    key = (key or "").strip()
    if key.startswith("sb_secret_"):
        return "secret"
    if key.startswith("sb_publishable_"):
        return "publishable"
    parts = key.split(".")
    if len(parts) == 3:
        try:
            body = parts[1] + "=" * (-len(parts[1]) % 4)
            return str(json.loads(base64.urlsafe_b64decode(body)).get("role", "unknown"))
        except Exception:
            return "unknown"
    return "unknown"


def check_env(env) -> tuple[list[str], list[str]]:
    """Returns (problems that stop startup, warnings)."""
    problems, warnings = [], []
    url = (env.get("SUPABASE_URL") or "").strip()
    if not url.startswith("https://"):
        problems.append("SUPABASE_URL is missing or doesn't start with https:// (copy it from Supabase, Project Settings, API).")
    anon = (env.get("SUPABASE_ANON_KEY") or "").strip()
    if not anon:
        problems.append("SUPABASE_ANON_KEY is missing (the website needs it to sign you in).")
    secret = (env.get("SUPABASE_SECRET_KEY") or env.get("SUPABASE_SERVICE_KEY") or "").strip()
    if not secret:
        problems.append("SUPABASE_SECRET_KEY is missing (the server needs the secret / service_role key).")
    elif key_role(secret) in ("anon", "publishable", "authenticated") or (anon and secret == anon):
        problems.append("SUPABASE_SECRET_KEY holds the public (anon/publishable) key. The server needs the SECRET key, "
                        "otherwise database writes are blocked and project creation fails.")
    if env.get("TELEGRAM_BOT_TOKEN"):
        if not env.get("TELEGRAM_BOT_USERNAME"):
            warnings.append("TELEGRAM_BOT_USERNAME is empty: the website's one-tap Telegram link won't work (the /link code will).")
        if (env.get("TELEGRAM_MODE") or "polling") == "webhook":
            if not (env.get("PUBLIC_URL") or "").startswith("https://") or not env.get("TELEGRAM_WEBHOOK_SECRET"):
                problems.append("TELEGRAM_MODE=webhook needs an https:// PUBLIC_URL and a TELEGRAM_WEBHOOK_SECRET.")
    pub = (env.get("PUBLIC_URL") or "").strip()
    if pub and not pub.startswith("https://"):
        warnings.append("PUBLIC_URL isn't https://, so the bot will hide its 'Open dashboard' button (Telegram rejects it).")
    return problems, warnings


def missing_tables(db) -> list[str]:
    """Names of tables/columns the app needs but the database doesn't have."""
    bad = []
    for t in TABLES:
        try:
            db.select(t, limit=1)
        except Exception:
            bad.append(t)
    for t, cols in REQUIRED_COLUMNS.items():
        if t in bad:
            continue
        try:
            db.select(t, limit=1, cols=cols)
        except Exception:
            bad.append(f"{t} (missing columns: {cols})")
    return bad


SETUP_MSG = ("The database isn't fully set up (a table or column is missing). In Supabase run migration_v02.sql "
             "and then migration_v03.sql, then try again.")
KEY_MSG = ("The server can't write to the database. Its Supabase key looks wrong: SUPABASE_SECRET_KEY must be the "
           "secret / service_role key, not the anon key.")


def friendly_db_error(exc) -> str | None:
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(s in text for s in ("does not exist", "pgrst205", "pgrst204", "could not find the", "schema cache", "42p01", "42703")):
        return SETUP_MSG
    if any(s in text for s in ("row-level security", "permission denied", "42501", "invalid api key", "jwt", "apikey")):
        return KEY_MSG
    return None


def describe_error(exc, ref=None) -> tuple[int, str]:
    """(http_status, message safe to show). Never leaks internals; always includes a reference for the logs."""
    ref = ref or secrets.token_hex(3)
    msg = friendly_db_error(exc)
    if msg:
        return 503, f"{msg} (ref {ref})"
    return 500, f"Something went wrong on our side. Try again in a moment. (ref {ref})"


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    problems, warnings = check_env(os.environ)
    for w in warnings:
        print("WARNING:", w)
    for p in problems:
        print("PROBLEM:", p)
    if problems:
        raise SystemExit(1)
    from supabase import create_client
    from db import SupabaseDB
    sec = os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_KEY")
    gaps = missing_tables(SupabaseDB(create_client(os.environ["SUPABASE_URL"], sec)))
    print("Database: OK" if not gaps else "Database INCOMPLETE:\n  - " + "\n  - ".join(gaps) + "\n" + SETUP_MSG)
    print("YouTube API key:", "set" if os.getenv("YOUTUBE_API_KEY") else "not set (zero-payment mode, fine)")
    print("Telegram bot:", "configured" if os.getenv("TELEGRAM_BOT_TOKEN") else "not configured")
