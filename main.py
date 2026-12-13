import os
from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from supabase import create_client

from transcript import parse_transcript
from youtube import fetch_metadata, parse_video_id

app = FastAPI(title="Clip Intelligence API", version="0.1.0")

db = create_client(os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SERVICE_KEY", ""))


def current_user(authorization: str = Header(default="")) -> str:
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "Sign in to continue.")
    try:
        return db.auth.get_user(token).user.id
    except Exception:
        raise HTTPException(401, "Your session has expired. Sign in again.")


def owned_project(project_id: str, user_id: str) -> dict:
    res = db.table("projects").select("*").eq("id", project_id).eq("owner_id", user_id).execute()
    if not res.data:
        raise HTTPException(404, "Project not found.")
    return res.data[0]


@app.get("/health")
def health():
    return {"ok": True, "version": "0.1.0"}


class NewProject(BaseModel):
    name: str
    topic: str | None = None


@app.post("/projects")
def create_project(body: NewProject, user: str = Depends(current_user)):
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "Give the project a name.")
    res = db.table("projects").insert({"owner_id": user, "name": name, "topic": body.topic}).execute()
    return res.data[0]


@app.get("/projects")
def list_projects(user: str = Depends(current_user)):
    return db.table("projects").select("*").eq("owner_id", user).order("created_at", desc=True).execute().data


class AddVideos(BaseModel):
    urls: list[str]


@app.post("/projects/{project_id}/videos")
def add_videos(project_id: str, body: AddVideos, user: str = Depends(current_user)):
    owned_project(project_id, user)

    results, valid = [], {}
    for url in body.urls:
        vid = parse_video_id(url)
        if vid:
            valid.setdefault(vid, url)
        else:
            results.append({"url": url, "ok": False, "reason": "Not a valid YouTube video link."})

    known = {}
    if valid:
        rows = db.table("videos").select("*").in_("youtube_id", list(valid)).execute().data
        known = {r["youtube_id"]: r for r in rows}

    new_ids = [v for v in valid if v not in known]
    meta = fetch_metadata(new_ids) if new_ids else {}

    for vid, url in valid.items():
        row = known.get(vid)
        if not row:
            m = meta.get(vid)
            if not m:
                results.append({"url": url, "ok": False, "reason": "Video not found, private or unavailable."})
                continue
            creator = (
                db.table("creators")
                .upsert({"youtube_channel_id": m["channel_id"], "name": m["channel_name"]}, on_conflict="youtube_channel_id")
                .execute()
                .data[0]
            )
            row = (
                db.table("videos")
                .insert({
                    "youtube_id": vid,
                    "creator_id": creator["id"],
                    "title": m["title"],
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "duration_seconds": m["duration_seconds"],
                    "published_at": m["published_at"],
                })
                .execute()
                .data[0]
            )
        db.table("project_videos").upsert({"project_id": project_id, "video_id": row["id"]}).execute()
        results.append({"url": url, "ok": True, "video": row, "reused": vid in known})
    return results


@app.get("/projects/{project_id}/videos")
def project_videos(project_id: str, user: str = Depends(current_user)):
    owned_project(project_id, user)
    links = db.table("project_videos").select("video_id").eq("project_id", project_id).execute().data
    ids = [l["video_id"] for l in links]
    if not ids:
        return []
    return db.table("videos").select("*, creators(name)").in_("id", ids).execute().data


@app.post("/videos/{video_id}/transcript")
async def add_transcript(
    video_id: str,
    file: UploadFile | None = File(default=None),
    text: str | None = Form(default=None),
    user: str = Depends(current_user),
):
    raw = (await file.read()).decode("utf-8", errors="replace") if file else (text or "")
    parsed = parse_transcript(raw)
    if not parsed["segments"]:
        raise HTTPException(422, "No transcript text found. Upload an .srt, .vtt or .txt file, or paste the text.")
    db.table("transcripts").insert({
        "video_id": video_id,
        "source": "user_file" if file else "user_text",
        "timing": parsed["timing"],
        "segments": parsed["segments"],
    }).execute()
    db.table("videos").update({"status": "transcript_ready"}).eq("id", video_id).execute()
    return {"timing": parsed["timing"], "segments": len(parsed["segments"])}


# ---- Web app (same server, so no CORS and one thing to host) ----
HERE = os.path.dirname(os.path.abspath(__file__))


@app.get("/config")
def config():
    return {"supabase_url": os.getenv("SUPABASE_URL", ""), "supabase_anon_key": os.getenv("SUPABASE_ANON_KEY", "")}


def _file(name: str, media: str | None = None):
    return FileResponse(os.path.join(HERE, name), media_type=media)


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
