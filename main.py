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
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for _h in logging.getLogger().handlers:
    _h.addFilter(selfcheck.RedactFilter())  # no token or key may ever reach the logs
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

from bot import Bot, poll_forever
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
runner = JobRunner(svc)
svc.enqueue = runner.enqueue

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "").lstrip("@")
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
MODE = os.getenv("TELEGRAM_MODE", "polling")  # polling (no public URL needed) | webhook
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
bot = Bot(svc, Telegram(TOKEN), web_url=PUBLIC_URL) if TOKEN else None
if bot:
    runner.on_done = bot.notify_job


DB_GAPS: list[str] = []


@asynccontextmanager
async def lifespan(app):
    DB_GAPS[:] = selfcheck.missing_tables(svc.db)
    if DB_GAPS:
        log.error("DATABASE PROBLEMS: %s. %s", DB_GAPS, selfcheck.gap_advice(DB_GAPS))
    runner.recover()
    runner.start()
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


app = FastAPI(title="Clip Intelligence API", version="0.3.1", lifespan=lifespan)


def current_user(authorization: str = Header(default="")) -> str:
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "Sign in to continue.")
    try:
        uid = client.auth.get_user(token).user.id
    except Exception:
        raise HTTPException(401, "Your session has expired. Sign in again.")
    if not limiter.allow(f"api:{uid}", 120, 60):
        raise HTTPException(429, "Too many requests. Slow down a little.")
    return uid


def run(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc))


_health = {"at": 0.0}


@app.get("/health")
def health():
    if time.monotonic() - _health["at"] > 30:  # re-check so fixing the database shows up without a restart
        DB_GAPS[:] = selfcheck.missing_tables(svc.db)
        _health["at"] = time.monotonic()
    return {"ok": not DB_GAPS, "version": "0.3.1", "database": "ok" if not DB_GAPS else "problems",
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
def link_token(user: str = Depends(current_user)):
    token = svc.create_link_token(user)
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
