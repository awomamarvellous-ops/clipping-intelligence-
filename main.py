"""One backend, two interfaces: the website (REST + static files) and the Telegram bot."""
import hmac
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager

from dotenv import load_dotenv

load_dotenv()
import selfcheck  # noqa: E402

selfcheck.clean_env(os.environ)  # strip stray spaces/quotes/newlines from pasted values
import access  # noqa: E402
import obs  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for _h in logging.getLogger().handlers:
    _h.addFilter(selfcheck.RedactFilter())  # no token or key may ever reach the logs
    if (os.getenv("LOG_FORMAT") or "text").lower() == "json":
        _h.setFormatter(obs.JsonFormatter())  # one JSON object per line: searchable in any log tool
for _noisy in ("httpx", "httpcore", "hpack", "h2"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)  # httpx INFO lines print full URLs, incl. the bot token

_problems, _warnings = selfcheck.check_env(os.environ)
for _w in _warnings:
    logging.getLogger("startup").warning(_w)
if _problems:  # a clear message instead of a cryptic crash
    raise SystemExit("Clip Intelligence can't start:\n  - " + "\n  - ".join(_problems) + "\nSee .env.example, or run: python selfcheck.py")

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from bot import Bot, poll_forever  # noqa: E402
from db import SupabaseDB
from jobs import JobRunner
from llm import build_roles
from ratelimit import RateLimiter
from service import MAX_TRANSCRIPT_BYTES, Service, ServiceError
from tg import Telegram
from youtube import MetadataResolver

log = logging.getLogger("app")
HERE = os.path.dirname(os.path.abspath(__file__))
SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_KEY", "")  # sb_secret_… or legacy service_role
limiter = RateLimiter()

from supabase import create_client  # noqa: E402

client = create_client(os.environ.get("SUPABASE_URL", ""), SECRET_KEY)
svc = Service(SupabaseDB(client), MetadataResolver(os.getenv("YOUTUBE_API_KEY")))  # key is optional
svc.roles = build_roles(os.environ)  # empty = AI not configured; the app still works without it
svc.budget_usd = float(os.getenv("LLM_MONTHLY_BUDGET_USD") or 0)  # paid AI is blocked unless you raise this
svc.limits = access.Limits.from_env(os.environ)
ALLOWED = access.parse_list(os.getenv("ALLOWED_EMAILS"))   # empty = anyone who signs up (warned about at startup)
ADMINS = access.parse_list(os.getenv("ADMIN_EMAILS"))
AUTH_CACHE = access.TTLCache(ttl=60)                        # a login token is re-verified with Supabase at most once a minute
runner = JobRunner(svc)
svc.enqueue = runner.enqueue

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "").lstrip("@")
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
MODE = os.getenv("TELEGRAM_MODE", "polling")  # polling (no public URL needed) | webhook
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
bot = Bot(svc, Telegram(TOKEN), web_url=PUBLIC_URL, admin_ids=access.parse_ids(os.getenv("ADMIN_TELEGRAM_IDS")),
          allowed_emails=ALLOWED) if TOKEN else None
if bot:
    runner.on_done = bot.notify_job
    bot.worker_stats = runner.stats


DB_GAPS: list[str] = []


@asynccontextmanager
async def lifespan(app):
    DB_GAPS[:] = selfcheck.missing_tables(svc.db)
    if DB_GAPS:
        log.error("DATABASE PROBLEMS: %s. %s", DB_GAPS, selfcheck.gap_advice(DB_GAPS))
    runner.recover()
    runner.start(workers=max(1, int(os.getenv("WORKERS") or 1)))
    stop = threading.Event()
    if bot:
        try:
            bot.tg.set_commands()
            if MODE == "webhook":
                if not (PUBLIC_URL and WEBHOOK_SECRET):
                    raise RuntimeError("Webhook mode needs PUBLIC_URL and TELEGRAM_WEBHOOK_SECRET")
                bot.tg.set_webhook(f"{PUBLIC_URL}/telegram/webhook", WEBHOOK_SECRET)
            else:
                threading.Thread(target=poll_forever, args=(bot, stop), daemon=True, name="tg-poll").start()
        except Exception:
            log.exception("Telegram startup failed; the website still works")
    yield
    stop.set()
    runner.stop()


VERSION = "0.5.0"
app = FastAPI(title="Clip Intelligence API", version=VERSION, lifespan=lifespan)


def identity(authorization: str = Header(default="")) -> dict:
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "Sign in to continue.")
    ident = AUTH_CACHE.get(token)
    if ident is None:
        try:
            u = client.auth.get_user(token).user
            ident = {"id": u.id, "email": (u.email or "").lower()}
        except Exception:
            raise HTTPException(401, "Your session has expired. Sign in again.")
        AUTH_CACHE.set(token, ident)
    if not access.is_allowed(ident["email"], ALLOWED):
        raise HTTPException(403, "This account isn't approved for this app yet. Ask the owner to add your email.")
    if not limiter.allow(f"api:{ident['id']}", 120, 60):
        raise HTTPException(429, "Too many requests. Slow down a little.")
    return ident


def current_user(ident: dict = Depends(identity)) -> str:
    return ident["id"]


def admin_user(ident: dict = Depends(identity)) -> str:
    if ident["email"] not in ADMINS:
        raise HTTPException(404, "Not found")  # don't reveal that admin endpoints exist
    return ident["id"]


def run(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc))


@app.middleware("http")
async def guard(request: Request, call_next):
    """Every request: size limit, per-IP rate limit, request id, security headers, one access-log line (no query string)."""
    rid = secrets.token_hex(6)
    ip = access.client_ip(request.headers, request.client.host if request.client else None)
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > access.MAX_BODY_BYTES:
        return JSONResponse({"detail": "Request too large."}, status_code=413)
    if request.url.path != "/healthz" and not limiter.allow(f"ip:{ip}", 300, 60):
        obs.inc("http_rate_limited")
        return JSONResponse({"detail": "Too many requests from this address."}, status_code=429)
    t0 = time.perf_counter()
    response = await call_next(request)
    for k, v in access.security_headers(request.headers.get("x-forwarded-proto", "https") == "https").items():
        response.headers.setdefault(k, v)
    response.headers["X-Request-ID"] = rid
    obs.inc("http_requests")
    log.info("request", extra={"rid": rid, "path": request.url.path, "status": response.status_code,
                               "ms": int((time.perf_counter() - t0) * 1000)})
    return response


_health = {"at": 0.0}


def _refresh_gaps(force=False):
    if force or time.monotonic() - _health["at"] > 30:  # re-check so fixing the database shows up without a restart
        DB_GAPS[:] = selfcheck.missing_tables(svc.db)
        _health["at"] = time.monotonic()


@app.get("/healthz")
def healthz():
    """Liveness: the process is up. No database call, so a database outage can't make the platform restart us."""
    return {"ok": True}


@app.get("/readyz")
def readyz():
    """Readiness: database reachable and the worker thread alive."""
    _refresh_gaps()
    worker = runner.stats()
    ok = not DB_GAPS and worker["alive"]
    return JSONResponse({"ok": ok, "database": "ok" if not DB_GAPS else "problems", "worker": worker},
                        status_code=200 if ok else 503)


@app.get("/health")
def health():
    _refresh_gaps()
    return {"ok": not DB_GAPS, "version": VERSION, "database": "ok" if not DB_GAPS else "problems",
            "worker": runner.stats(), "open_registration": not ALLOWED,
            "database_problems": DB_GAPS,
            "telegram": bool(bot), "telegram_mode": MODE if bot else None,
            "youtube_api_key": bool(os.getenv("YOUTUBE_API_KEY")),
            "ai": {role: llm.label() for role, llm in svc.roles.items()}, "monthly_budget_usd": svc.budget_usd}


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    """Every unexpected failure becomes a readable JSON message plus a reference that is in the logs."""
    ref = secrets.token_hex(3)
    status, message = selfcheck.describe_error(exc, ref)
    log.error("unhandled %s %s ref=%s", request.method, request.url.path, ref, exc_info=exc)
    return JSONResponse({"detail": message}, status_code=status)


# ---------- projects & videos (same API the v0.1 website used) ----------
class NewProject(BaseModel):
    name: str
    topic: str | None = None


class AddVideos(BaseModel):
    urls: list[str]
    auto: bool = True  # start transcription + clip search automatically (needs AI configured)


class Decision(BaseModel):
    decision: str


@app.post("/projects")
def create_project(body: NewProject, user: str = Depends(current_user)):
    return run(svc.create_project, user, body.name, body.topic)


@app.get("/projects")
def list_projects(user: str = Depends(current_user)):
    return svc.list_projects(user)


@app.post("/projects/{project_id}/videos")
def add_videos(project_id: str, body: AddVideos, user: str = Depends(current_user)):
    results = run(svc.add_videos, user, project_id, body.urls)
    if body.auto:
        svc.auto_start(user, results)  # adds "job" to each started result; never repeats finished work
    return results


@app.get("/projects/{project_id}/videos")
def project_videos(project_id: str, user: str = Depends(current_user)):
    return run(svc.list_project_videos, user, project_id)


@app.post("/videos/{video_id}/transcript")
async def add_transcript(video_id: str, file: UploadFile | None = File(default=None),
                         text: str | None = Form(default=None), user: str = Depends(current_user)):
    if file:
        data = await file.read(MAX_TRANSCRIPT_BYTES + 1)  # never read more than the limit allows
        return run(svc.add_transcript, user, video_id, data, file.filename)
    return run(svc.add_transcript, user, video_id, text or "")


@app.post("/videos/{video_id}/analyze")
def analyze(video_id: str, user: str = Depends(current_user)):
    job, created = run(svc.request_analysis, user, video_id)
    return {"job": job, "created": created}


@app.delete("/projects/{project_id}")
def delete_project(project_id: str, user: str = Depends(current_user)):
    return {"deleted_videos": run(svc.delete_project, user, project_id)}


@app.delete("/videos/{video_id}")
def delete_video(video_id: str, user: str = Depends(current_user)):
    run(svc.delete_video, user, video_id)
    return {"deleted": True}


@app.get("/me")
def me(ident: dict = Depends(identity)):
    lim = svc.limits
    return {"email": ident["email"], "admin": ident["email"] in ADMINS,
            "limits": {"jobs_per_day": lim.max_jobs_per_day, "active_jobs": lim.max_active_jobs, "video_minutes": lim.max_video_minutes},
            "ai": bool(svc.roles)}


@app.get("/me/export")
def export_me(user: str = Depends(current_user)):
    return JSONResponse(svc.export_data(user), headers={"Content-Disposition": 'attachment; filename="clip-intelligence-export.json"'})


@app.delete("/me")
def delete_me(confirm: str = "", user: str = Depends(current_user)):
    if confirm != "DELETE":
        raise HTTPException(422, "Add ?confirm=DELETE to erase all your data. This can't be undone.")
    counts = svc.delete_account_data(user)
    try:
        client.auth.admin.delete_user(user)   # also remove the login itself
    except Exception:
        log.warning("account data erased but the login could not be removed automatically", extra={"user": user})
    return {"erased": counts}


@app.get("/admin/status")
def admin_status(user: str = Depends(admin_user)):
    _refresh_gaps(force=True)
    return {"version": VERSION, "database_problems": DB_GAPS, "worker": runner.stats(), **svc.ops_stats()}


@app.get("/metrics")
def metrics(authorization: str = Header(default="")):
    token = os.getenv("METRICS_TOKEN", "")
    if not token or not hmac.compare_digest(authorization.removeprefix("Bearer ").strip(), token):
        raise HTTPException(404, "Not found")
    from fastapi.responses import PlainTextResponse
    st = svc.ops_stats()
    gauges = {f"jobs_{k}": v for k, v in st["jobs_by_status"].items()}
    gauges.update(oldest_queued_seconds=st["oldest_queued_seconds"], month_spend_usd=st["month_spend_usd"],
                  worker_alive=int(runner.stats()["alive"]))
    return PlainTextResponse(obs.render_metrics(gauges))


@app.post("/projects/{project_id}/analyze")
def analyze_project(project_id: str, user: str = Depends(current_user)):
    return {"jobs": run(svc.analyse_project, user, project_id)}


@app.get("/jobs")
def jobs(user: str = Depends(current_user)):
    return svc.list_jobs(user)


@app.get("/jobs/{job_id}")
def job(job_id: str, user: str = Depends(current_user)):
    j = run(svc.get_job, user, job_id)
    return {"job": j, "video": run(svc.get_video, user, j["video_id"]), "result": svc.get_result(user, job_id),
            "clips": svc.list_clips(user, j["video_id"])}


@app.get("/videos/{video_id}/clips")
def video_clips(video_id: str, user: str = Depends(current_user)):
    return run(svc.list_clips, user, video_id)


@app.post("/clips/{clip_id}/decision")
def clip_decision(clip_id: str, body: Decision, user: str = Depends(current_user)):
    return run(svc.decide, user, clip_id, body.decision)


@app.get("/clips")
def clip_library(decision: str = "selected", user: str = Depends(current_user)):
    return svc.library(user, decision)


@app.get("/usage")
def usage(user: str = Depends(current_user)):
    from llm import Meter
    return {"month_spend_usd": round(Meter(svc.db, user, None, svc.budget_usd).month_spend(), 4), "budget_usd": svc.budget_usd}


# ---------- Telegram ----------
@app.post("/telegram/link-token")
def link_token(ident: dict = Depends(identity)):
    token = svc.create_link_token(ident["id"], ident["email"])
    return {"token": token, "expires_in": 600,
            "deep_link": f"https://t.me/{BOT_USERNAME}?start=link_{token}" if BOT_USERNAME else None}


@app.get("/telegram/status")
def telegram_status(user: str = Depends(current_user)):
    return {"enabled": bool(bot), "linked": len(svc.links_for_user(user))}


def valid_webhook_secret(header_value: str | None) -> bool:
    return bool(WEBHOOK_SECRET) and hmac.compare_digest(header_value or "", WEBHOOK_SECRET)


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request, background: BackgroundTasks,
                           x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    if not bot or MODE != "webhook" or not valid_webhook_secret(x_telegram_bot_api_secret_token):
        raise HTTPException(403, "Forbidden")
    update = await request.json()
    background.add_task(bot.handle_update, update)  # answer Telegram instantly; work happens after
    return {"ok": True}


# ---------- web app files (explicit list so .env and source are never served) ----------
def _file(name, media=None):
    return FileResponse(os.path.join(HERE, name), media_type=media)


@app.get("/config")
def config():
    return {"supabase_url": os.getenv("SUPABASE_URL", ""), "supabase_anon_key": os.getenv("SUPABASE_ANON_KEY", ""),
            "ai": bool(svc.roles)}


@app.get("/")
def index():
    return _file("index.html")


@app.get("/app.js")
def app_js():
    return _file("app.js", "text/javascript")


@app.get("/style.css")
def style_css():
    return _file("style.css", "text/css")


@app.get("/manifest.json")
def manifest():
    return _file("manifest.json", "application/manifest+json")


@app.get("/icon.svg")
def icon():
    return _file("icon.svg", "image/svg+xml")
