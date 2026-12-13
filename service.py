"""All business rules and ALL authorization checks live here. The website and the Telegram bot
both call this, so they can never disagree about who may see what."""
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from db import now_iso, parse_ts
from transcript import TranscriptError, parse_transcript
from youtube import parse_video_id

MAX_URLS = 20
MAX_TRANSCRIPT_BYTES = 2_000_000
ALLOWED_EXT = (".srt", ".vtt", ".txt")
ACTIVE = ("received", "validating", "waiting_for_transcript", "queued", "analysing")
LINK_TTL_SECONDS = 600
DEFAULT_PREFS = {"notify": True, "clip_length": "m"}


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _is_uuid(s) -> bool:
    try:
        uuid.UUID(str(s))
        return True
    except ValueError:
        return False


class Service:
    def __init__(self, db, resolver, enqueue=None, clock=None):
        self.db, self.resolve = db, resolver
        self.enqueue = enqueue or (lambda job_id: None)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    # ---------- projects ----------
    def create_project(self, user, name, topic=None):
        name = (name or "").strip()
        if not name:
            raise ServiceError("Give the project a name.", 422)
        return self.db.insert("projects", {"owner_id": user, "name": name[:120],
                                           "topic": (topic or "").strip()[:200] or None})

    def list_projects(self, user):
        return self.db.select("projects", {"owner_id": user}, order="created_at", desc=True)

    def get_project(self, user, project_id):
        rows = self.db.select("projects", {"id": project_id, "owner_id": user}) if _is_uuid(project_id) else []
        if not rows:
            raise ServiceError("Project not found.", 404)
        return rows[0]

    # ---------- videos ----------
    @staticmethod
    def parse_entries(raw):
        """Accepts lines or blobs. 'url | Title' sets a manual title; otherwise split on whitespace."""
        out = []
        for blob in raw:
            for line in str(blob).splitlines():
                line = line.strip()
                if not line:
                    continue
                if "|" in line:
                    url, title = line.split("|", 1)
                    out.append((url.strip(), title.strip()[:200] or None))
                else:
                    out.extend((t, None) for t in line.split())
        return out

    def add_videos(self, user, project_id, raw):
        self.get_project(user, project_id)
        entries = self.parse_entries(raw)
        if not entries:
            raise ServiceError("No links found.", 422)
        if len(entries) > MAX_URLS:
            raise ServiceError(f"Send at most {MAX_URLS} links at a time.", 422)

        results, plan = [], []
        for url, title in entries:
            vid = parse_video_id(url)
            if vid:
                plan.append((url, vid, title))
            else:
                results.append({"url": url, "ok": False, "reason": "Not a valid YouTube video link."})

        ids = list(dict.fromkeys(v for _, v, _ in plan))
        known = {r["youtube_id"]: r for r in self.db.select("videos", in_=("youtube_id", ids))}
        new_ids = [i for i in ids if i not in known]
        found, rejected = self.resolve(new_ids) if new_ids else ({}, set())

        done: dict[str, dict] = {}
        for url, vid, title in plan:
            if vid in done:
                results.append({"url": url, "ok": True, "duplicate": True, "video": done[vid]})
                continue
            row = known.get(vid)
            if not row:
                if vid in rejected:
                    results.append({"url": url, "ok": False, "reason": "Video not found, private or unavailable."})
                    continue
                row = self._create_video(vid, found.get(vid), title)
            self._link(project_id, row["id"])
            done[vid] = row
            results.append({"url": url, "ok": True, "video": row, "reused": vid in known,
                            "verified": row.get("metadata_source") != "manual"})
        return results

    def _create_video(self, vid, meta, manual_title):
        if meta:
            fields = {"title": meta.get("title"), "channel_name": meta.get("channel_name"),
                      "duration_seconds": meta.get("duration_seconds"), "published_at": meta.get("published_at"),
                      "metadata_source": meta["source"]}
            if meta.get("channel_id"):
                cid = meta["channel_id"]
                creator = (self.db.select("creators", {"youtube_channel_id": cid})
                           or [self.db.insert("creators", {"youtube_channel_id": cid, "name": meta.get("channel_name") or ""})])[0]
                fields["creator_id"] = creator["id"]
        else:  # nothing verified: store only what the user typed, flagged unverified. Never invent.
            fields = {"title": manual_title, "channel_name": None, "metadata_source": "manual"}
        row = {"youtube_id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "status": "needs_transcript", **fields}
        try:
            return self.db.insert("videos", row)
        except Exception:  # lost a race with another request: use the existing row
            existing = self.db.select("videos", {"youtube_id": vid})
            if existing:
                return existing[0]
            raise

    def _link(self, project_id, video_id):
        if not self.db.select("project_videos", {"project_id": project_id, "video_id": video_id}):
            self.db.insert("project_videos", {"project_id": project_id, "video_id": video_id})

    def list_project_videos(self, user, project_id):
        """Videos plus per-user transcript readiness and latest job. (Transcripts are private per user.)"""
        self.get_project(user, project_id)
        ids = [l["video_id"] for l in self.db.select("project_videos", {"project_id": project_id})]
        videos = self.db.select("videos", in_=("id", ids), order="created_at")
        txs = self.db.select("transcripts", {"user_id": user}, in_=("video_id", ids), cols="video_id")
        jobs = self.db.select("analysis_jobs", {"user_id": user}, in_=("video_id", ids), order="created_at", desc=True)
        have = {t["video_id"] for t in txs}
        latest = {}
        for j in jobs:
            latest.setdefault(j["video_id"], j)
        for v in videos:
            v["status"] = "transcript_ready" if v["id"] in have else "needs_transcript"
            v["latest_job"] = latest.get(v["id"])
        return videos

    def get_video(self, user, video_id):
        """A user may touch a video only if it sits in one of their own projects."""
        rows = self.db.select("videos", {"id": video_id}) if _is_uuid(video_id) else []
        if rows:
            mine = {p["id"] for p in self.db.select("projects", {"owner_id": user})}
            if any(l["project_id"] in mine for l in self.db.select("project_videos", {"video_id": video_id})):
                return rows[0]
        raise ServiceError("Video not found.", 404)

    def video_summary(self, user, video_id):
        v = self.get_video(user, video_id)
        tx = self.latest_transcript(user, video_id)
        v["transcript"] = {"timing": tx["timing"], "segments": len(tx["segments"])} if tx else None
        jobs = self.db.select("analysis_jobs", {"user_id": user, "video_id": video_id}, order="created_at", desc=True, limit=1)
        v["latest_job"] = jobs[0] if jobs else None
        return v

    # ---------- transcripts ----------
    def latest_transcript(self, user, video_id):
        rows = self.db.select("transcripts", {"video_id": video_id, "user_id": user}, order="created_at", desc=True, limit=1)
        return rows[0] if rows else None

    def add_transcript(self, user, video_id, data, filename=None):
        self.get_video(user, video_id)
        if isinstance(data, bytes):
            if len(data) > MAX_TRANSCRIPT_BYTES:
                raise ServiceError("File is too large (max 2 MB).", 413)
            if filename and not filename.lower().endswith(ALLOWED_EXT):
                raise ServiceError("Upload an .srt, .vtt or .txt file.", 415)
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise ServiceError("That file isn't plain UTF-8 text. Re-save it as UTF-8 and try again.", 415)
            source, size = "user_file", len(data)
        else:
            text, source = data, "user_text"
            size = len(text.encode("utf-8"))
            if size > MAX_TRANSCRIPT_BYTES:
                raise ServiceError("That text is too long (max 2 MB).", 413)
        try:
            parsed = parse_transcript(text)
        except TranscriptError as exc:
            raise ServiceError(str(exc), 422)

        self.db.insert("transcripts", {
            "video_id": video_id, "user_id": user, "source": source, "timing": parsed["timing"],
            "segments": parsed["segments"],
            "provenance": {"filename": filename, "bytes": size, "warnings": parsed["warnings"]},
        })
        released = []
        for j in self.db.select("analysis_jobs", {"user_id": user, "video_id": video_id, "status": "waiting_for_transcript"}):
            self.db.update("analysis_jobs", {"id": j["id"]}, {"status": "queued"})
            self.enqueue(j["id"])
            released.append(j["id"])
        return {"timing": parsed["timing"], "segments": len(parsed["segments"]),
                "warnings": parsed["warnings"], "released_jobs": released}

    # ---------- analysis jobs ----------
    def request_analysis(self, user, video_id):
        """Returns (job, created). One active job per video per user."""
        self.get_video(user, video_id)
        for j in self.db.select("analysis_jobs", {"user_id": user, "video_id": video_id}):
            if j["status"] in ACTIVE:
                return j, False
        mine = {p["id"] for p in self.db.select("projects", {"owner_id": user})}
        pid = next(l["project_id"] for l in self.db.select("project_videos", {"video_id": video_id}) if l["project_id"] in mine)
        try:
            job = self.db.insert("analysis_jobs", {"user_id": user, "project_id": pid, "video_id": video_id,
                                                   "kind": "transcript_audit", "status": "received", "error": None})
        except Exception:  # a parallel request won the race (unique index): hand back its job
            for j in self.db.select("analysis_jobs", {"user_id": user, "video_id": video_id}):
                if j["status"] in ACTIVE:
                    return j, False
            raise
        self.db.update("analysis_jobs", {"id": job["id"]}, {"status": "validating"})
        if self.latest_transcript(user, video_id):
            job = self.db.update("analysis_jobs", {"id": job["id"]}, {"status": "queued"})[0]
            self.enqueue(job["id"])
        else:
            job = self.db.update("analysis_jobs", {"id": job["id"]}, {"status": "waiting_for_transcript"})[0]
        return job, True

    def analyse_project(self, user, project_id):
        """Queue every video in the project that already has a transcript."""
        jobs = []
        for v in self.list_project_videos(user, project_id):
            if v["status"] == "transcript_ready":
                job, created = self.request_analysis(user, v["id"])
                if created:
                    jobs.append(job)
        return jobs

    def get_job(self, user, job_id):
        rows = self.db.select("analysis_jobs", {"id": job_id, "user_id": user}) if _is_uuid(job_id) else []
        if not rows:
            raise ServiceError("Job not found.", 404)
        return rows[0]

    def list_jobs(self, user, limit=50):
        jobs = self.db.select("analysis_jobs", {"user_id": user}, order="created_at", desc=True, limit=limit)
        vids = {v["id"]: v for v in self.db.select("videos", in_=("id", [j["video_id"] for j in jobs]))}
        for j in jobs:
            j["video"] = vids.get(j["video_id"])
        return jobs

    def get_result(self, user, job_id):
        self.get_job(user, job_id)
        rows = self.db.select("analysis_results", {"job_id": job_id, "user_id": user})
        return rows[0] if rows else None

    # ---------- Telegram linking ----------
    @staticmethod
    def _hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def create_link_token(self, user):
        live = [t for t in self.db.select("link_tokens", {"user_id": user, "used_at": None})
                if parse_ts(t["expires_at"]) > self.clock()]
        if len(live) >= 5:
            raise ServiceError("You already have several unused link codes. Use the latest one or wait a few minutes.", 429)
        token = secrets.token_urlsafe(12)
        self.db.insert("link_tokens", {"token_hash": self._hash(token), "user_id": user, "used_at": None,
                                       "expires_at": (self.clock() + timedelta(seconds=LINK_TTL_SECONDS)).isoformat()})
        return token

    def consume_link_token(self, token, tg_user_id, chat_id):
        """Single use, expiring. The claim is one atomic UPDATE, so a token can't be used twice."""
        token = (token or "").strip()
        if not token or len(token) > 64:
            return None
        claimed = self.db.update("link_tokens", {"token_hash": self._hash(token), "used_at": None}, {"used_at": now_iso()})
        if not claimed:
            return None
        row = claimed[0]
        try:
            if parse_ts(row["expires_at"]) < self.clock():
                return None
        except ValueError:
            return None
        existing = self.db.select("telegram_links", {"tg_user_id": tg_user_id})
        if existing:
            self.db.update("telegram_links", {"tg_user_id": tg_user_id},
                           {"user_id": row["user_id"], "chat_id": chat_id, "state": {}, "prefs": dict(DEFAULT_PREFS)})
        else:
            self.db.insert("telegram_links", {"tg_user_id": tg_user_id, "user_id": row["user_id"], "chat_id": chat_id,
                                              "state": {}, "prefs": dict(DEFAULT_PREFS)})
        return row["user_id"]

    def get_link(self, tg_user_id):
        rows = self.db.select("telegram_links", {"tg_user_id": tg_user_id})
        if rows:
            rows[0]["prefs"] = {**DEFAULT_PREFS, **(rows[0].get("prefs") or {})}
            rows[0]["state"] = rows[0].get("state") or {}
        return rows[0] if rows else None

    def set_state(self, tg_user_id, state):
        self.db.update("telegram_links", {"tg_user_id": tg_user_id}, {"state": state})

    def set_prefs(self, tg_user_id, prefs):
        self.db.update("telegram_links", {"tg_user_id": tg_user_id}, {"prefs": prefs})

    def unlink(self, tg_user_id):
        self.db.delete("telegram_links", {"tg_user_id": tg_user_id})

    def links_for_user(self, user):
        return [{**l, "prefs": {**DEFAULT_PREFS, **(l.get("prefs") or {})}}
                for l in self.db.select("telegram_links", {"user_id": user})]
