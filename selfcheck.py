"""Configuration and database self-check, plus human-readable error mapping.
Run `python selfcheck.py` any time something misbehaves: it names the exact problem."""
import base64
import json
import logging
import os
import re
import secrets
import traceback

TABLES = ["projects", "creators", "videos", "project_videos", "transcripts", "moments", "telegram_links",
          "link_tokens", "llm_usage", "schema_migrations", "analysis_jobs", "analysis_results", "clip_recommendations", "editorial_decisions",
          "compilations", "compilation_items"]
# columns that migration_v02.sql added; a missing one makes inserts fail
EXPECTED_SCHEMA = "0.5"
REQUIRED_COLUMNS = {"videos": "channel_name,metadata_source", "transcripts": "user_id,provenance", "clip_recommendations": "details",
                    "analysis_jobs": "attempts,heartbeat_at,run_after", "telegram_links": "email", "link_tokens": "email"}


CLEAN_KEYS = ["SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_KEY", "YOUTUBE_API_KEY",
              "ALLOWED_EMAILS", "ADMIN_EMAILS", "ADMIN_TELEGRAM_IDS", "METRICS_TOKEN", "LOG_FORMAT", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_MODEL", "GEMINI_TIER", "LLM_PROVIDER", "LLM_MONTHLY_BUDGET_USD", "TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_USERNAME", "TELEGRAM_WEBHOOK_SECRET", "PUBLIC_URL", "TELEGRAM_MODE"]


def clean_env(env) -> None:
    """Strip spaces, newlines and wrapping quotes that sneak in when pasting values on a phone."""
    for k in CLEAN_KEYS:
        v = env.get(k)
        if v:
            env[k] = v.strip().strip("\"'").strip()


_SECRET_PATTERNS = [(re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}"), "bot<redacted>"),
                    (re.compile(r"sb_secret_[A-Za-z0-9_-]+"), "sb_secret_<redacted>"),
                    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "<google key redacted>"),
                    (re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"), "<anthropic key redacted>"),
                    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"), "<jwt redacted>")]


def redact(text: str) -> str:
    for pat, repl in _SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


class RedactFilter(logging.Filter):
    """Last line of defence: no log line may ever contain a bot token or key."""
    def filter(self, record):
        try:
            record.msg, record.args = redact(record.getMessage()), ()
            if record.exc_info:  # tracebacks are formatted later, so redact them here
                record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)))
                record.exc_info = None
        except Exception:
            pass
        return True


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
    try:
        budget = float(env.get("LLM_MONTHLY_BUDGET_USD") or 0)
        if budget < 0:
            raise ValueError
    except ValueError:
        budget = 0
        problems.append("LLM_MONTHLY_BUDGET_USD must be a number like 0 or 5.")
    provider = (env.get("LLM_PROVIDER") or ("gemini" if env.get("GEMINI_API_KEY") else "")).lower()
    if provider == "anthropic" and not env.get("ANTHROPIC_API_KEY"):
        problems.append("LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY.")
    if provider and provider not in ("gemini", "anthropic"):
        problems.append("LLM_PROVIDER must be gemini or anthropic.")
    if not env.get("GEMINI_API_KEY"):
        warnings.append("GEMINI_API_KEY is empty: automatic transcription and clip finding are OFF (links still work; "
                        "you upload transcripts by hand).")
    elif (env.get("GEMINI_TIER") or "free").lower() == "paid" and budget == 0:
        warnings.append("GEMINI_TIER=paid but LLM_MONTHLY_BUDGET_USD is 0: paid AI calls will be refused.")
    if provider == "anthropic" and budget == 0:
        warnings.append("Anthropic is billed, but LLM_MONTHLY_BUDGET_USD is 0: those calls will be refused until you raise it.")
    if not (env.get("ALLOWED_EMAILS") or "").strip():
        warnings.append("OPEN REGISTRATION: ALLOWED_EMAILS is empty, so anyone who signs up can use your AI quota. Set "
                        "ALLOWED_EMAILS=you@example.com (comma-separated) and/or turn off sign-ups in Supabase.")
    for key in ("MAX_JOBS_PER_USER_PER_DAY", "MAX_ACTIVE_JOBS_PER_USER", "MAX_VIDEO_MINUTES", "MAX_PROJECTS_PER_USER",
                "MAX_VIDEOS_PER_PROJECT", "STUCK_JOB_MINUTES", "MAX_JOB_ATTEMPTS"):
        v = (env.get(key) or "").strip()
        if v:
            try:
                if float(v) <= 0:
                    raise ValueError
            except ValueError:
                problems.append(f"{key} must be a positive number.")
    if (env.get("LOG_FORMAT") or "text").lower() not in ("text", "json"):
        problems.append("LOG_FORMAT must be text or json.")
    if (env.get("METRICS_TOKEN") or "") and len(env["METRICS_TOKEN"]) < 16:
        problems.append("METRICS_TOKEN is too short (use 16+ random characters) or leave it empty to disable /metrics.")
    pub = (env.get("PUBLIC_URL") or "").strip()
    if pub and not pub.startswith("https://"):
        warnings.append("PUBLIC_URL isn't https://, so the bot will hide its 'Open dashboard' button (Telegram rejects it).")
    return problems, warnings


def _is_permission(exc) -> bool:
    t = f"{type(exc).__name__}: {exc}".lower()
    return any(x in t for x in ("403", "forbidden", "permission denied", "42501", "row-level security"))


def missing_tables(db) -> list[str]:
    """Problems with tables/columns, each saying WHICH kind: 'permission denied' or 'missing'."""
    bad = []
    for t in TABLES:
        try:
            db.select(t, limit=1)
        except Exception as exc:
            bad.append(f"{t} (permission denied)" if _is_permission(exc) else f"{t} (missing)")
    broken = {g.split(" ")[0] for g in bad}
    for t, cols in REQUIRED_COLUMNS.items():
        if t in broken:
            continue
        try:
            db.select(t, limit=1, cols=cols)
        except Exception as exc:
            bad.append(f"{t} (permission denied)" if _is_permission(exc) else f"{t} (missing columns: {cols})")
    if "schema_migrations (missing)" not in bad and not any(g.startswith("schema_migrations") for g in bad):
        try:
            rows = db.select("schema_migrations", order="version", desc=True, limit=1)
            have = rows[0]["version"] if rows else "none"
            if have != EXPECTED_SCHEMA:
                bad.append(f"schema_migrations (database is at version {have}, code expects {EXPECTED_SCHEMA})")
        except Exception:
            pass
    return bad


def gap_advice(gaps) -> str:
    perm = [g for g in gaps if "permission denied" in g]
    miss = [g for g in gaps if "permission denied" not in g]
    out = []
    if perm:
        out.append(PERM_MSG)
    if miss:
        out.append(SETUP_MSG)
    return " ".join(out)


SETUP_MSG = ("The database isn't fully set up (a table, column or schema version is behind). In Supabase run the migrations "
             "in order (migration_v02.sql to migration_v05.sql), then try again.")
PERM_MSG = ("Your Supabase key is valid, but the database refuses it access to some tables. In Supabase run "
            "fix_permissions.sql, then restart the app. (Also make sure SUPABASE_SECRET_KEY is the secret key, not the anon key.)")
KEY_MSG = ("The server can't write to the database. Its Supabase key looks wrong: SUPABASE_SECRET_KEY must be the "
           "secret / service_role key, not the anon key.")


def friendly_db_error(exc) -> str | None:
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(s in text for s in ("does not exist", "pgrst205", "pgrst204", "could not find the", "schema cache", "42p01", "42703")):
        return SETUP_MSG
    if any(s in text for s in ("invalid api key", "invalid jwt", "jwt expired", "apikey")):
        return KEY_MSG
    if _is_permission(exc):
        return PERM_MSG
    return None


def describe_error(exc, ref=None) -> tuple[int, str]:
    """(http_status, message safe to show). Never leaks internals; always includes a reference for the logs."""
    ref = ref or secrets.token_hex(3)
    msg = friendly_db_error(exc)
    if msg:
        return 503, f"{msg} (ref {ref})"
    return 500, f"Something went wrong on our side. Try again in a moment. (ref {ref})"


def llm_selftest(env) -> list[str]:
    """Tiny real call per configured AI role. Needs network: run it on your server (python selfcheck.py --llm)."""
    from llm import LLMError, build_roles
    roles, out = build_roles(env), []
    if not roles:
        return ["No AI configured (set GEMINI_API_KEY)."]
    seen = {}
    for role, llm in roles.items():
        key = (llm.provider, llm.model)
        if key not in seen:
            try:
                res = llm.generate("Reply with exactly one word.", "Say OK.", json_mode=False, max_tokens=20)
                seen[key] = f"works ({res.tokens_in}+{res.tokens_out} tokens)"
            except LLMError as exc:
                seen[key] = f"FAILED [{exc.kind}]: {redact(str(exc))}"
        out.append(f"{role:11s} {llm.label():45s} {seen[key]}")
    return out


if __name__ == "__main__":
    import sys
    from dotenv import load_dotenv
    load_dotenv()
    clean_env(os.environ)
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
    print("Database: OK" if not gaps else "Database PROBLEMS:\n  - " + "\n  - ".join(gaps) + "\n" + gap_advice(gaps))
    if "--llm" in sys.argv:
        print("AI self-test:")
        print("\n".join("  " + line for line in llm_selftest(os.environ)))
    print("YouTube API key:", "set" if os.getenv("YOUTUBE_API_KEY") else "not set (zero-payment mode, fine)")
    print("Telegram bot:", "configured" if os.getenv("TELEGRAM_BOT_TOKEN") else "not configured")
